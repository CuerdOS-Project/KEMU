"""Formatos de disco virtual y operaciones de qemu-img (sin dependencias de Qt)."""

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Optional

from rc.core.procenv import clean_environment

# Formatos que KEMU reconoce (nombre de qemu -> etiqueta) y extensión habitual al crearlos
DISK_FORMATS = {
    "qcow2": "QCOW2 (QEMU, crece según se usa)",
    "raw": "RAW / IMG (sin cabecera, compatible con todo)",
    "vmdk": "VMDK (VMware)",
    "vdi": "VDI (VirtualBox)",
    "vhdx": "VHDX (Hyper-V)",
    "vpc": "VHD (Virtual PC / Hyper-V antiguo)",
    "qed": "QED (QEMU Enhanced Disk)",
    "qcow": "QCOW (QEMU antiguo)",
}
FORMAT_EXT = {"qcow2": "qcow2", "raw": "img", "vmdk": "vmdk", "vdi": "vdi", "vhdx": "vhdx",
              "vpc": "vhd", "qed": "qed", "qcow": "qcow"}
# Formatos en los que se puede crear un disco nuevo desde KEMU
CREATE_FORMATS = ("qcow2", "raw", "vmdk", "vdi", "vhdx", "vpc")
BACKING_FORMATS = ("qcow2", "qed", "qcow")  # admiten archivo base (disco diferencial)
COMPRESSIBLE = ("qcow2",)
FILE_FILTER = ("Discos virtuales (*.qcow2 *.qcow *.img *.raw *.vmdk *.vdi *.vhd *.vhdx *.qed);;"
               "Imágenes ISO (*.iso);;Todos (*)")
SUFFIXES = {".qcow2", ".qcow", ".img", ".raw", ".vmdk", ".vdi", ".vhd", ".vhdx", ".qed"}

_PROGRESS = re.compile(rb"\(\s*(\d+(?:\.\d+)?)/100%\)")


def disk_format(path: str, strict: bool = False) -> str:
    """Detecta el formato del disco por su cabecera (o pie, en los VHD fijos).

    Con `strict`, un archivo ilegible lanza PermissionError en vez de suponer «raw»: pasar un qcow2 como raw
    expone su cabecera al invitado y rompe el arranque."""
    try:
        if not os.path.isfile(path):
            return "raw"
        with open(path, "rb") as f:
            head = f.read(512)
            f.seek(0, 2)
            size = f.tell()
            tail = b""
            if size >= 512:
                f.seek(-512, 2)
                tail = f.read(512)
    except PermissionError as error:
        if strict:
            raise PermissionError(f"No tienes permiso para leer el disco {path}. Si es de una máquina protegida, "
                                  "cámbiala a clásica desde Propiedades para que KEMU lo exporte, o muévelo "
                                  "fuera del pool.") from error
        return "raw"
    except OSError:
        return "raw"
    if head[:4] == b"QFI\xfb":
        return "qcow" if head[4:8] == b"\0\0\0\1" else "qcow2"
    if head[:4] == b"KDMV" or head.startswith(b"# Disk DescriptorFile"):
        return "vmdk"
    if head[:8] == b"vhdxfile":
        return "vhdx"
    if head[:4] == b"<<< " and head[64:68] == b"\x7f\x10\xda\xbe":
        return "vdi"
    if head[:4] == b"QED\0":
        return "qed"
    if head[:8] == b"conectix" or tail[:8] == b"conectix":
        return "vpc"
    return "raw"


def is_iso(path: str) -> bool:
    return Path(path).suffix.lower() == ".iso"


class QemuImgError(RuntimeError):
    pass


def run_img(qemu_img: str, args: list[str], on_progress: Optional[Callable[[float], None]] = None,
            cancelled: Callable[[], bool] = lambda: False) -> str:
    """Ejecuta qemu-img. Con `on_progress` añade -p y reporta el avance (0-100)."""
    command = [qemu_img, *args]
    if on_progress and args and args[0] in ("convert", "commit", "check", "amend", "rebase"):
        command.insert(2, "-p")
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=clean_environment(), close_fds=True)
    except OSError as e:
        raise QemuImgError(f"No se pudo ejecutar {qemu_img}: {e}") from e
    out = bytearray()
    assert proc.stdout is not None
    buffer = b""
    while True:
        if cancelled():
            proc.kill()
            proc.wait()
            raise QemuImgError("Operación cancelada.")
        chunk = proc.stdout.read1(256) if hasattr(proc.stdout, "read1") else proc.stdout.read(256)
        if not chunk:
            break
        out += chunk
        buffer = (buffer + chunk)[-64:]
        match = None
        for match in _PROGRESS.finditer(buffer):
            pass
        if match and on_progress:
            on_progress(min(100.0, float(match.group(1))))
    stderr = proc.stderr.read() if proc.stderr else b""
    code = proc.wait()
    text = out.decode(errors="replace")
    if code != 0:
        detail = stderr.decode(errors="replace").strip() or text.strip()
        raise QemuImgError(detail or f"qemu-img terminó con el código {code}")
    return text


def info(qemu_img: str, path: str) -> dict:
    """`qemu-img info` como dict, sin bloquear el archivo (-U) para poder leer discos en uso."""
    import json
    out = run_img(qemu_img, ["info", "-U", "--output=json", path])
    return json.loads(out)


def create_disk(qemu_img: str, path: str, fmt: str, gib: int, prealloc: bool = False,
                backing: str = "", backing_fmt: str = "") -> None:
    if fmt not in DISK_FORMATS:
        raise QemuImgError(f"Formato no admitido: {fmt}")
    if Path(path).exists():
        raise QemuImgError(f"Ya existe el archivo:\n{path}")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    args = ["create", "-f", fmt]
    options = []
    if backing:
        options.append(f"backing_file={backing}")
        options.append(f"backing_fmt={backing_fmt or disk_format(backing)}")
    elif prealloc and fmt in ("qcow2", "raw"):
        options.append("preallocation=falloc")
    if options:
        args += ["-o", ",".join(o.replace(",", ",,") for o in options)]
    args.append(path)
    if not backing:
        args.append(f"{gib}G")
    run_img(qemu_img, args)


def convert_disk(qemu_img: str, src: str, dst: str, dst_fmt: str, compress: bool = False,
                 on_progress=None, cancelled=lambda: False) -> None:
    if Path(dst).exists():
        raise QemuImgError(f"Ya existe el archivo:\n{dst}")
    args = ["convert", "-f", disk_format(src), "-O", dst_fmt]
    if compress and dst_fmt in COMPRESSIBLE:
        args.append("-c")
    args += [src, dst]
    part = dst
    try:
        run_img(qemu_img, args, on_progress, cancelled)
    except BaseException:
        Path(part).unlink(missing_ok=True)
        raise


def resize_disk(qemu_img: str, path: str, gib: int, shrink: bool = False) -> None:
    args = ["resize", "-f", disk_format(path)]
    if shrink:
        args.append("--shrink")
    args += [path, f"{gib}G"]
    run_img(qemu_img, args)


def compact_disk(qemu_img: str, path: str, on_progress=None, cancelled=lambda: False) -> tuple[int, int]:
    """Reescribe el disco sin bloques vacíos. Devuelve (tamaño antes, tamaño después)."""
    fmt = disk_format(path)
    src = Path(path)
    tmp = src.with_name(src.name + ".compact")
    before = src.stat().st_size
    free = shutil.disk_usage(src.parent).free
    if free < before:
        raise QemuImgError(f"Hace falta espacio libre temporal (≈{before / 1024 ** 3:.1f} GiB) junto al disco.")
    tmp.unlink(missing_ok=True)
    try:
        run_img(qemu_img, ["convert", "-f", fmt, "-O", fmt, str(src), str(tmp)], on_progress, cancelled)
        os.replace(tmp, src)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return before, src.stat().st_size


def check_disk(qemu_img: str, path: str, repair: str = "") -> str:
    """repair: '' (solo comprobar), 'leaks' o 'all'."""
    args = ["check", "-f", disk_format(path)]
    if repair in ("leaks", "all"):
        args += ["-r", repair]
    args.append(path)
    return run_img(qemu_img, args)


def commit_disk(qemu_img: str, path: str, on_progress=None, cancelled=lambda: False) -> None:
    """Vuelca los cambios de un disco diferencial en su archivo base."""
    run_img(qemu_img, ["commit", "-f", disk_format(path), path], on_progress, cancelled)


def copy_disk(qemu_img: str, src: str, dst: str, on_progress=None, cancelled=lambda: False) -> str:
    """Copia independiente conservando el formato (se reescribe: sin bloques vacíos)."""
    fmt = disk_format(src)
    convert_disk(qemu_img, src, dst, fmt if fmt in DISK_FORMATS else "raw", False, on_progress, cancelled)
    return dst


def backing_chain(qemu_img: str, path: str) -> list[str]:
    try:
        data = info(qemu_img, path)
    except (QemuImgError, ValueError):
        return []
    chain = []
    while data.get("full-backing-filename") or data.get("backing-filename"):
        chain.append(data.get("full-backing-filename") or data["backing-filename"])
        try:
            data = info(qemu_img, chain[-1])
        except (QemuImgError, ValueError):
            break
    return chain


def default_extension(fmt: str) -> str:
    return FORMAT_EXT.get(fmt, "img")


def human_size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"
