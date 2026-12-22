"""Dispositivos USB del anfitrión (Linux, vía sysfs)."""

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class USBDevice:
    vendor: int
    product: int
    label: str
    node: str

    @property
    def qemu_id(self) -> str:
        return f"host-{self.vendor:04x}-{self.product:04x}"

    def accessible(self) -> bool:
        return os.access(self.node, os.R_OK | os.W_OK)


USB_IDS = ("/usr/share/hwdata/usb.ids", "/usr/share/misc/usb.ids", "/var/lib/usbutils/usb.ids")


def load_ids(paths=USB_IDS) -> dict:
    """Base usb.ids: {fabricante: nombre, (fabricante, producto): nombre}."""
    for path in paths:
        try:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        names, vendor = {}, None
        for line in lines:
            try:
                if line.startswith("\t\t") or line.startswith("#") or not line.strip():
                    continue
                if line.startswith("\t"):
                    if vendor is not None:
                        names[vendor, int(line[1:5], 16)] = line[5:].strip()
                else:
                    vendor = int(line[:4], 16)
                    names[vendor] = line[4:].strip()
            except ValueError:
                vendor = None  # secciones de clases al final del archivo
        return names
    return {}


def list_usb(root: str = "/sys/bus/usb/devices", ids: dict | None = None) -> list[USBDevice]:
    ids = load_ids() if ids is None else ids
    found = []
    for path in sorted(Path(root).glob("*")):
        def read(key: str, default: str = "") -> str:
            try:
                return (path / key).read_text(errors="replace").strip()
            except OSError:
                return default

        try:
            if read("bDeviceClass") == "09":  # concentradores
                continue
            vendor, product = int(read("idVendor"), 16), int(read("idProduct"), 16)
            node = f"/dev/bus/usb/{int(read('busnum')):03d}/{int(read('devnum')):03d}"
        except ValueError:
            continue
        # primero lo que declara el aparato; lo que falte, de usb.ids
        maker = read("manufacturer") or ids.get(vendor, "")
        model = read("product") or ids.get((vendor, product), "")
        name = " ".join(filter(None, (maker, model))) or "Sin nombre"
        found.append(USBDevice(vendor, product, f"{name} [{vendor:04x}:{product:04x}]", node))
    return found


_NODE = re.compile(r"/dev/bus/usb/\d{3}/\d{3}")


def grant_access(device: USBDevice) -> None:
    """Da a tu usuario acceso de lectura/escritura a ese dispositivo USB (ACL, vía pkexec/polkit).

    Es temporal: vale hasta desconectar el aparato, así que no deja reglas permanentes ni abre todos los
    USB. Para que sea permanente, ver `allow_always`.
    """
    if device.accessible():
        return
    if not _NODE.fullmatch(device.node):
        raise RuntimeError(f"Ruta de dispositivo no válida: {device.node}")
    pkexec, setfacl = shutil.which("pkexec"), shutil.which("setfacl")
    if not pkexec:
        raise RuntimeError("Falta pkexec (paquete polkit) para pedir la autorización de administrador.")
    if not setfacl:
        raise RuntimeError("Falta setfacl (en Void: sudo xbps-install acl-progs).")
    _run_as_admin(device, [pkexec, setfacl, "-m", f"u:{os.getuid()}:rw", device.node])


# Se ejecuta como root. Todo lo variable llega como argumento ($1…), nunca dentro del texto del script.
# uaccess necesita (e)logind; GROUP/MODE cubren los sistemas con seatd o sin gestor de sesiones.
_RULE_SCRIPT = """set -e
rule=/etc/udev/rules.d/70-kemu-usb-$1-$2.rules
umask 022
printf 'SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="%s", ATTR{idProduct}=="%s", MODE="0660", GROUP="plugdev", TAG+="uaccess"\\n' "$1" "$2" > "$rule"
udevadm control --reload
udevadm trigger --subsystem-match=usb --attr-match=idVendor="$1" --attr-match=idProduct="$2"
udevadm settle --timeout=10
# acceso inmediato aunque tu sesión aún no esté en plugdev
if command -v setfacl >/dev/null; then setfacl -m "u:$3:rw" "$4"; fi
"""


def allow_always(device: USBDevice) -> None:
    """Instala una regla udev para este VID:PID: se autoriza una vez y no vuelve a pedirse al reconectar."""
    if not _NODE.fullmatch(device.node):
        raise RuntimeError(f"Ruta de dispositivo no válida: {device.node}")
    pkexec = shutil.which("pkexec")
    if not pkexec:
        raise RuntimeError("Falta pkexec (paquete polkit) para pedir la autorización de administrador.")
    _run_as_admin(device, [pkexec, "/bin/sh", "-c", _RULE_SCRIPT, "kemu-usb", f"{device.vendor:04x}",
                           f"{device.product:04x}", str(os.getuid()), device.node])


def _run_as_admin(device: USBDevice, command: list[str]) -> None:
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"No se pudo pedir la autorización: {e}") from e
    if result.returncode != 0 or not device.accessible():
        detail = (result.stderr or result.stdout).strip()[-300:]
        raise RuntimeError(f"No se obtuvo permiso para abrir {device.node}."
                           + (f"\n\n{detail}" if detail else ""))
