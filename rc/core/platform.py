"""Entorno gráfico del anfitrión: Wayland/X11 y ejecución dentro de una máquina virtual.

Se importa antes de crear QApplication, por eso no depende de Qt.
"""

import os
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

_DMI = Path("/sys/class/dmi/id")
_VM_VENDORS = ("qemu", "kvm", "vmware", "virtualbox", "innotek", "microsoft corporation", "xen",
               "parallels", "bochs", "bhyve", "red hat", "openstack", "google compute", "amazon ec2")


def session_type() -> str:
    """«wayland», «x11» o «unknown», según la sesión que tiene abierta el usuario."""
    kind = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if kind in ("wayland", "x11"):
        return kind
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    return "x11" if os.environ.get("DISPLAY") else "unknown"


def desktop() -> str:
    """Escritorio actual en minúsculas (p. ej. «kde», «gnome»)."""
    return os.environ.get("XDG_CURRENT_DESKTOP", "").lower()


def is_kde() -> bool:
    return "kde" in desktop() or bool(os.environ.get("KDE_FULL_SESSION"))


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip().lower()
    except OSError:
        return ""


@lru_cache(maxsize=1)
def hypervisor() -> str:
    """Nombre del hipervisor si KEMU corre dentro de una VM; cadena vacía si es hardware real."""
    tool = shutil.which("systemd-detect-virt")
    if tool:
        try:
            out = subprocess.run([tool, "--vm"], capture_output=True, text=True, timeout=3).stdout.strip()
            if out and out != "none":
                return out
        except (OSError, subprocess.TimeoutExpired):
            pass
    cpuinfo = _read(Path("/proc/cpuinfo"))
    flagged = any(" hypervisor" in line for line in cpuinfo.splitlines() if line.startswith("flags"))
    ident = " ".join(_read(_DMI / n) for n in ("sys_vendor", "product_name", "board_vendor"))
    named = next((v for v in _VM_VENDORS if v in ident), "")
    if named or flagged:
        return named or "desconocido"
    return ""


def in_vm() -> bool:
    return bool(hypervisor())


def kvm_available() -> bool:
    return os.access("/dev/kvm", os.R_OK | os.W_OK)


def kvm_problem() -> str:
    """Por qué no hay KVM (cadena vacía si funciona). Sin KVM la máquina va por emulación pura: muy lenta."""
    if kvm_available():
        return ""
    if not os.path.exists("/dev/kvm"):
        return ("No existe /dev/kvm: activa la virtualización (Intel VT-x / AMD-V) en la BIOS del equipo "
                "y carga el módulo del núcleo (sudo modprobe kvm_intel  o  sudo modprobe kvm_amd).")
    return ("Tu usuario no puede usar /dev/kvm. Añádete al grupo kvm con: sudo usermod -aG kvm $USER "
            "y vuelve a iniciar sesión (o reinicia).")


def configure_qt_environment() -> None:
    """Ajusta variables de Qt; no pisa nada que el usuario haya definido."""
    env = os.environ
    if "QT_QPA_PLATFORM" not in env:
        # Cada sesión usa su propio sistema, sin mezclar: X11 solo con xcb y Wayland solo con Wayland nativo
        kind = session_type()
        if kind == "wayland":
            env["QT_QPA_PLATFORM"] = "wayland"
        elif kind == "x11":
            env["QT_QPA_PLATFORM"] = "xcb"
    if in_vm():
        # Los controladores gráficos virtuales (QXL, virtio sin 3D, VMware) suelen dar un OpenGL
        # inestable. KEMU pinta por software, así que se evita cargarlo.
        env.setdefault("QT_XCB_GL_INTEGRATION", "none")
        env.setdefault("QT_QUICK_BACKEND", "software")
        env.setdefault("QT_OPENGL", "software")
        env.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
        env.setdefault("QT_WAYLAND_DISABLE_WINDOWDECORATION", "0")
