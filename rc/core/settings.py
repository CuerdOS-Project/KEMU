"""Preferencias generales del gestor (~/.config/kemu/settings.json)."""

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from rc.core.secure_storage import ensure_private_dir, read_private_text, write_private_text

CONFIG_DIR = Path.home() / ".kemu"  # configuración del programa, ISOs descargadas e iconos
ISO_DIR = CONFIG_DIR / "iso"
LIBRARY_DIR = CONFIG_DIR / "library"  # biblioteca de imágenes de disco (catálogo + archivos importados)
OLD_CONFIG_DIR = Path.home() / ".config" / "kemu"  # versiones anteriores
VM_DIR = Path.home() / "kemu"  # una carpeta por máquina
LEGACY_VM_DIR = Path.home() / "Kemu VMs"  # carpeta de versiones anteriores
CLOSE_ACTIONS = {"ask": "Preguntar", "keep": "Dejarla encendida", "off": "Apagarla (ACPI)"}
# Tecla host (como en VirtualBox): clave -> (nombre, keysyms X11, código de tecla evdev+8)
HOST_KEYS = {
    "ctrl_r": ("Ctrl derecho", (0xFFE4,), 105),
    "alt_r": ("Alt derecho", (0xFFEA, 0xFE03), 108),
    "super_r": ("Super derecho", (0xFFEC,), 134),
    "shift_r": ("Mayús derecho", (0xFFE2,), 62),
}

_CHOICES = {"close_action": CLOSE_ACTIONS, "host_key": HOST_KEYS, "display_mode": ("fit", "stretch", "real"),
            "audio_backend": ("auto", "pa", "pipewire", "alsa")}


@dataclass
class Settings:
    qemu_bin: str = os.environ.get("QEMU_BIN", "qemu-system-x86_64")
    qemu_img: str = os.environ.get("QEMU_IMG", "qemu-img")
    use_kvm: bool = True
    audio_backend: str = "auto"
    default_memory: int = 2048
    default_cpus: int = 2
    disk_dir: str = str(Path.home())
    vm_dir: str = str(VM_DIR)
    open_window_on_start: bool = True
    scale_display: bool = True
    display_mode: str = "fit"  # fit, stretch o real
    auto_resize: bool = True
    close_action: str = "ask"
    hide_host_cursor: bool = False  # ocultar el cursor del anfitrión si el invitado dibuja el suyo
    host_key: str = "ctrl_r"  # libera ratón y teclado capturados
    boot_wait_ms: int = 700  # pausa de la pantalla de arranque (menú con Esc)
    vm_notice_seen: bool = False  # aviso de «KEMU dentro de una VM sin KVM»
    library_dir: str = str(LIBRARY_DIR)
    libvirt_uri: str = "qemu:///system"  # máquinas protegidas: libvirt del sistema, autorizado por polkit
    require_polkit: bool = True  # pedir la contraseña de administrador (pkexec/polkit) antes de usar libvirt
    polkit_agent: str = "agent-yelena"  # agente de polkit de la sesión que pedirá la autorización

    def __post_init__(self) -> None:
        self.path = CONFIG_DIR / "settings.json"
        self.load()

    def load(self) -> None:
        try:
            ensure_private_dir(self.path.parent)
            path = self.path if self.path.exists() else OLD_CONFIG_DIR / "settings.json"
            data = json.loads(read_private_text(path))
        except (OSError, ValueError, RecursionError):
            return
        if not isinstance(data, dict):
            return
        defaults = asdict(self)
        for key, default in defaults.items():
            value = data.get(key)
            # Solo se acepta el tipo esperado: un JSON manipulado no debe poner listas ni números donde va una ruta
            if key not in data or isinstance(value, bool) != isinstance(default, bool) or not isinstance(value, type(default)):
                continue
            if isinstance(value, str) and (len(value) > 4096 or "\0" in value):
                continue
            if key in _CHOICES and value not in _CHOICES[key]:
                continue
            if key == "libvirt_uri" and not value.startswith("qemu:///"):
                continue  # la rama protegida es siempre local; nada de qemu+ssh:// o hipervisores remotos
            if isinstance(value, int) and not isinstance(value, bool) and not 1 <= value <= 4 * 1024 * 1024:
                continue
            setattr(self, key, value)
        if Path(self.vm_dir).expanduser() == LEGACY_VM_DIR:
            self.vm_dir = str(VM_DIR)

    def save(self) -> None:
        ensure_private_dir(self.path.parent)
        write_private_text(self.path, json.dumps(asdict(self), indent=2))
