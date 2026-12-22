"""Máquinas protegidas: libvirt (qemu:///system) con autorización de polkit.

La rama «protegida» no lanza QEMU como el usuario: define la máquina en libvirt del sistema, que
la ejecuta con un usuario aparte y con sus perfiles de aislamiento (AppArmor/SELinux). Las
operaciones que lo requieren pasan por polkit; el agente de la sesión (agent-yelena) es quien
muestra el diálogo de autorización. KEMU no pide ni guarda ninguna contraseña.

- Consultar el estado usa una conexión de solo lectura: no requiere autorización.
- Iniciar, apagar, cambiar discos… abren (una vez) la conexión de escritura: ahí actúa polkit.
"""

import dataclasses
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional
from xml.etree import ElementTree as ET

from rc.core import disks as disk_tools
from rc.core.disks import default_extension, disk_format
from rc.core.procenv import clean_environment
from rc.core.secure_storage import open_private_log
from rc.core.vm import BRIDGE_RE, FIRMWARES, MAC_RE, NET_MODES, NETWORK_MODELS, UID_RE

try:  # python3-libvirt es opcional: sin él solo existen las máquinas clásicas
    import libvirt  # type: ignore
except ImportError:  # pragma: no cover - depende del sistema
    libvirt = None

DEFAULT_URI = "qemu:///system"
DEFAULT_IMAGES_DIR = "/var/lib/libvirt/images"
POOL_NAME = "default"
# Formatos que el pool de directorio de libvirt sabe crear por sí mismo
NATIVE_FORMATS = ("raw", "qcow2", "vmdk", "vdi", "vpc", "qed")
CHUNK = 1024 * 1024
AUTH_TEXT = "Esperando la autorización de polkit…"
STANDARD_POLKIT_AGENTS = {
    "agent-yelena",
    "polkit-gnome-authentication-agent-1",
    "polkit-kde-authentication-agent-1",
    "lxqt-policykit-agent",
    "mate-polkit",
    "xfce-polkit",
    "polkit-mate",
    "pantheon-polkit-agent",
    "ukui-polkit",
}
# Bus de KEMU -> (prefijo del nombre de dispositivo, bus de libvirt)
BUS_MAP = {"virtio": ("vd", "virtio"), "ide": ("hd", "ide"), "sata": ("sd", "sata"),
           "scsi": ("sd", "scsi"), "usb": ("sd", "usb")}
MODEL_MAP = {"virtio-vga": "virtio", "VGA": "vga", "qxl-vga": "qxl"}

# Hint típico cuando QEMU (usuario de libvirt) no puede leer un disco dentro de /home
PERMISSION_HINT = ("\n\nEl usuario con el que libvirt ejecuta QEMU debe poder leer los discos. Los de tu carpeta "
                   "personal suelen estar fuera de su alcance: KEMU puede moverlos por ti a la carpeta de "
                   "imágenes de libvirt (" + DEFAULT_IMAGES_DIR + ") al iniciar la máquina, o con «Mover».")


class LibvirtUnavailable(RuntimeError):
    code = "libvirt-unavailable"


class ProtectedVMError(RuntimeError):
    """Error explícito de la rama protegida; nunca debe activar QEMU clásico."""

    code = "protected-error"

    def __init__(self, message: str, code: str | None = None) -> None:
        self.code = code or self.code
        super().__init__(f"[{self.code}] {message}")


class StorageNotAccessible(RuntimeError):
    """Archivos de la máquina que el usuario de libvirt no puede alcanzar (p. ej. dentro de /home)."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        self.code = "storage-path"
        super().__init__("[storage-path] La rama protegida solo admite imágenes dentro del pool de libvirt "
                         f"({DEFAULT_IMAGES_DIR}) y accesibles por QEMU:\n" + "\n".join(paths))


def reachable(path: str) -> bool:
    """¿Pueden otros usuarios (el de libvirt/QEMU) llegar hasta el archivo?

    Hace falta permiso de paso (x) en todas las carpetas por encima. El propio archivo no importa:
    libvirt lo reetiqueta y le cambia el dueño al iniciar la máquina y lo devuelve al parar.
    """
    try:
        current = Path(path).resolve().parent
    except OSError:
        return False
    while True:
        try:
            if not current.stat().st_mode & stat.S_IXOTH:
                return False
        except OSError:
            return False
        if current.parent == current:
            return True
        current = current.parent


def available() -> bool:
    return libvirt is not None


def polkit_agent_running(name: str = "agent-yelena") -> bool:
    """Best-effort hint only; libvirt/polkit performs the actual authentication."""
    expected = set(STANDARD_POLKIT_AGENTS)
    if name:
        expected.add(Path(name).name)
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text().strip()
            if any(comm == candidate[:15] for candidate in expected):
                return True
            cmdline = (entry / "cmdline").read_bytes().split(b"\0")
            if any(Path(part.decode(errors="replace")).name in expected for part in cmdline[:2] if part):
                return True
        except OSError:
            continue
    return False


def domain_name(vm) -> str:
    """Nombre estable en libvirt (el visible va en <title>, así renombrar no rompe nada)."""
    return f"kemu-{vm.uid[:12]}"


def _el(parent: ET.Element, tag: str, text: str | None = None, **attrs) -> ET.Element:
    element = ET.SubElement(parent, tag, {k: str(v) for k, v in attrs.items()})
    if text is not None:
        element.text = str(text)
    return element


_SHARE_DENIED = ("/", "/etc", "/usr", "/boot", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/proc", "/sys",
                 "/dev", "/root", "/run", "/var", "/opt", "/srv")


def _render_node() -> str:
    """Primer nodo de render de la GPU (para virtio-gpu con 3D y egl-headless), o cadena vacía."""
    nodes = sorted(Path("/dev/dri").glob("renderD*"))
    return str(nodes[0]) if nodes else ""


def _share_problems(directory: str) -> list[str]:
    """La carpeta la exporta virtiofsd (que corre con los privilegios de libvirt): solo rutas razonables."""
    if not _safe_path(directory):
        return ["Ruta de carpeta compartida no válida."]
    try:
        real = Path(directory).resolve(strict=True)
    except (OSError, RuntimeError):
        return [f"La carpeta compartida no existe: {directory}"]
    if not real.is_dir():
        return [f"La carpeta compartida no es un directorio: {directory}"]
    text = str(real)
    if text in _SHARE_DENIED or any(text.startswith(d + "/") for d in _SHARE_DENIED if d not in ("/", "/srv", "/opt")):
        return [f"No se puede compartir una carpeta del sistema ({text}) con una máquina protegida."]
    return []


def blocking_problems(vm) -> list[str]:
    """Opciones de la máquina que la rama protegida no puede cumplir (se avisa al iniciar)."""
    problems = []
    if vm.accel3d and not _render_node():
        problems.append("No hay GPU disponible (/dev/dri/renderD*) para la aceleración 3D.")
    if vm.share_path and vm.share_mode == "smb":
        problems.append("Las carpetas compartidas por SMB solo existen en máquinas clásicas; usa «9p» (virtiofs).")
    if vm.share_path and vm.share_mode == "9p":
        problems.extend(_share_problems(vm.share_dir))
    buses = [vm.disk_bus] + [d["bus"] for d in vm.extra_disks]
    if "nvme" in buses:
        problems.append("El bus NVMe solo está disponible en máquinas clásicas.")
    for path in vm.disks:
        if path and disk_format(path) in ("vhdx", "vpc"):
            problems.append(f"El formato {disk_format(path)} no está permitido en máquinas protegidas; conviértelo a qcow2 o raw.")
    for number, adapter in enumerate(vm.adapters, start=1):
        if not adapter["enabled"]:
            continue
        if adapter["mode"] == "internal":
            problems.append(f"Adaptador {number}: la red interna solo existe en máquinas clásicas.")
        if adapter["mode"] == "nat" and adapter["forwards"]:
            problems.append(f"Adaptador {number}: las redirecciones de puertos solo existen en máquinas clásicas.")
    return problems


def _safe_path(value: str) -> bool:
    return isinstance(value, str) and os.path.isabs(value) and len(value) <= 4096 \
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def check_config(vm) -> None:
    """Lista cerrada de valores que pueden llegar al XML. El escapado de ElementTree evita la inyección de
    marcado, pero no que una configuración manipulada pida dispositivos o rutas que KEMU nunca ofrece."""
    errors = []
    if not isinstance(vm.uid, str) or not UID_RE.fullmatch(vm.uid):
        errors.append("Identificador de máquina no válido.")
    if not (isinstance(vm.memory, int) and 64 <= vm.memory <= 4 * 1024 * 1024):
        errors.append("Memoria fuera de rango.")
    if not (isinstance(vm.cpus, int) and 1 <= vm.cpus <= 512):
        errors.append("Número de CPU fuera de rango.")
    if vm.firmware not in FIRMWARES:
        errors.append("Firmware desconocido.")
    if vm.video not in MODEL_MAP:
        errors.append(f"Dispositivo de vídeo no permitido: {vm.video}")
    buses = [vm.disk_bus] + [d["bus"] for d in vm.extra_disks]
    if any(bus not in BUS_MAP for bus in buses):
        errors.append("Bus de disco no permitido.")
    for path in (*vm.disks, vm.iso):
        if path and not _safe_path(path):
            errors.append(f"Ruta no válida: {path!r}")
    if not vm.disk:
        errors.append("La máquina no tiene disco principal.")
    for number, adapter in enumerate(vm.adapters, start=1):
        if not adapter["enabled"]:
            continue
        if adapter["model"] not in NETWORK_MODELS or adapter["mode"] not in NET_MODES:
            errors.append(f"Adaptador {number}: modelo o modo no permitido.")
        if adapter["mac"] and not MAC_RE.match(adapter["mac"].lower()):
            errors.append(f"Adaptador {number}: dirección MAC no válida.")
        if adapter["mode"] == "bridge" and not BRIDGE_RE.fullmatch(adapter["bridge"]):
            errors.append(f"Adaptador {number}: nombre de puente no válido.")
    if errors:
        raise ValueError("\n".join(errors))


def domain_xml(vm, kvm: bool = True) -> str:
    """XML de dominio de libvirt equivalente a la configuración de la máquina.

    Nunca incluye <qemu:commandline> ni <hostdev> estáticos: `extra_args` de la máquina clásica se ignora aquí
    a propósito (sería ejecución de argumentos arbitrarios como root/qemu). Sonido, portapapeles, 3D y carpeta
    compartida solo salen de opciones cerradas de la máquina (virtiofs, audio, qemu-vdagent, egl-headless)."""
    problems = blocking_problems(vm)
    if problems:
        raise ValueError("\n".join(problems))
    check_config(vm)
    domain = ET.Element("domain", type="kvm" if kvm else "qemu")
    _el(domain, "name", domain_name(vm))
    _el(domain, "uuid", str(uuid.UUID(vm.uid)))
    _el(domain, "title", vm.name)
    _el(domain, "description", "Creada por KEMU (máquina protegida)")
    _el(domain, "memory", vm.memory, unit="MiB")
    _el(domain, "vcpu", vm.cpus)
    shared_dir = bool(vm.share_path and vm.share_mode == "9p")
    if shared_dir:  # virtiofs necesita memoria compartida con el invitado
        backing = _el(domain, "memoryBacking")
        _el(backing, "source", type="memfd")
        _el(backing, "access", mode="shared")
    os_el = _el(domain, "os", firmware="efi") if vm.firmware == "uefi" else _el(domain, "os")
    _el(os_el, "type", "hvm", arch="x86_64", machine="pc")
    _el(os_el, "bootmenu", enable="yes", timeout="700")
    features = _el(domain, "features")
    _el(features, "acpi")
    _el(features, "apic")
    if kvm:
        _el(domain, "cpu", mode="host-passthrough")
    _el(domain, "clock", offset="localtime" if vm.guest_os == "windows" else "utc")
    _el(domain, "on_poweroff", "destroy")
    _el(domain, "on_reboot", "restart")
    _el(domain, "on_crash", "destroy")
    devices = _el(domain, "devices")

    counters: dict[str, int] = {}

    def target(prefix: str) -> str:
        n = counters.get(prefix, 0)
        if n >= 26:
            raise ValueError("Demasiados discos en el mismo bus.")
        counters[prefix] = n + 1
        return f"{prefix}{chr(ord('a') + n)}"

    # La unidad de CD existe siempre (como en la rama clásica) para poder cambiar el disco en caliente
    cd = _el(devices, "disk", type="file", device="cdrom")
    _el(cd, "driver", name="qemu", type="raw")
    if vm.iso:
        _el(cd, "source", file=vm.iso)
    _el(cd, "target", dev=target("sd"), bus="sata")
    _el(cd, "readonly")
    if vm.iso:
        _el(cd, "boot", order="1")

    all_disks = [(vm.disk, vm.disk_bus, False)] + [(d["path"], d["bus"], d["readonly"]) for d in vm.extra_disks]
    if any(bus == "scsi" for _p, bus, _r in all_disks):
        _el(devices, "controller", type="scsi", index="0", model="virtio-scsi")
    for number, (path, bus, readonly) in enumerate(all_disks):
        prefix, lv_bus = BUS_MAP[bus]
        disk = _el(devices, "disk", type="file", device="disk")
        _el(disk, "driver", name="qemu", type=disk_format(path))
        _el(disk, "source", file=path)
        _el(disk, "target", dev=target(prefix), bus=lv_bus)
        if readonly:
            _el(disk, "readonly")
        if number == 0:
            _el(disk, "boot", order="2" if vm.iso else "1")

    _el(devices, "controller", type="usb", model="qemu-xhci")
    _el(devices, "input", type="tablet", bus="usb")
    # Sin puerto TCP ni socket accesible: la pantalla solo se abre pidiéndole a libvirt un descriptor
    # (virDomainOpenGraphicsFD), que exige la autorización de polkit. Ningún otro usuario del equipo
    # puede conectarse a la pantalla de la máquina.
    graphics = _el(devices, "graphics", type="vnc", autoport="no")
    _el(graphics, "listen", type="none")
    video = _el(devices, "video")
    if vm.accel3d:
        render = _render_node()
        if not render:
            raise ValueError("No hay GPU disponible (/dev/dri/renderD*) para la aceleración 3D.")
        # La imagen sigue saliendo por el descriptor VNC; egl-headless solo da el render a virtio-gpu
        egl = _el(devices, "graphics", type="egl-headless")
        _el(egl, "gl", rendernode=render)
        model = _el(video, "model", type="virtio", heads="1", primary="yes")
        _el(model, "acceleration", accel3d="yes")
    else:
        _el(video, "model", type=MODEL_MAP.get(vm.video, "virtio"))
    if vm.sound:
        # El audio sale por el servidor de sonido de tu sesión (PulseAudio/PipeWire-pulse). QEMU lo ejecuta
        # libvirt, así que su usuario debe poder abrir ese socket (ver README: user/group en qemu.conf).
        sound = _el(devices, "sound", model="ich9")
        _el(sound, "codec", type="duplex" if vm.microphone else "output")
        _el(sound, "audio", id="1")
        _el(devices, "audio", id="1", type="pulseaudio", serverName=f"/run/user/{os.getuid()}/pulse/native")
    if vm.clipboard:
        channel = _el(devices, "channel", type="qemu-vdagent")
        source = _el(channel, "source")
        _el(source, "clipboard", copypaste="yes")
        _el(channel, "target", type="virtio", name="com.redhat.spice.0")
    for index, adapter in enumerate(vm.adapters):
        if not adapter["enabled"] or adapter["mode"] == "isolated":
            continue  # «sin conexión»: la máquina no recibe interfaz
        if adapter["mode"] == "bridge":
            nic = _el(devices, "interface", type="bridge")
            _el(nic, "source", bridge=adapter["bridge"])
        else:
            nic = _el(devices, "interface", type="network")
            _el(nic, "source", network="default")
        _el(nic, "mac", address=(adapter["mac"] or vm.mac_of(index)).lower())
        _el(nic, "model", type=adapter["model"].replace("-net-pci", ""))
    if shared_dir:
        problems = _share_problems(vm.share_dir)
        if problems:
            raise ValueError("\n".join(problems))
        fs = _el(devices, "filesystem", type="mount", accessmode="passthrough")
        _el(fs, "driver", type="virtiofs")
        _el(fs, "source", dir=str(Path(vm.share_dir).resolve()))
        _el(fs, "target", dir="kemu")
    _el(devices, "memballoon", model="virtio")
    ET.indent(domain)
    return ET.tostring(domain, encoding="unicode")


def _usb_id(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFF:
        raise ValueError("Identificador USB fuera de rango.")
    return value


def usb_xml(vendor: int, product: int) -> str:
    vendor, product = _usb_id(vendor), _usb_id(product)
    hostdev = ET.Element("hostdev", mode="subsystem", type="usb", managed="yes")
    source = _el(hostdev, "source")
    _el(source, "vendor", id=f"0x{vendor:04x}")
    _el(source, "product", id=f"0x{product:04x}")
    return ET.tostring(hostdev, encoding="unicode")


def cdrom_xml(target: str, path: str) -> str:
    if not re.fullmatch(r"[a-z]{2,3}", target) or (path and not _safe_path(path)):
        raise ValueError("Unidad o ruta de CD no válida.")
    disk = ET.Element("disk", type="file", device="cdrom")
    _el(disk, "driver", name="qemu", type="raw")
    if path:
        _el(disk, "source", file=path)
    _el(disk, "target", dev=target, bus="sata")
    _el(disk, "readonly")
    return ET.tostring(disk, encoding="unicode")


class LibvirtBackend:
    def __init__(self, settings) -> None:
        self.settings = settings
        # La interfaz le pone aquí un ejecutor con ventana de espera (autorizar puede tardar)
        self.busy: Callable[[str, Callable], object] = lambda text, func: func()
        self._ro = None
        self._rw = None
        self._ro_failed = 0.0
        self._ro_lock = threading.Lock()
        self._rw_lock = threading.Lock()
        self.starting: set[str] = set()
        self._merge_script: Optional[str] = None
        self.sound_wanted: Callable[[], bool] = lambda: False  # lo fija el gestor: ¿alguna protegida lleva sonido?
        self.audio_reason = ""
        self.notice = ""  # aviso no fatal tras iniciar (la interfaz lo muestra y lo borra)

    @property
    def uri(self) -> str:
        return self.settings.libvirt_uri or DEFAULT_URI

    # --- Conexiones ----------------------------------------------------------

    def _need_module(self) -> None:
        if libvirt is None:
            raise LibvirtUnavailable("[libvirt-unavailable] Las máquinas protegidas necesitan el módulo "
                                     "de Python de libvirt (paquete python3-libvirt) y el servicio único "
                                     "de libvirt activo.")

    def read_conn(self):
        """Conexión de solo lectura: estado y datos, sin pedir autorización. None si no hay libvirt."""
        if libvirt is None:
            return None
        with self._ro_lock:
            if self._ro is not None:
                try:
                    if self._ro.isAlive():
                        return self._ro
                except libvirt.libvirtError:
                    pass
                self._ro = None
            if time.monotonic() - self._ro_failed < 15:
                return None
            try:
                self._ro = libvirt.openReadOnly(self.uri)
            except libvirt.libvirtError:
                self._ro_failed = time.monotonic()
                self._ro = None
            return self._ro

    def _elevate(self) -> None:
        """Pide la contraseña de administrador con polkit (pkexec) antes de abrir la conexión de gestión.

        Si tu usuario está en el grupo `libvirt`, libvirtd lo deja pasar sin preguntar nada; esta puerta hace que
        KEMU pida siempre autorización. El agente de polkit de la sesión muestra el diálogo."""
        if not getattr(self.settings, "require_polkit", True):
            return
        script, self._merge_script = self._merge_script, None  # las ACL de sonido viajan en esta misma autorización
        if script is None and self.sound_wanted():
            script = self._audio_script() or None  # la primera conexión (antes de iniciar nada) ya las incluye
        pkexec, true = shutil.which("pkexec"), shutil.which("true")
        if not pkexec or not true:
            raise ProtectedVMError("Falta pkexec (polkit) para pedir la autorización de administrador. "
                                   "Instálalo o desactiva «require_polkit» en la configuración de KEMU.",
                                   "polkit-denied")
        try:
            result = subprocess.run([pkexec, "/bin/sh", "-c", script] if script else [pkexec, true],
                                    stdin=subprocess.DEVNULL, capture_output=True,
                                    env=clean_environment(), timeout=180)
        except subprocess.TimeoutExpired as e:
            raise ProtectedVMError("Se agotó el tiempo esperando la contraseña de administrador.",
                                   "polkit-denied") from e
        except OSError as e:
            raise ProtectedVMError(f"No se pudo ejecutar pkexec: {e}", "polkit-denied") from e
        if result.returncode != 0:
            hint = "" if polkit_agent_running(self.settings.polkit_agent) else \
                "\n\nNo se detectó un agente de polkit en esta sesión; inicia el de tu escritorio."
            raise ProtectedVMError("Autorización de administrador rechazada o cancelada." + hint, "polkit-denied")

    def _open_rw(self):
        self._elevate()
        try:
            return libvirt.open(self.uri)  # aquí polkit llama al agente de la sesión
        except libvirt.libvirtError as e:
            hint = ""
            if not polkit_agent_running(self.settings.polkit_agent):
                hint = ("\n\nNo se detectó un agente de autenticación Polkit conocido en esta sesión. "
                        "Inicia el agente Polkit normal de tu escritorio y vuelve a intentarlo; "
                        "no es necesario instalar agent-yelena.")
            raise ProtectedVMError(f"No se pudo conectar con libvirt ({self.uri}):\n{e}{hint}",
                                   "polkit-denied" if hint else "libvirt-connection") from e

    def write_conn(self, allow_prompt: bool = True):
        """Conexión con permisos de gestión. La primera vez pide la autorización de polkit."""
        self._need_module()
        with self._rw_lock:
            if self._rw is not None:
                try:
                    if self._rw.isAlive():
                        return self._rw
                except libvirt.libvirtError:
                    pass
                self._rw = None
            if not allow_prompt:
                raise ProtectedVMError("Aún no hay autorización de libvirt.", "polkit-denied")
            self._rw = self.busy(f"{AUTH_TEXT}\n(el agente Polkit de tu sesión mostrará el diálogo)", self._open_rw)
            return self._rw

    def authorized(self) -> bool:
        return self._rw is not None

    # --- Dominios ------------------------------------------------------------

    def _lookup(self, conn, vm):
        try:
            return conn.lookupByName(domain_name(vm))
        except libvirt.libvirtError:
            return None

    def defined(self, vm) -> bool:
        conn = self.read_conn()
        return bool(conn and self._lookup(conn, vm))

    def state(self, vm) -> str:
        """Los mismos estados que usa la rama clásica: running, paused, prelaunch, shutdown, detenida."""
        conn = self.read_conn()
        if conn is None:
            raise ProtectedVMError(f"No se pudo consultar el estado en {self.uri}; "
                                   "el servicio libvirt no está disponible.", "libvirt-connection")
        dom = self._lookup(conn, vm)
        if dom is None:
            self.starting.discard(vm.name)
            return "detenida"
        try:
            code = dom.info()[0]
        except libvirt.libvirtError:
            return "detenida"
        if code == libvirt.VIR_DOMAIN_PAUSED and vm.name in self.starting:
            return "prelaunch"
        if code != libvirt.VIR_DOMAIN_PAUSED:
            self.starting.discard(vm.name)
        if code in (libvirt.VIR_DOMAIN_RUNNING, libvirt.VIR_DOMAIN_BLOCKED):
            return "running"
        if code in (libvirt.VIR_DOMAIN_PAUSED, libvirt.VIR_DOMAIN_PMSUSPENDED):
            return "paused"
        if code in (libvirt.VIR_DOMAIN_SHUTDOWN, libvirt.VIR_DOMAIN_CRASHED):
            return "shutdown"
        return "detenida"

    def _wrap(self, error: Exception) -> RuntimeError:
        text = str(error)
        if "ermission denied" in text or "ermiso denegado" in text:
            text += PERMISSION_HINT
        return RuntimeError(text)

    def qemu_user(self) -> str:
        """Usuario con el que libvirt ejecuta QEMU (`user` de /etc/libvirt/qemu.conf, o el primero habitual)."""
        try:
            for line in Path("/etc/libvirt/qemu.conf").read_text(errors="replace").splitlines():
                match = re.match(r'\s*user\s*=\s*["\']?([A-Za-z0-9_.-]{1,32})["\']?\s*(#.*)?$', line)
                if match:
                    return match.group(1)
        except OSError:
            pass
        import pwd
        for name in ("libvirt-qemu", "qemu", "libvirt"):
            try:
                pwd.getpwnam(name)
                return name
            except KeyError:
                continue
        return "root"

    def _audio_script(self) -> Optional[str]:
        """Orden `setfacl` que da a QEMU acceso al sonido de tu sesión.

        Devuelve "" si ya está concedido y None si no se puede (el motivo queda en `audio_reason`).
        Solo rutas fijas de /run/user/<tu uid> y un nombre de usuario validado."""
        import pwd
        user = self.qemu_user()
        extra = "/usr/bin:/bin:/usr/sbin:/sbin"
        setfacl = shutil.which("setfacl") or shutil.which("setfacl", path=extra)
        base = Path(f"/run/user/{os.getuid()}")
        socket_path = base / "pulse" / "native"
        self.audio_reason = ""
        if not setfacl:
            self.audio_reason = ("No se encuentra el comando setfacl. Instala el paquete que lo trae (en Void "
                                 "suele ser acl-progs: sudo xbps-install acl-progs; compruébalo con "
                                 "xbps-query -Rs acl) y vuelve a iniciar la máquina.")
            return None
        if not socket_path.exists():
            self.audio_reason = f"No existe {socket_path}: activa pipewire-pulse o PulseAudio en tu sesión."
            return None
        if user == "root":
            return None
        try:
            pwd.getpwnam(user)
        except KeyError:
            return None
        targets = ((base, "x"), (base / "pulse", "x"), (socket_path, "rw"))
        getfacl = shutil.which("getfacl") or shutil.which("getfacl", path=extra)
        if getfacl and all(self._has_acl(getfacl, str(t), user, p) for t, p in targets):
            return ""  # ya concedido: sin pedir contraseña
        return " && ".join(
            f"{shlex.quote(setfacl)} -m {shlex.quote(f'u:{user}:{perm},m::{perm}' if perm == 'x' else f'u:{user}:{perm}')} "
            f"{shlex.quote(str(t))}" for t, perm in targets)

    def _run_pkexec(self, script: str) -> bool:
        pkexec = shutil.which("pkexec") or shutil.which("pkexec", path="/usr/bin:/bin")
        if not pkexec:
            self.audio_reason = "Falta pkexec (polkit) para pedir la contraseña de administrador."
            return False
        result = subprocess.run([pkexec, "/bin/sh", "-c", script], stdin=subprocess.DEVNULL, capture_output=True,
                                env=clean_environment(), timeout=180)
        return result.returncode == 0

    def _grant_audio_access(self) -> bool:
        """Da acceso al sonido a QEMU (una contraseña de administrador si hace falta)."""
        script = self._audio_script()
        if script is None:
            return False
        return True if not script else self._run_pkexec(script)

    def _audio_diagnostics(self) -> str:
        """Estado de las ACL de las tres rutas de sonido, para ver por qué QEMU no llega al socket."""
        extra = "/usr/bin:/bin:/usr/sbin:/sbin"
        getfacl = shutil.which("getfacl") or shutil.which("getfacl", path=extra)
        base = f"/run/user/{os.getuid()}"
        if not getfacl:
            return ""
        lines = []
        for target in (base, base + "/pulse", base + "/pulse/native"):
            try:
                out = subprocess.run([getfacl, "-p", target], stdin=subprocess.DEVNULL, capture_output=True,
                                     text=True, env=clean_environment(), timeout=10).stdout
            except (OSError, subprocess.TimeoutExpired):
                continue
            keep = [x for x in out.splitlines() if x.startswith(("user:", "mask", "other"))]
            lines.append(target.replace(base, "run/user") + ": " + " ".join(k for k in keep if k))
        return "\n\nACL:\n" + "\n".join(lines) if lines else ""

    @staticmethod
    def _has_acl(getfacl: str, path: str, user: str, perm: str = "x") -> bool:
        """¿Tiene `user` esos permisos EFECTIVOS? (una máscara a cero anula la entrada, p. ej. tras un chmod)"""
        try:
            out = subprocess.run([getfacl, "-p", path], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 env=clean_environment(), timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            return False
        for line in out.splitlines():
            if line.startswith(f"user:{user}:"):
                granted = line.split(":", 2)[2].split()[0]
                effective = line.split("#effective:")[1].strip() if "#effective:" in line else granted
                return all(c in effective for c in perm)
        return False

    def start(self, vm, kvm: bool) -> None:
        """Define (o actualiza) la máquina en libvirt y la arranca en pausa."""
        self._need_module()
        self.check_storage(vm)  # fallo cerrado: nada fuera del pool llega a libvirt (que lo reetiquetaría como root)
        # Si la máquina lleva sonido, las ACL se piden en la MISMA autorización que abre la conexión (una contraseña)
        script = self._audio_script() if vm.sound else ""
        self._merge_script = script or None
        conn = self.write_conn()
        if self._merge_script:  # la conexión ya estaba abierta: no hubo autorización en la que meterlas
            self._run_pkexec(self._merge_script)
            self._merge_script = None
        try:
            dom = self._lookup(conn, vm)
            if dom is not None and dom.isActive():
                raise RuntimeError("La máquina virtual ya está en ejecución")
            try:
                dom = conn.defineXML(domain_xml(vm, kvm))
                dom.createWithFlags(libvirt.VIR_DOMAIN_START_PAUSED)
            except libvirt.libvirtError as e:
                text = str(e).lower()
                if not (vm.sound and ("pulseaudio" in text or "audio" in text)):
                    raise
                # QEMU lo lanza libvirt con otro usuario, que no alcanza tu servidor de sonido. Se le da acceso
                # (con la contraseña de administrador, vía pkexec) y se reintenta; si tampoco así, sin audio.
                try:
                    if self._grant_audio_access():
                        dom = conn.defineXML(domain_xml(vm, kvm))
                        dom.createWithFlags(libvirt.VIR_DOMAIN_START_PAUSED)
                        self.starting.add(vm.name)
                        return
                except libvirt.libvirtError as retry_error:
                    self.audio_reason = "Error tras darle acceso: " + str(retry_error).strip()[:600]
                quiet = dataclasses.replace(vm, sound=False, microphone=False)
                dom = conn.defineXML(domain_xml(quiet, kvm))
                dom.createWithFlags(libvirt.VIR_DOMAIN_START_PAUSED)
                self.notice = ("La máquina arrancó SIN sonido: QEMU (" + self.qemu_user() + ") no pudo conectar "
                               "con tu servidor de audio.\n" +
                               (getattr(self, "audio_reason", "") or "Ni siquiera dándole acceso; revisa que "
                                "PulseAudio/PipeWire-pulse esté activo.") + self._audio_diagnostics())
                self.audio_reason = ""
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e
        self.starting.add(vm.name)

    def define(self, vm, kvm: bool = True) -> None:
        """Create or update the persistent domain; libvirt/Polkit authorizes the edit."""
        self._need_module()
        xml = domain_xml(vm, kvm)
        conn = self.write_conn()
        try:
            conn.defineXML(xml)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e

    def _dom_rw(self, vm):
        conn = self.write_conn()
        dom = self._lookup(conn, vm)
        if dom is None:
            raise RuntimeError("La máquina no está definida en libvirt.")
        return dom

    def power(self, vm, action: str) -> None:
        """action: powerdown, reset, pause, resume, destroy."""
        dom = self._dom_rw(vm)
        try:
            {"powerdown": dom.shutdown, "reset": lambda: dom.reset(0), "pause": dom.suspend,
             "resume": dom.resume, "destroy": dom.destroy}[action]()
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e
        if action in ("resume", "destroy"):
            self.starting.discard(vm.name)

    def forget(self, vm) -> None:
        """Quita la definición de libvirt (la máquina deja de existir allí; los discos se conservan)."""
        self._need_module()
        ro = self.read_conn()
        if ro is not None and self._lookup(ro, vm) is None:
            return
        dom = self._dom_rw(vm)
        try:
            if dom.isActive():
                dom.destroy()
            flags = getattr(libvirt, "VIR_DOMAIN_UNDEFINE_NVRAM", 0)
            dom.undefineFlags(flags)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e

    def vnc_port(self, vm) -> Optional[int]:
        conn = self.read_conn()
        dom = self._lookup(conn, vm) if conn else None
        if dom is None:
            return None
        try:
            root = ET.fromstring(dom.XMLDesc(0))
        except (libvirt.libvirtError, ET.ParseError):
            return None
        graphics = root.find("./devices/graphics[@type='vnc']")
        if graphics is None:
            return None
        listen = graphics.find("listen")
        if listen is not None and listen.get("type") == "none":
            # En la rama protegida la pantalla solo se obtiene mediante FD.
            # Nunca devolver 5900+ ni hacer que el llamador intente TCP.
            return None
        try:
            port = int(graphics.get("port", "-1"))
        except ValueError:
            return None
        return port if port > 0 else None

    def screenshot(self, vm, path: str) -> None:
        """Miniatura. Nunca pide autorización: solo se hace si ya se autorizó antes."""
        conn = self.write_conn(allow_prompt=False)
        dom = self._lookup(conn, vm)
        if dom is None:
            raise RuntimeError("Sin dominio")
        stream = conn.newStream()
        try:
            dom.screenshot(stream, 0)
            fd = open_private_log(path)  # 0600, sin seguir enlaces simbólicos
            with os.fdopen(fd, "wb") as f:
                def sink(_stream, data, _opaque):
                    f.write(data)
                    return len(data)
                stream.recvAll(sink, None)
            stream.finish()
        except libvirt.libvirtError as e:
            raise RuntimeError(str(e)) from e

    # --- CD y USB --------------------------------------------------------------

    def _cdrom_target(self, dom) -> str:
        root = ET.fromstring(dom.XMLDesc(0))
        target = root.find("./devices/disk[@device='cdrom']/target")
        return target.get("dev", "sda") if target is not None else "sda"

    def current_disc(self, vm) -> str:
        conn = self.read_conn()
        dom = self._lookup(conn, vm) if conn else None
        if dom is None:
            return vm.iso
        try:
            source = ET.fromstring(dom.XMLDesc(0)).find("./devices/disk[@device='cdrom']/source")
        except (libvirt.libvirtError, ET.ParseError):
            return vm.iso
        return source.get("file", "") if source is not None else ""

    def set_disc(self, vm, path: str) -> None:
        if path:
            self.check_storage(vm, [path], chain=False)
        dom = self._dom_rw(vm)
        flags = libvirt.VIR_DOMAIN_AFFECT_CONFIG
        if dom.isActive():
            flags |= libvirt.VIR_DOMAIN_AFFECT_LIVE
        try:
            dom.updateDeviceFlags(cdrom_xml(self._cdrom_target(dom), path), flags)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e

    def usb_attached(self, vm) -> set[str]:
        conn = self.read_conn()
        dom = self._lookup(conn, vm) if conn else None
        found: set[str] = set()
        if dom is None:
            return found
        try:
            root = ET.fromstring(dom.XMLDesc(0))
        except (libvirt.libvirtError, ET.ParseError):
            return found
        for hostdev in root.findall("./devices/hostdev[@type='usb']/source"):
            vendor, product = hostdev.find("vendor"), hostdev.find("product")
            try:
                found.add(f"host-{int(vendor.get('id'), 16):04x}-{int(product.get('id'), 16):04x}")
            except (AttributeError, TypeError, ValueError):
                continue
        return found

    def usb_attach(self, vm, device) -> None:
        dom = self._dom_rw(vm)
        try:
            dom.attachDeviceFlags(usb_xml(device.vendor, device.product), libvirt.VIR_DOMAIN_AFFECT_LIVE)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e

    def usb_detach(self, vm, device) -> None:
        dom = self._dom_rw(vm)
        try:
            dom.detachDeviceFlags(usb_xml(device.vendor, device.product), libvirt.VIR_DOMAIN_AFFECT_LIVE)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e

    # --- Pantalla por descriptor (como GNOME Boxes) ----------------------------

    def open_display(self, vm, allow_prompt: bool = False) -> socket.socket:
        """Socket ya conectado a la pantalla de la máquina; no usa ningún puerto de red."""
        self._need_module()
        conn = self.write_conn(allow_prompt=allow_prompt)
        dom = self._lookup(conn, vm)
        if dom is None:
            raise RuntimeError("La máquina no está definida en libvirt.")
        try:
            fd = dom.openGraphicsFD(0, getattr(libvirt, "VIR_DOMAIN_OPEN_GRAPHICS_SKIPAUTH", 1))
        except libvirt.libvirtError as e:
            raise ProtectedVMError("No se pudo abrir la pantalla de la máquina mediante "
                                   f"virDomainOpenGraphicsFD:\n{e}", "graphics-fd") from e
        if not isinstance(fd, int) or fd < 0:
            raise ProtectedVMError("libvirt devolvió un descriptor de pantalla inválido.", "graphics-fd")
        return socket.socket(fileno=fd)

    # --- Almacenamiento en el pool de libvirt -----------------------------------

    def images_dir(self) -> str:
        """Carpeta de imágenes del pool (sin pedir autorización; la de por defecto si aún no existe)."""
        conn = self.read_conn()
        if conn is not None:
            try:
                for pool in conn.listAllStoragePools():
                    path = ET.fromstring(pool.XMLDesc(0)).findtext("./target/path")
                    if pool.name() == POOL_NAME and path:
                        return path
            except (libvirt.libvirtError, ET.ParseError):
                pass
        return DEFAULT_IMAGES_DIR

    def _pool(self, conn):
        """El pool «default» (o uno de directorio con la carpeta estándar); lo crea y arranca si hace falta."""
        found = None
        for pool in conn.listAllStoragePools():
            try:
                root = ET.fromstring(pool.XMLDesc(0))
            except ET.ParseError:
                continue
            if root.get("type") != "dir":
                continue
            if pool.name() == POOL_NAME or root.findtext("./target/path") == DEFAULT_IMAGES_DIR:
                found = pool
                if pool.name() == POOL_NAME:
                    break
        try:
            if found is None:
                xml = (f"<pool type='dir'><name>{POOL_NAME}</name><target><path>{DEFAULT_IMAGES_DIR}</path>"
                       "</target></pool>")
                found = conn.storagePoolDefineXML(xml, 0)
                found.build(0)
                found.setAutostart(1)
            if not found.isActive():
                found.create(0)
            found.refresh(0)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e
        return found

    @staticmethod
    def _volume_xml(name: str, capacity: int, fmt: str, allocation: int = 0) -> str:
        vol = ET.Element("volume")
        _el(vol, "name", name)
        _el(vol, "capacity", capacity, unit="bytes")
        _el(vol, "allocation", allocation, unit="bytes")
        target = _el(vol, "target")
        _el(target, "format", type=fmt)
        # No fijar owner/group/mode desde la sesión del usuario. En qemu:///system
        # dynamic_ownership/remember_owner y la política del pool/qemu.conf son la
        # autoridad del ciclo DAC/ACL; intentar imponer leo:leo aquí deja el volumen
        # incoherente o induce a usar sudo/chown desde la GUI.
        return ET.tostring(vol, encoding="unicode")

    @staticmethod
    def _free_name(pool, base: str, ext: str) -> str:
        existing = set(pool.listVolumes())
        name, number = f"{base}.{ext}", 2
        while name in existing:
            name, number = f"{base}-{number}.{ext}", number + 1
        return name

    def create_disk(self, base: str, fmt: str, gib: int, prealloc: bool = False) -> str:
        """Crea un disco nuevo como volumen del pool de libvirt y devuelve su ruta."""
        self._need_module()
        conn = self.write_conn()
        pool = self._pool(conn)
        name = self._free_name(pool, f"kemu-{base}", default_extension(fmt))
        capacity = gib * 1024 ** 3
        if fmt not in NATIVE_FORMATS:
            raise ValueError(f"El formato {fmt} no se puede crear directamente en la carpeta de libvirt. "
                             "Crea un disco qcow2 o raw y conviértelo después.")
        allocation = capacity if prealloc and fmt in ("qcow2", "raw") else 0
        try:
            vol = pool.createXML(self._volume_xml(name, capacity, fmt, allocation), 0)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e
        return vol.path()

    def in_pool(self, path: str) -> bool:
        try:
            return Path(path).resolve().is_relative_to(Path(self.images_dir()).resolve())
        except OSError:
            return False

    def _volume(self, conn, path: str):
        try:
            return conn.storageVolLookupByPath(path)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e

    def volume_info(self, path: str, prompt: bool = True) -> dict:
        """Formato, tamaños y archivo base de un volumen del pool, leídos por libvirt (no por qemu-img).

        Con `prompt` pide la autorización de administrador; sin ella solo usa una conexión ya autorizada o la de
        solo lectura."""
        self._need_module()
        conn = self.write_conn() if prompt or self.authorized() else self.read_conn()
        if conn is None:
            raise LibvirtUnavailable("[libvirt-unavailable] No se pudo conectar con libvirt.")
        vol = self._volume(conn, path)
        try:
            _kind, capacity, allocation = vol.info()
            root = ET.fromstring(vol.XMLDesc(0))
        except (libvirt.libvirtError, ET.ParseError) as e:
            raise self._wrap(e) from e
        fmt = root.find("./target/format")
        data = {"format": fmt.get("type") if fmt is not None else "raw",
                "virtual-size": capacity, "actual-size": allocation}
        backing = root.findtext("./backingStore/path")
        if backing:
            data["backing-filename"] = backing
        return data

    def resize_volume(self, path: str, gib: int) -> None:
        self._need_module()
        vol = self._volume(self.write_conn(), path)
        try:
            vol.resize(gib * 1024 ** 3, 0)
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e

    def convert_volume(self, path: str, fmt: str, base: str) -> str:
        """Copia un volumen del pool a otro formato dentro del mismo pool y devuelve la ruta nueva."""
        self._need_module()
        if fmt not in NATIVE_FORMATS:
            raise ValueError(f"El formato {fmt} no se puede crear en la carpeta de libvirt.")
        conn = self.write_conn()
        source = self._volume(conn, path)
        pool = self._pool(conn)
        name = self._free_name(pool, f"kemu-{base}", default_extension(fmt))
        try:
            capacity = source.info()[1]
            return pool.createXMLFrom(self._volume_xml(name, capacity, fmt), source, 0).path()
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e

    def import_file(self, src: str, base: str = "", move: bool = False,
                    on_progress: Optional[Callable[[int], None]] = None,
                    cancelled: Callable[[], bool] = lambda: False) -> str:
        """Copia (o mueve) un archivo al pool de libvirt subiéndolo por la propia API; devuelve la ruta nueva."""
        self._need_module()
        source = Path(src)
        # Un único descriptor para tamaño, lectura y comprobación final: sin carrera entre stat() y open()
        fd = os.open(source, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"No es un archivo regular: {src}")
            size = info.st_size
            conn = self.write_conn()
            pool = self._pool(conn)
            name = self._free_name(pool, f"kemu-{base or source.stem}", source.suffix.lstrip(".") or "img")
            try:
                # El formato real lo detecta KEMU por la cabecera al definir la máquina
                vol = pool.createXML(self._volume_xml(name, max(size, 1), "raw"), 0)
            except libvirt.libvirtError as e:
                raise self._wrap(e) from e
            stream = conn.newStream(0)
            try:
                vol.upload(stream, 0, size, 0)
                sent = 0
                with os.fdopen(os.dup(fd), "rb") as f:
                    while chunk := f.read(CHUNK):
                        if cancelled():
                            raise RuntimeError("Operación cancelada.")
                        stream.send(chunk)
                        sent += len(chunk)
                        if on_progress:
                            on_progress(min(100, sent * 100 // max(size, 1)))
                stream.finish()
            except BaseException as e:
                try:
                    stream.abort()
                except libvirt.libvirtError:
                    pass
                try:
                    vol.delete(0)
                except libvirt.libvirtError:
                    pass
                if isinstance(e, libvirt.libvirtError):
                    raise self._wrap(e) from e
                raise
            path = vol.path()
            if move:
                # Solo se borra si la ruta sigue siendo el mismo archivo que se copió
                try:
                    now = os.lstat(source)
                    if (now.st_dev, now.st_ino) == (info.st_dev, info.st_ino):
                        source.unlink()
                except FileNotFoundError:
                    pass
            return path
        finally:
            os.close(fd)

    def export_file(self, src: str, dest: str, on_progress: Optional[Callable[[int], None]] = None,
                    cancelled: Callable[[], bool] = lambda: False) -> str:
        """Copia un volumen del pool a `dest` (carpeta del usuario) descargándolo por la API de libvirt.

        Es el camino inverso de `import_file`: el pool es de root, así que se pasa por libvirt en vez de
        abrir el archivo o cambiar permisos. No borra el volumen original (usa `virsh vol-delete` si ya no hace falta)."""
        self._need_module()
        conn = self.write_conn()
        try:
            vol = conn.storageVolLookupByPath(src)
            size = vol.info()[1]
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e
        target = Path(dest)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
        stream = conn.newStream(0)
        done = False
        try:
            with os.fdopen(fd, "wb") as out:
                vol.download(stream, 0, 0, 0)
                got = 0
                while chunk := stream.recv(CHUNK):
                    if isinstance(chunk, int):  # -2: sin datos aún
                        continue
                    if cancelled():
                        raise RuntimeError("Operación cancelada.")
                    out.write(chunk)
                    got += len(chunk)
                    if on_progress:
                        on_progress(min(100, got * 100 // max(size, 1)))
                out.flush()
                os.fsync(out.fileno())
            stream.finish()
            done = True
        except libvirt.libvirtError as e:
            raise self._wrap(e) from e
        finally:
            if not done:
                try:
                    stream.abort()
                except Exception:
                    pass
                target.unlink(missing_ok=True)
        return str(target)

    def _referenced_files(self, path: str) -> list[str]:
        """Archivos a los que la propia imagen apunta: backing files, data-file de qcow2 y extents de vmdk.

        Falla cerrado: si qemu-img no puede inspeccionarla no se arranca (devolver [] dejaría pasar todo)."""
        try:
            chain = json.loads(disk_tools.run_img(self.settings.qemu_img,
                                                  ["info", "-U", "--backing-chain", "--output=json", path]))
        except (disk_tools.QemuImgError, ValueError, OSError) as error:
            if "ermission denied" in str(error) or "ermiso denegado" in str(error):
                # El pool es de root (0711/0600): el usuario no puede leer la imagen, pero libvirt sí.
                # Se le pregunta a libvirt en vez de abrir el archivo (sin chmod/ACL sobre el pool).
                return self._referenced_files_libvirt(path)
            raise ProtectedVMError(f"No se pudo inspeccionar la imagen {path}:\n{error}", "storage-path") from error
        if not isinstance(chain, list) or len(chain) > 32:
            raise ProtectedVMError(f"Cadena de imágenes no válida en {path}.", "storage-path")
        found: list[str] = []
        for number, node in enumerate(chain):
            if not isinstance(node, dict):
                continue
            if number:
                found.append(str(node.get("filename", "")))
            if node.get("full-backing-filename"):
                found.append(str(node["full-backing-filename"]))
            data = (node.get("format-specific") or {}).get("data") or {}
            if isinstance(data, dict):
                if data.get("data-file"):
                    found.append(str(data["data-file"]))
                found += [str(e["filename"]) for e in data.get("extents", []) if isinstance(e, dict) and e.get("filename")]
        own = {str(Path(path).resolve())}
        return [f for f in dict.fromkeys(found) if f and str(Path(f).resolve()) not in own]

    def _referenced_files_libvirt(self, path: str) -> list[str]:
        """Cadena de backing files de una imagen ilegible para el usuario, vista por libvirt (que sondea como root).

        Falla cerrado: si libvirt no conoce el volumen o la cadena es dudosa, no se arranca."""
        self._need_module()
        own = str(Path(path).resolve())
        found: list[str] = []
        seen = {own}
        current = path
        try:
            conn = self.write_conn()
            for _ in range(32):
                vol = conn.storageVolLookupByPath(current)
                root = ET.fromstring(vol.XMLDesc(0))
                backing = root.findtext("./backingStore/path")
                if not backing:
                    return found
                found.append(backing)
                real = str(Path(backing).resolve())
                if real in seen:
                    break
                seen.add(real)
                current = backing
        except (libvirt.libvirtError, ET.ParseError, OSError) as error:
            raise ProtectedVMError(f"No se pudo inspeccionar la imagen {path} a través de libvirt:\n{error}",
                                   "storage-path") from error
        raise ProtectedVMError(f"Cadena de imágenes no válida en {path}.", "storage-path")

    def check_storage(self, vm, paths: Optional[list[str]] = None, chain: bool = True) -> None:
        """Exige que cada disco/ISO sea un archivo regular dentro del pool de libvirt, sin salir de él por
        enlaces simbólicos ni por la cadena de backing files de un qcow2.

        Sin esto, una configuración manipulada (o una cabecera qcow2 con `backing file: /etc/shadow`) haría que
        libvirt, que actúa como root al reetiquetar, entregara al invitado ficheros ajenos al pool. El pool
        suele ser de root (0711), así que el usuario no puede cambiar lo comprobado antes de arrancar."""
        pool = Path(self.images_dir()).resolve()

        def inside(candidate: str) -> bool:
            try:
                real = Path(candidate).resolve(strict=True)
                return real != pool and real.is_relative_to(pool) and stat.S_ISREG(real.stat().st_mode)
            except (OSError, RuntimeError):
                return False

        targets = paths if paths is not None else [p for p in (*vm.disks, vm.iso) if p]
        bad = [p for p in dict.fromkeys(targets) if not inside(p)]
        if chain and not bad:
            for path in dict.fromkeys(vm.disks):
                bad += [ref for ref in self._referenced_files(path) if not inside(ref)]
        if bad:
            raise StorageNotAccessible(list(dict.fromkeys(bad)))

    def inaccessible(self, vm) -> list[str]:
        """Archivos de la máquina fuera del alcance del usuario de libvirt."""
        pool = Path(self.images_dir()).resolve()
        paths = [p for p in (*vm.disks, vm.iso) if p and Path(p).exists()]
        result = []
        for path in dict.fromkeys(paths):
            try:
                inside_pool = Path(path).resolve().is_relative_to(pool)
            except OSError:
                inside_pool = False
            if not inside_pool or not reachable(path):
                result.append(path)
        return result

    def close(self) -> None:
        for conn in (self._ro, self._rw):
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
        self._ro = self._rw = None
