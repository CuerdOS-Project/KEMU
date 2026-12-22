"""Sustituye el logo de TianoCore que OVMF dibuja al arrancar por el de KEMU, dentro del propio firmware.

No necesita herramientas externas (ni `boot-logo`): se hace una copia parcheada de OVMF_CODE en
~/.kemu/firmware/ y la VM arranca con ella. El original del sistema no se toca.

Cómo está montado OVMF_CODE.fd (formato PI/UEFI, todo en Python con `lzma` de la biblioteca estándar):
  FV exterior ─ fichero FVMAIN_COMPACT ─ sección GUID-defined (LZMA) ─ volumen interior (PEI + DXE)
  DXE ─ fichero «LogoDxe» ─ imagen PE32 ─ recurso «HII» ─ paquete de imágenes (el bitmap de 8 bits)
Se genera un LogoDxe nuevo con el bitmap de KEMU, se añade al final del volumen DXE (donde hay mucho espacio
libre), el viejo pasa a ser un fichero de relleno, y se vuelve a comprimir y a encajar en el volumen exterior.

Si el firmware tiene una estructura inesperada, `patched_firmware` devuelve None y KEMU recurre a dibujar
el bootscreen encima de la ventana (ver QemuDisplayWidget.show_boot_screen).
"""

import hashlib
import lzma
import re
import struct
import sys
import uuid
from pathlib import Path
from typing import Optional

from rc.core.bootsplash import UEFI_LOGO_FILE, load_uefi_logo
from rc.core.secure_storage import ensure_private_dir, write_private_bytes
from rc.core.settings import CONFIG_DIR

FIRMWARE_DIR = CONFIG_DIR / "firmware"
VERSION = 2  # súbelo si cambia el algoritmo, para invalidar las copias en caché

LZMA_GUID = uuid.UUID("ee4e5898-3914-4259-9d6e-dc7bd79403cf")
LOGO_DXE_GUID = uuid.UUID("f74d20ee-37e7-48fc-97f7-9b1047749c69")
FFS_DRIVER, FFS_FV_IMAGE, FFS_PAD = 0x07, 0x0B, 0xF0
SEC_GUID_DEFINED, SEC_PE32, SEC_FV_IMAGE = 0x02, 0x10, 0x17
HII_PKG_IMAGES, HII_PKG_END = 0x06, 0xDF
IIBT_IMAGE_8BIT = 0x14

# Estilo de la barra de progreso que OVMF dibuja abajo (colores RGB y título). Cámbialo a tu gusto:
# p. ej. BAR_COLOR = 0x3AC473 para el verde de KEMU.
BDS_DXE_GUID = uuid.UUID("6d33944a-ec75-4855-a54d-809c75241f6c")
BAR_TITLE_OLD = "Start boot option"
BAR_TITLE = "Starting..."
TEXT_COLOR = 0xB4B4B4
BAR_COLOR = 0x5F5F5F

_cache: dict[str, Optional[str]] = {}


class PatchError(Exception):
    pass


def _u16(d, o): return struct.unpack_from("<H", d, o)[0]
def _u32(d, o): return struct.unpack_from("<I", d, o)[0]
def _u64(d, o): return struct.unpack_from("<Q", d, o)[0]
def _align(n, a): return (n + a - 1) // a * a


# ───────────────────────── volúmenes de firmware y ficheros FFS ─────────────────────────

class Ffs:
    """Fichero FFS dentro de un volumen: `off` es la posición de su cabecera en el buffer."""

    def __init__(self, buf, off):
        self.off = off
        hdr = buf[off:off + 24]
        self.guid = uuid.UUID(bytes_le=bytes(hdr[:16]))
        self.type = hdr[18]
        self.attr = hdr[19]
        self.size = hdr[20] | hdr[21] << 8 | hdr[22] << 16
        self.hsize = 24
        if self.attr & 0x01:  # fichero grande
            self.size = _u64(buf, off + 24)
            self.hsize = 32
        if self.size < self.hsize:
            raise PatchError("fichero FFS corrupto")


def _fv_header(buf, off):
    if bytes(buf[off + 40:off + 44]) != b"_FVH":
        raise PatchError("no es un volumen de firmware")
    length = _u64(buf, off + 32)
    hlen = _u16(buf, off + 48)
    if buf[off + 55] != 2 or length > len(buf) - off:
        raise PatchError("volumen de firmware no soportado")
    return length, hlen


def _files(buf, fv_off):
    length, hlen = _fv_header(buf, fv_off)
    end = fv_off + length
    p = _align(fv_off + hlen, 8)
    while p + 24 <= end:
        if bytes(buf[p:p + 24]) == b"\xff" * 24:
            return  # espacio libre
        f = Ffs(buf, p)
        yield f
        p = _align(p + f.size, 8)


def _free_start(buf, fv_off):
    """Posición donde empieza el espacio libre (0xFF) del volumen, alineada a 8."""
    length, hlen = _fv_header(buf, fv_off)
    end = fv_off + length
    p = _align(fv_off + hlen, 8)
    while p + 24 <= end and bytes(buf[p:p + 24]) != b"\xff" * 24:
        p = _align(p + Ffs(buf, p).size, 8)
    if any(b != 0xFF for b in buf[p:end]):
        raise PatchError("el espacio libre del volumen no está vacío")
    return p, end


def _ffs_header_checksum(hdr: bytearray) -> int:
    """Checksum de cabecera FFS: suma 0 sin contar State ni IntegrityCheck.File."""
    total = sum(hdr[:16]) + sum(hdr[18:23])
    return (-total) & 0xFF


def _make_ffs_header(guid_bytes: bytes, ftype: int, attr: int, size: int, state: int) -> bytes:
    if size > 0xFFFFFF or attr & 1:
        raise PatchError("fichero FFS demasiado grande")
    hdr = bytearray(guid_bytes + b"\0\0" + bytes([ftype, attr]) + size.to_bytes(3, "little") + b"\0")
    hdr[16] = _ffs_header_checksum(hdr)
    hdr[17] = 0xAA  # sin bit de checksum de datos: valor fijo
    hdr[23] = state
    return bytes(hdr)


def _sections(buf, start, end):
    """(offset, tipo, tamaño_total, tamaño_cabecera) de cada sección entre start y end."""
    p = start
    while p + 4 <= end:
        p = _align(p, 4)
        if p + 4 > end:
            return
        size = buf[p] | buf[p + 1] << 8 | buf[p + 2] << 16
        hs = 4
        if size == 0xFFFFFF:
            size, hs = _u32(buf, p + 4), 8
        if size < hs or p + size > end:
            raise PatchError("sección corrupta")
        yield p, buf[p + 3], size, hs
        p += size


def _section_bytes(typ: int, payload: bytes) -> bytes:
    size = 4 + len(payload)
    if size >= 0xFFFFFF:
        raise PatchError("sección demasiado grande")
    return size.to_bytes(3, "little") + bytes([typ]) + payload


# ───────────────────────── imagen PE32 y paquete HII ─────────────────────────

def _hii_images_package(logo) -> bytes:
    """Paquete de imágenes HII con una sola imagen de 8 bits (paleta de grises)."""
    w, h, pixels = logo
    block = bytes([IIBT_IMAGE_8BIT, 1]) + struct.pack("<HH", w, h) + pixels + b"\x00"  # + bloque END
    palette = struct.pack("<HH", 1, 768) + bytes(v for i in range(256) for v in (i, i, i))
    image_off = 12
    body = struct.pack("<II", image_off, image_off + len(block)) + block + palette
    return (4 + len(body)).to_bytes(3, "little") + bytes([HII_PKG_IMAGES]) + body


def _replace_hii_images(hii: bytes, logo) -> bytes:
    """Cambia el paquete de imágenes de una lista de paquetes HII conservando los demás."""
    guid, total = hii[:16], _u32(hii, 16)
    if total > len(hii):
        raise PatchError("lista de paquetes HII truncada")
    out, p, replaced = [], 20, False
    while p + 4 <= total:
        length = hii[p] | hii[p + 1] << 8 | hii[p + 2] << 16
        typ = hii[p + 3]
        if length < 4 or p + length > total:
            raise PatchError("paquete HII corrupto")
        if typ == HII_PKG_IMAGES and not replaced:
            out.append(_hii_images_package(logo))
            replaced = True
        else:
            out.append(bytes(hii[p:p + length]))
        p += length
        if typ == HII_PKG_END:
            break
    if not replaced:
        raise PatchError("el LogoDxe no trae paquete de imágenes")
    body = b"".join(out)
    return guid + struct.pack("<I", 20 + len(body)) + body


def _rebuild_pe(pe: bytes, logo) -> bytes:
    """Devuelve la imagen PE32+ con el recurso HII del logo cambiado (y .reloc desplazada)."""
    pe = bytearray(pe)
    e = _u32(pe, 0x3C)
    if bytes(pe[e:e + 4]) != b"PE\0\0":
        raise PatchError("PE inválido")
    nsec, osz, opt = _u16(pe, e + 6), _u16(pe, e + 20), e + 24
    magic = _u16(pe, opt)
    dirs = opt + {0x20B: 112, 0x10B: 96}[magic]
    sec_align, file_align = _u32(pe, opt + 32), _u32(pe, opt + 36)
    secs = []
    for i in range(nsec):
        h = e + 24 + osz + i * 40
        vs, va, rs, ro = struct.unpack_from("<IIII", pe, h + 8)
        secs.append({"h": h, "name": bytes(pe[h:h + 8]).rstrip(b"\0"), "vs": vs, "va": va, "rs": rs, "ro": ro})
    res_rva, res_size = struct.unpack_from("<II", pe, dirs + 2 * 8)
    rsrc = next((s for s in secs if s["va"] <= res_rva < s["va"] + max(s["vs"], s["rs"])), None)
    if rsrc is None or res_size == 0:
        raise PatchError("el LogoDxe no tiene recursos")
    after = [s for s in secs if s["va"] > rsrc["va"]]
    if any(s["name"] != b".reloc" for s in after) or len(after) > 1:
        raise PatchError("estructura PE no prevista")
    for i in range(16):
        rva, size = struct.unpack_from("<II", pe, dirs + i * 8)
        if i not in (2, 5) and size and rva >= rsrc["va"]:
            raise PatchError("directorio PE detrás de los recursos")
    last = max(secs, key=lambda s: s["ro"])
    if len(pe) != last["ro"] + last["rs"]:
        raise PatchError("datos tras la última sección")

    # recorrer el árbol de recursos hasta las hojas (datos HII)
    root = rsrc["ro"] + (res_rva - rsrc["va"])
    leaves = []

    def walk(dir_off, depth=0):
        if depth > 4:
            raise PatchError("árbol de recursos demasiado profundo")
        count = _u16(pe, dir_off + 12) + _u16(pe, dir_off + 14)
        for i in range(count):
            target = _u32(pe, dir_off + 16 + i * 8 + 4)
            if target & 0x80000000:
                walk(root + (target & 0x7FFFFFFF), depth + 1)
            else:
                leaves.append(root + target)

    walk(root)
    hii_leaf = None
    for leaf in leaves:
        rva, size = struct.unpack_from("<II", pe, leaf)
        off = rsrc["ro"] + (rva - rsrc["va"])
        if size > 24 and _u32(pe, off + 16) == size:  # lista de paquetes HII: la longitud coincide
            hii_leaf = (leaf, rva, size, off)
    if hii_leaf is None:
        raise PatchError("no se encontró el recurso HII")
    leaf, rva, size, off = hii_leaf
    if any(rsrc["ro"] + (struct.unpack_from("<I", pe, lf)[0] - rsrc["va"]) > off for lf in leaves if lf != leaf):
        raise PatchError("el recurso HII no es el último")
    if off + size < rsrc["ro"] + rsrc["rs"] - file_align:
        raise PatchError("hay datos tras el recurso HII")

    new_hii = _replace_hii_images(bytes(pe[off:off + size]), logo)
    new_rsrc = bytes(pe[rsrc["ro"]:off]) + new_hii
    new_rsrc += b"\0" * (_align(len(new_rsrc), max(file_align, 4)) - len(new_rsrc))
    struct.pack_into("<I", pe, leaf + 4, len(new_hii))

    reloc = after[0] if after else None
    reloc_data = bytes(pe[reloc["ro"]:reloc["ro"] + reloc["rs"]]) if reloc else b""
    new_vs = len(new_rsrc)
    struct.pack_into("<II", pe, rsrc["h"] + 8, new_vs, rsrc["va"])
    struct.pack_into("<I", pe, rsrc["h"] + 16, len(new_rsrc))
    struct.pack_into("<I", pe, dirs + 2 * 8 + 4, len(new_rsrc))
    end_va = rsrc["va"] + new_vs
    if reloc:
        new_va = _align(end_va, sec_align)
        struct.pack_into("<I", pe, reloc["h"] + 12, new_va)
        struct.pack_into("<I", pe, reloc["h"] + 20, rsrc["ro"] + len(new_rsrc))
        struct.pack_into("<I", pe, dirs + 5 * 8, new_va)
        end_va = new_va + reloc["vs"]
    struct.pack_into("<I", pe, opt + 56, _align(end_va, sec_align))  # SizeOfImage
    return bytes(pe[:rsrc["ro"]]) + new_rsrc + reloc_data


# ───────────────────────── parche del volumen DXE y del exterior ─────────────────────────

def _style_progress_bar(buf: bytearray, fv_off: int) -> None:
    """Cambia título y colores de la barra «Start boot option» (BdsDxe). Si no reconoce el código, no toca nada.

    En el código de BdsDxe hay dos `mov dword [rbp-x], 0x00FFFFFF` seguidos: el primero es el color del texto y
    el segundo el de la barra. Solo se parchea si el patrón aparece exactamente una vez.
    """
    bds = next((f for f in _files(buf, fv_off) if f.guid == BDS_DXE_GUID), None)
    if bds is None:
        return
    for sp, typ, ss, sh in _sections(buf, bds.off + bds.hsize, bds.off + bds.size):
        if typ != SEC_PE32:
            continue
        start, end = sp + sh, sp + ss
        image = bytes(buf[start:end])
        pair = list(re.finditer(rb"\xc7\x45([\x80-\xff])\xff\xff\xff\x00.{0,6}?\xc7\x45([\x80-\xff])\xff\xff\xff\x00",
                                image, re.S))
        title = BAR_TITLE_OLD.encode("utf-16le") + b"\0\0"
        if len(pair) == 1 and image.count(title) == 1 and len(BAR_TITLE) <= len(BAR_TITLE_OLD):
            m = pair[0]
            for group, color in ((1, TEXT_COLOR), (2, BAR_COLOR)):
                imm = start + m.start(group) + 1
                buf[imm:imm + 4] = bytes([color & 0xFF, color >> 8 & 0xFF, color >> 16 & 0xFF, 0])
            off = start + image.index(title)
            new = BAR_TITLE.encode("utf-16le")
            buf[off:off + len(title)] = new + b"\0" * (len(title) - len(new))
        return


def _patch_dxe_volume(buf: bytearray, fv_off: int, logo) -> bool:
    """Sustituye LogoDxe dentro del volumen DXE `fv_off`. False si el volumen no lo contiene."""
    target = next((f for f in _files(buf, fv_off) if f.guid == LOGO_DXE_GUID and f.type == FFS_DRIVER), None)
    if target is None:
        return False
    state = buf[target.off + 23]
    secs = list(_sections(buf, target.off + target.hsize, target.off + target.size))
    new_secs = []
    for sp, typ, ss, sh in secs:
        if typ == SEC_PE32:
            pe = _rebuild_pe(bytes(buf[sp + sh:sp + ss]), logo)
            new_secs.append(_section_bytes(typ, pe))
        else:
            new_secs.append(bytes(buf[sp:sp + ss]))
    if not any(t == SEC_PE32 for _, t, _, _ in secs):
        raise PatchError("LogoDxe sin imagen PE32")
    body = b""
    for s in new_secs:
        body += b"\0" * (_align(len(body), 4) - len(body)) + s
    new_file = _make_ffs_header(target.guid.bytes_le, FFS_DRIVER, target.attr & ~0x01, 24 + len(body), state) + body
    start, end = _free_start(buf, fv_off)
    if start + len(new_file) > end:
        raise PatchError("no cabe el logo nuevo en el volumen DXE")
    buf[start:start + len(new_file)] = new_file
    # el LogoDxe viejo se convierte en fichero de relleno (GUID a 0xFF, tipo PAD)
    pad_hdr = _make_ffs_header(b"\xff" * 16, FFS_PAD, target.attr & ~0x01, target.size, state)
    buf[target.off:target.off + 24] = pad_hdr
    _style_progress_bar(buf, fv_off)
    return True


def _patch_outer_file(buf: bytearray, fv_off: int, f: Ffs, logo) -> bool:
    """Si `f` contiene el volumen principal comprimido con LZMA y dentro está LogoDxe, lo parchea."""
    secs = list(_sections(buf, f.off + f.hsize, f.off + f.size))
    g = next(((sp, ss, sh) for sp, t, ss, sh in secs if t == SEC_GUID_DEFINED), None)
    if g is None:
        return False
    sp, ss, sh = g
    if uuid.UUID(bytes_le=bytes(buf[sp + sh:sp + sh + 16])) != LZMA_GUID:
        return False
    data_off = _u16(buf, sp + sh + 16)
    attrs = _u16(buf, sp + sh + 18)
    comp = bytes(buf[sp + data_off:sp + ss])
    props, dict_size, usize = comp[0], _u32(comp, 1), _u64(comp, 5)
    lc, lp, pb = props % 9, props // 9 % 5, props // 45
    flt = {"id": lzma.FILTER_LZMA1, "dict_size": dict_size, "lc": lc, "lp": lp, "pb": pb}
    raw = bytearray(lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[flt]).decompress(comp[13:], usize))
    if len(raw) != usize:
        raise PatchError("descompresión LZMA incompleta")

    done = False
    for isp, typ, iss, ish in list(_sections(raw, 0, len(raw))):
        if typ == SEC_FV_IMAGE:
            try:
                done |= _patch_dxe_volume(raw, isp + ish, logo)
            except PatchError:
                raise
    if not done:
        return False

    enc = {**flt, "preset": 9 | lzma.PRESET_EXTREME}
    packed = lzma.compress(bytes(raw), format=lzma.FORMAT_RAW, filters=[enc])
    payload = bytes([props]) + struct.pack("<IQ", dict_size, usize) + packed
    guided = _section_bytes(SEC_GUID_DEFINED, bytes(buf[sp + sh:sp + sh + 16]) + struct.pack("<HH", data_off, attrs)
                            + b"\0" * (data_off - sh - 20) + payload)
    rest = b""
    for osp, typ, oss, osh in secs:
        if osp != sp:
            rest += b"\0" * (_align(len(rest), 4) - len(rest)) if rest else b""
            rest += bytes(buf[osp:osp + oss])
    body = guided + (b"\0" * (_align(len(guided), 4) - len(guided)) + rest if rest else b"")
    new_file = _make_ffs_header(f.guid.bytes_le, f.type, f.attr & ~0x01, 24 + len(body), buf[f.off + 23]) + body

    length, hlen = _fv_header(buf, fv_off)
    fv_end = fv_off + length
    old_end = f.off + f.size
    if any(b != 0xFF for b in buf[old_end:fv_end]):
        raise PatchError("el volumen exterior tiene más ficheros tras FVMAIN_COMPACT")
    if f.off + len(new_file) > fv_end:
        raise PatchError("el firmware parcheado no cabe en el volumen")
    buf[f.off:fv_end] = new_file + b"\xff" * (fv_end - f.off - len(new_file))
    return True


def patch_image(data: bytes, logo) -> bytes:
    """Devuelve el OVMF_CODE con el logo cambiado. Lanza PatchError si no entiende el firmware."""
    buf = bytearray(data)
    pos, patched = 0, False
    while pos + 64 <= len(buf):
        if bytes(buf[pos + 40:pos + 44]) == b"_FVH":
            length, _ = _fv_header(buf, pos)
            for f in list(_files(buf, pos)):
                if f.type == FFS_FV_IMAGE and _patch_outer_file(buf, pos, f, logo):
                    patched = True
                    break
            if patched:
                break
            pos += max(length, 0x1000)
        else:
            pos += 0x1000
    if not patched:
        raise PatchError("no se encontró LogoDxe en el firmware")
    return bytes(buf)


def patched_firmware(code_path: str, logo_file: Path = UEFI_LOGO_FILE) -> Optional[str]:
    """Ruta de una copia de `code_path` con el logo de KEMU, o None si no se pudo parchear."""
    if code_path in _cache:
        return _cache[code_path]
    result = None
    try:
        src = Path(code_path)
        st = src.stat()
        logo = load_uefi_logo(logo_file)
        key = hashlib.sha1(f"{VERSION}|{src.resolve()}|{st.st_size}|{st.st_mtime_ns}|".encode()
                           + logo[2]).hexdigest()[:16]
        out = FIRMWARE_DIR / f"{src.stem}-kemu-{key}{src.suffix}"
        if not out.is_file() or out.is_symlink():
            ensure_private_dir(FIRMWARE_DIR)  # 0700, y la copia se escribe de forma atómica y sin seguir enlaces
            write_private_bytes(out, patch_image(src.read_bytes(), logo))
            for old in FIRMWARE_DIR.glob(f"{src.stem}-kemu-*{src.suffix}"):  # limpia copias antiguas
                if old != out:
                    old.unlink(missing_ok=True)
        result = str(out)
    except (PatchError, OSError, ValueError, lzma.LZMAError, struct.error, KeyError, IndexError) as exc:
        print(f"KEMU: no se pudo poner el logo en el firmware UEFI ({exc}); se usará el overlay.", file=sys.stderr)
    _cache[code_path] = result
    return result
