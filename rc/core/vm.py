"""Definición de una máquina virtual y su línea de órdenes."""

import json
import hashlib
import os
import ipaddress
import re
import shlex
import subprocess
import uuid
import zlib
from dataclasses import dataclass, field, fields
from pathlib import Path

from rc.core.bootsplash import splash_path
from rc.core.disks import disk_format  # noqa: F401  (se reexporta: otros módulos lo importan de aquí)
from rc.core.uefilogo import patched_firmware
from rc.core.platform import in_vm, kvm_available
from rc.core.secure_storage import runtime_dir
from rc.core.settings import CONFIG_DIR, Settings

VIDEO_DEVICES = {"virtio-vga": "VirtIO", "VGA": "VGA estándar", "qxl-vga": "QXL"}
NETWORK_MODELS = {"virtio-net-pci": "VirtIO (paravirtualizado)", "e1000": "Intel PRO/1000 (e1000)",
                  "e1000e": "Intel 82574L (e1000e)", "rtl8139": "Realtek RTL8139"}
AUDIO_BACKENDS = {"auto": "Automático", "pa": "PulseAudio / PipeWire-Pulse",
                  "pipewire": "PipeWire", "alsa": "ALSA"}


def audio_backend(settings: Settings) -> str:
    """El elegido en Preferencias o el primero que ofrezca este QEMU."""
    if settings.audio_backend != "auto":
        return settings.audio_backend
    try:
        out = subprocess.run([settings.qemu_bin, "-audiodev", "help"],
                             capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        out = []
    for name in ("pa", "pipewire", "alsa", "sdl"):
        if name in out:
            return name
    raise ValueError("Tu QEMU no tiene salida de audio. Instala su módulo de audio "
                     "(p. ej. qemu-system-gui o qemu-audio-pa) o desactiva el sonido.")


def check_3d(settings: Settings) -> None:
    if in_vm() and not kvm_available():
        raise ValueError("La aceleración 3D no funciona sin KVM dentro de una máquina virtual. Desactívala.")
    if not list(Path("/dev/dri").glob("renderD*")):
        raise ValueError("No hay GPU disponible (/dev/dri/renderD*). Desactiva la aceleración 3D.")
    out = subprocess.run([settings.qemu_bin, "-device", "help"], capture_output=True, text=True).stdout
    if "virtio-vga-gl" not in out:
        raise ValueError("Tu QEMU no incluye virtio-vga-gl. Instala sus módulos OpenGL "
                         "o desactiva la aceleración 3D.")


OS_TYPES = {"vmtipica": "VM-Tipica", "linux": "Linux", "windows": "Windows", "macos": "macOS", "freebsd": "FreeBSD",
            "openbsd": "OpenBSD", "netbsd": "NetBSD", "haiku": "Haiku",
            "openindiana": "OpenIndiana", "other": "Otro"}
_OS_HINTS = {"windows": ("win",), "macos": ("macos", "mac-os", "osx"), "freebsd": ("freebsd", "ghostbsd"),
             "openbsd": ("openbsd",), "netbsd": ("netbsd",), "haiku": ("haiku",),
             "openindiana": ("openindiana", "oi-hipster"),
             "linux": ("linux", "debian", "ubuntu", "fedora", "arch", "mint", "trisquel", "cuerdos",
                       "manjaro", "opensuse", "alpine", "gentoo", "void", "kali")}


def guess_os(*texts: str) -> str:
    joined = " ".join(Path(t).name for t in texts).lower()
    # "linux" al final: nombres como "openbsd" o "darwin" no deben confundirse
    for key, hints in _OS_HINTS.items():
        if key == "windows" and "darwin" in joined:
            continue
        if any(h in joined for h in hints):
            return key
    return "other"


DISK_BUSES = {"virtio": "VirtIO (paravirtualizado)", "sata": "SATA (AHCI)", "ide": "IDE (antiguo)",
              "scsi": "SCSI (virtio-scsi)", "nvme": "NVMe", "usb": "USB (almacenamiento)"}
LEGACY_BUSES = ("virtio", "ide")  # se pasan con -drive if=...; el resto con -device
ENGINES = {"classic": "Máquina clásica (QEMU)", "protected": "Máquina protegida (libvirt)"}
FIRMWARES = {"bios": "BIOS", "uefi": "UEFI"}
NET_ADAPTERS = 4
NET_MODES = {"nat": "NAT", "bridge": "Adaptador puente", "internal": "Red interna",
             "isolated": "Sin conexión"}
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def default_adapter(enabled: bool = False) -> dict:
    return {"enabled": enabled, "model": "virtio-net-pci", "mode": "nat", "bridge": "br0",
            "internal": "intnet", "mac": "", "forwards": []}


def internal_port(name: str) -> int:
    return 20000 + zlib.crc32(name.encode()) % 20000


def check_bridge(name: str) -> None:
    if not Path(f"/sys/class/net/{name}/bridge").is_dir():
        raise ValueError(f"No existe el puente «{name}» en este equipo.")
    conf = next((Path(c) for c in ("/etc/qemu/bridge.conf", "/usr/local/etc/qemu/bridge.conf")
                 if Path(c).is_file()), None)
    allowed: set[str] = set()
    if conf:
        for line in conf.read_text(errors="replace").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "allow":
                allowed.add(parts[1])
    if name not in allowed and "all" not in allowed:
        raise ValueError(f"QEMU no tiene permiso para usar el puente «{name}».\n"
                         f"Añade «allow {name}» a /etc/qemu/bridge.conf.")

SHARE_MODES = {"9p": "9p (invitados Linux)", "smb": "SMB (invitados Windows, solo NAT)"}

FIRMWARE_DESCRIPTORS = ("/etc/qemu/firmware", "/usr/share/qemu/firmware")
FIRMWARE_DIRS = ("/usr/share/OVMF", "/usr/share/ovmf", "/usr/share/edk2", "/usr/share/edk2-ovmf",
                 "/usr/share/qemu", "/usr/local/share/qemu", "/usr/local/share/edk2-qemu")


def _from_descriptors(folders) -> tuple[str, str] | None:
    """Los JSON que las distribuciones instalan para describir su firmware."""
    files = {}
    for folder in folders:
        for path in Path(folder).glob("*.json"):
            files.setdefault(path.name, path)  # /etc tiene prioridad
    for name in sorted(files):
        try:
            data = json.loads(files[name].read_text())
            mapping = data["mapping"]
            code = mapping["executable"]["filename"]
            variables = mapping["nvram-template"]["filename"]
            archs = [t["architecture"] for t in data["targets"]]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        secure = "secure-boot" in data.get("features", [])
        if "x86_64" in archs and not secure and Path(code).is_file() and Path(variables).is_file():
            return code, variables
    return None


def _from_search(folders) -> tuple[str, str] | None:
    """Empareja cada *CODE* con su *VARS* (OVMF_CODE_4M.fd, edk2-x86_64-code.fd…)."""
    for folder in folders:
        for code in sorted(Path(folder).rglob("*")):
            name = code.name
            low = name.lower()
            if "code" not in low or code.suffix not in (".fd", ".qcow2", ".bin"):
                continue
            if any(x in low for x in ("secboot", ".ms.", "snakeoil", "aarch64", "arm", "ia32", "riscv", "secure")):
                continue
            vars_name = name.replace("CODE", "VARS").replace("code", "vars")
            candidates = [vars_name, vars_name.replace("x86_64", "i386")]
            for candidate in candidates:
                variables = code.with_name(candidate)
                if variables.is_file() and code.is_file():
                    return str(code), str(variables)
    return None


def find_ovmf(descriptors=FIRMWARE_DESCRIPTORS, folders=FIRMWARE_DIRS) -> tuple[str, str]:
    code, variables = os.environ.get("OVMF_CODE"), os.environ.get("OVMF_VARS")
    if code and variables:
        return code, variables
    found = _from_descriptors(descriptors) or _from_search(folders)
    if found:
        return found
    raise FileNotFoundError(
        "No se encontró un par de archivos UEFI (OVMF_CODE y OVMF_VARS).\n"
        "Comprueba dónde están con:  dpkg -L ovmf\n"
        "o cambia la máquina a BIOS en Propiedades → Recursos.")


def has_uefi() -> bool:
    try:
        find_ovmf()
        return True
    except FileNotFoundError:
        return False


def normalize_disk(entry, bus: str = "virtio") -> dict:
    """Un disco adicional: antes era solo la ruta; ahora lleva su bus y si es de solo lectura."""
    if isinstance(entry, str):
        entry = {"path": entry}
    result = {"path": str(entry.get("path", "")), "bus": entry.get("bus", bus),
              "readonly": bool(entry.get("readonly", False))}
    if result["bus"] not in DISK_BUSES:
        result["bus"] = bus
    return result


def safe_name(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name).strip("._")[:60] or "vm"


def escape(value: str) -> str:
    """En las opciones de QEMU las comas se duplican."""
    return value.replace(",", ",,")


UID_RE = re.compile(r"^[0-9a-f]{32}$")
BRIDGE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,15}$")  # IFNAMSIZ - 1
INTERNAL_RE = re.compile(r"^[\w.-]{1,32}$")
FOLDER_RE = re.compile(r"^[\w.-]{1,120}$")


def _printable(value, limit: int = 4096) -> str:
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("valor de texto no válido")
    return value


def _address(value) -> str:
    if value in ("", None):
        return ""
    ipaddress.ip_address(_printable(value, 64))  # ValueError si no es una IP
    return value


def _port(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError("puerto fuera de rango")
    return value


def sanitize_adapter(raw) -> dict:
    """Solo las claves conocidas y con valores válidos: nada de lo que viene de un JSON llega tal cual a QEMU."""
    adapter = default_adapter()
    if not isinstance(raw, dict):
        return adapter
    if isinstance(raw.get("enabled"), bool):
        adapter["enabled"] = raw["enabled"]
    for key, allowed in (("model", NETWORK_MODELS), ("mode", NET_MODES)):
        if isinstance(raw.get(key), str) and raw[key] in allowed:
            adapter[key] = raw[key]
    for key, pattern in (("bridge", BRIDGE_RE), ("internal", INTERNAL_RE)):
        if isinstance(raw.get(key), str) and pattern.fullmatch(raw[key]):
            adapter[key] = raw[key]
    if isinstance(raw.get("mac"), str) and (raw["mac"] == "" or MAC_RE.match(raw["mac"].lower())):
        adapter["mac"] = raw["mac"].lower()
    forwards = raw.get("forwards")
    for rule in forwards[:64] if isinstance(forwards, list) else []:
        try:
            if not isinstance(rule, dict) or rule.get("proto") not in ("tcp", "udp"):
                raise ValueError("regla no válida")
            adapter["forwards"].append({"proto": rule["proto"], "host_ip": _address(rule.get("host_ip", "")),
                                        "host_port": _port(rule.get("host_port")),
                                        "guest_ip": _address(rule.get("guest_ip", "")),
                                        "guest_port": _port(rule.get("guest_port"))})
        except (ValueError, TypeError):
            continue
    return adapter


def sanitize_config(data: dict) -> dict:
    """Valida tipos, rangos y formatos de un diccionario leído de disco. ValueError si no hay arreglo posible."""
    out: dict = {}
    for key in ("name", "disk"):
        out[key] = _printable(data.get(key))
    if not out["name"].strip():
        raise ValueError("la máquina no tiene nombre")
    for key in ("iso", "share_dir"):
        if key in data:
            out[key] = _printable(data[key])
    if "extra_args" in data:
        if not isinstance(data["extra_args"], str) or len(data["extra_args"]) > 4096 or "\0" in data["extra_args"]:
            raise ValueError("argumentos extra no válidos")
        out["extra_args"] = data["extra_args"]
    for key, low, high in (("memory", 64, 4 * 1024 * 1024), ("cpus", 1, 512)):
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
            out[key] = value
    for key in ("sound", "microphone", "clipboard", "accel3d", "share_enabled"):
        if isinstance(data.get(key), bool):
            out[key] = data[key]
    for key, allowed in (("video", VIDEO_DEVICES), ("disk_bus", DISK_BUSES), ("engine", ENGINES),
                         ("firmware", FIRMWARES), ("share_mode", SHARE_MODES), ("guest_os", OS_TYPES)):
        if isinstance(data.get(key), str) and data[key] in allowed:
            out[key] = data[key]
    if isinstance(data.get("uid"), str) and UID_RE.fullmatch(data["uid"]):
        out["uid"] = data["uid"]
    if isinstance(data.get("folder"), str) and (data["folder"] == "" or (
            FOLDER_RE.fullmatch(data["folder"]) and data["folder"] not in (".", ".."))):
        out["folder"] = data["folder"]
    extra = data.get("extra_disks")
    disks = []
    for entry in extra[:32] if isinstance(extra, list) else []:
        try:
            item = normalize_disk(entry if isinstance(entry, (str, dict)) else {})
            item["path"] = _printable(item["path"])
            if item["path"]:
                disks.append(item)
        except (ValueError, AttributeError, TypeError):
            continue
    out["extra_disks"] = disks
    adapters = data.get("adapters")
    out["adapters"] = [sanitize_adapter(a) for a in adapters[:NET_ADAPTERS]] if isinstance(adapters, list) else []
    return out


@dataclass
class VM:
    name: str
    disk: str
    memory: int = 2048
    cpus: int = 2
    iso: str = ""
    extra_args: str = ""
    video: str = "virtio-vga"
    disk_bus: str = "virtio"
    sound: bool = True
    microphone: bool = False  # abrir la entrada fuerza a los auriculares Bluetooth al perfil HFP
    extra_disks: list = field(default_factory=list)  # [{"path", "bus", "readonly"}]
    engine: str = "classic"  # classic: QEMU directo · protected: libvirt autorizado por polkit
    firmware: str = "bios"
    adapters: list[dict] = field(default_factory=list)
    share_dir: str = ""
    share_mode: str = "9p"
    share_enabled: bool = True  # permite apagar la carpeta compartida sin perder su ruta
    clipboard: bool = False  # activado impide las instantáneas en caliente
    accel3d: bool = False
    uid: str = field(default_factory=lambda: uuid.uuid4().hex)
    folder: str = ""  # nombre de su carpeta dentro de ~/.kemu
    guest_os: str = ""  # clave de OS_TYPES
    root: Path = field(default=CONFIG_DIR, init=False, repr=False)  # biblioteca que la contiene
    qmp_socket: str = field(init=False)

    def __post_init__(self) -> None:
        if self.guest_os not in OS_TYPES:
            self.guest_os = guess_os(self.name, self.iso, self.disk)
        # QMP is an unauthenticated control interface. Keep it under a 0700 directory,
        # and do not expose a predictable socket name based on the VM's display name.
        socket_id = hashlib.sha256(str(self.uid).encode("utf-8")).hexdigest()[:32]
        self.qmp_socket = str(runtime_dir() / f"{socket_id}.qmp.sock")
        if self.engine not in ENGINES:
            self.engine = "classic"
        if self.disk_bus not in DISK_BUSES:
            self.disk_bus = "virtio"
        self.extra_disks = [normalize_disk(d) for d in self.extra_disks if d]
        adapters = []
        for i in range(NET_ADAPTERS):
            adapter = default_adapter(i == 0)
            adapter.update(self.adapters[i] if i < len(self.adapters) else {})
            adapter["forwards"] = [dict(f) for f in adapter["forwards"]]
            adapters.append(adapter)
        self.adapters = adapters

    @property
    def vnc_socket(self) -> str:
        """Socket Unix de la pantalla VNC (máquinas clásicas): en el directorio privado, sin puerto TCP."""
        return str(Path(self.qmp_socket).with_suffix(".vnc.sock"))

    @property
    def pid_file(self) -> str:
        return str(Path(self.qmp_socket).with_suffix(".pid"))

    @property
    def nvram(self) -> Path:
        return self.path / "nvram.qcow2"

    @property
    def path(self) -> Path:
        return self.root / self.folder
    def mac_of(self, index: int) -> str:
        last = f"{(int(self.uid[4:6], 16) + index) % 256:02x}"
        return f"52:54:00:{self.uid[0:2]}:{self.uid[2:4]}:{last}"

    @property
    def mac(self) -> str:
        return self.mac_of(0)

    @property
    def disks(self) -> list[str]:
        """Rutas de todos los discos (el principal primero)."""
        return [self.disk, *self.extra_paths]

    @property
    def extra_paths(self) -> list[str]:
        return [d["path"] for d in self.extra_disks]

    def disk_args(self, path: str, index: int, bus: str, readonly: bool = False, bootindex: int | None = None) -> list[str]:
        """Argumentos de QEMU para un disco según su bus."""
        base = f"file={escape(path)},format={disk_format(path, strict=True)}" + (",readonly=on" if readonly else "")
        if bus in LEGACY_BUSES:
            return ["-drive", f"{base},if={bus}"]
        ident = f"disk{index}"
        boot = f",bootindex={bootindex}" if bootindex is not None else ""
        args = ["-drive", f"{base},if=none,id={ident}"]
        if bus == "sata":
            args += ["-device", f"ahci,id=ahci{index}", "-device", f"ide-hd,drive={ident},bus=ahci{index}.0{boot}"]
        elif bus == "scsi":
            args += ["-device", f"virtio-scsi-pci,id=scsi{index}",
                     "-device", f"scsi-hd,drive={ident},bus=scsi{index}.0{boot}"]
        elif bus == "nvme":
            args += ["-device", f"nvme,drive={ident},serial=kemu{index:04d}{boot}"]
        elif bus == "usb":
            args += ["-device", f"usb-storage,drive={ident}{boot}"]
        else:
            raise ValueError(f"Bus de disco desconocido: {bus}")
        return args

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self) if f.init}

    @classmethod
    def from_dict(cls, data: dict) -> "VM":
        """Construye la máquina desde un diccionario leído de disco; ValueError si está dañado."""
        if not isinstance(data, dict):
            raise ValueError("La configuración de la máquina no es un objeto JSON.")
        data = dict(data)
        if "adapters" not in data and ("network" in data or "net_mode" in data):
            model = data.get("network", "virtio-net-pci")
            data["adapters"] = [{"enabled": model != "none",
                                 "model": model if model != "none" else "virtio-net-pci",
                                 "mode": data.get("net_mode", "nat"), "bridge": data.get("bridge", "br0")}]
        try:
            clean = sanitize_config(data)
            return cls(**{f.name: clean[f.name] for f in fields(cls) if f.init and f.name in clean})
        except (KeyError, AttributeError, TypeError) as error:
            raise ValueError(f"Configuración de máquina no válida: {error}") from error

    @property
    def share_path(self) -> str:
        return self.share_dir if self.share_enabled else ""

    def network_args(self) -> list[str]:
        smb = bool(self.share_path and self.share_mode == "smb")
        enabled = [(i, a) for i, a in enumerate(self.adapters) if a["enabled"]]
        if smb and not any(a["mode"] == "nat" for _i, a in enabled):
            raise ValueError("La carpeta compartida por SMB necesita un adaptador en modo NAT.")
        if not enabled:
            return ["-nic", "none"]
        args: list[str] = []
        smb_pending = smb
        for i, adapter in enabled:
            ident, mode = f"net{i}", adapter["mode"]
            mac = (adapter["mac"] or self.mac_of(i)).lower()
            if not MAC_RE.match(mac):
                raise ValueError(f"Dirección MAC no válida en el adaptador {i + 1}: {mac}")
            if mode == "bridge":
                check_bridge(adapter["bridge"])
                netdev = f"bridge,id={ident},br={escape(adapter['bridge'])}"
            elif mode == "internal":
                netdev = f"socket,id={ident},mcast=230.0.0.1:{internal_port(adapter['internal'])}"
            elif mode == "isolated":
                netdev = f"user,id={ident},restrict=on"
            else:
                netdev = f"user,id={ident}"
                for rule in adapter["forwards"]:
                    host_ip, guest_ip = rule.get("host_ip", ""), rule.get("guest_ip", "")
                    netdev += (f",hostfwd={rule['proto']}:{host_ip}:{rule['host_port']}"
                               f"-{guest_ip}:{rule['guest_port']}")
                if smb_pending:
                    netdev += f",smb={escape(self.share_path)}"
                    smb_pending = False
            args += ["-netdev", netdev, "-device", f"{adapter['model']},netdev={ident},mac={mac}"]
        return args

    def build_args(self, settings: Settings, vnc_port: int | None = None) -> list[str]:  # vnc_port: obsoleto, se ignora
        video, display = self.video, "none"
        if self.accel3d:
            check_3d(settings)
            video, display = "virtio-vga-gl", "egl-headless"
        if video.startswith("virtio-vga"):
            video += ",edid=on,xres=1024,yres=768"
        modern = self.disk_bus not in LEGACY_BUSES
        # Con bootindex el firmware va directo al CD o al disco, sin probar antes la red (PXE/HTTP en UEFI).
        # IDE con «-drive if=ide» no lo admite y sigue con «-boot order».
        indexed = self.disk_bus != "ide"
        main_disk = self.disk_args(self.disk, 0, self.disk_bus, False, 1 if modern else None)
        boot_device: list[str] = []
        if self.disk_bus == "virtio":
            main_disk = ["-drive", main_disk[1].replace(",if=virtio", ",if=none,id=disk0")]
            # Va al final de la orden: así el disco conserva la ranura PCI que tenía con «if=virtio»
            boot_device = ["-device", "virtio-blk-pci,drive=disk0,bootindex=1"]
        args = [
            settings.qemu_bin,
            "-name", escape(self.name),
            "-m", str(self.memory),
            "-smp", str(self.cpus),
            *main_disk,
            # La unidad de CD existe siempre para poder cambiar el disco en caliente
            "-drive", "if=none,id=cd0,media=cdrom",
            "-device", "ide-cd,drive=cd0,id=cdrom0" + (",bootindex=0" if indexed else ""),
            "-device", video,
            "-device", "qemu-xhci",
            "-device", "usb-tablet",
            "-display", display,
            "-pidfile", self.pid_file,
            # Socket Unix 0700 en lugar de 127.0.0.1:59xx: un puerto TCP local lo puede abrir cualquier usuario
            # del equipo (ver la pantalla y teclear en la máquina) y VNC aquí no lleva contraseña.
            "-vnc", f"unix:{escape(self.vnc_socket)},share=force-shared",
            "-qmp", f"unix:{escape(self.qmp_socket)},server=on,wait=off",
        ]
        for number, extra in enumerate(self.extra_disks, start=1):
            extra_args = self.disk_args(extra["path"], number, extra["bus"], extra["readonly"])
            if boot_device and extra["bus"] == "virtio":  # detrás del principal: sigue siendo vda en el invitado
                extra_args = ["-drive", extra_args[1].replace(",if=virtio", f",if=none,id=disk{number}")]
                boot_device += ["-device", f"virtio-blk-pci,drive=disk{number}"]
            args += extra_args
        # pantalla de arranque de KEMU y menú de arranque (Esc) durante 5 segundos.
        # SeaBIOS (BIOS) admite una imagen propia; en UEFI el logo va dentro de una copia parcheada de OVMF.
        delay = min(max(int(settings.boot_wait_ms), 500), 10000)
        boot = f"menu=on,splash-time={delay}"
        splash = splash_path()
        if splash and self.firmware != "uefi":
            boot = f"menu=on,splash={escape(splash)},splash-time={delay}"
        # Sin unidad de disquete: si no, el invitado enseña un disco fantasma de "--KB"
        args += ["-global", "isa-fdc.fdtypeA=none", "-global", "isa-fdc.fdtypeB=none"]
        args += ["-boot", boot + (",order=d" if self.iso and not indexed else "")]
        if self.sound:
            # hda-output solo reproduce. hda-duplex abre además una captura de micrófono y eso hace que
            # PipeWire/PulseAudio cambien los dispositivos Bluetooth de A2DP a HFP/HSP (peor códec).
            codec = "hda-duplex" if self.microphone else "hda-output"
            args += ["-audiodev", f"{audio_backend(settings)},id=snd0", "-device", "ich9-intel-hda",
                     "-device", f"{codec},audiodev=snd0"]
        if self.iso:
            i = args.index("if=none,id=cd0,media=cdrom")
            args[i] += ",file=" + self.iso.replace(",", ",,")
        if self.firmware == "uefi":
            code = find_ovmf()[0]
            code = patched_firmware(code) or code  # copia de OVMF con el logo de KEMU en lugar del de TianoCore
            args += ["-drive", f"if=pflash,unit=0,format={disk_format(code)},readonly=on,file={escape(code)}",
                     "-drive", f"if=pflash,unit=1,format=qcow2,file={escape(str(self.nvram))}"]
        args += self.network_args()
        if self.share_path and not Path(self.share_dir).is_dir():
            raise ValueError(f"La carpeta compartida no existe:\n{self.share_dir}")
        if self.share_path and self.share_mode == "9p":
            args += ["-virtfs", f"local,path={escape(self.share_dir)},mount_tag=kemu,"
                                "security_model=mapped-xattr"]
        if self.clipboard:
            args += ["-chardev", "qemu-vdagent,id=vdagent,name=vdagent,clipboard=on,mouse=off",
                     "-device", "virtio-serial-pci",
                     "-device", "virtserialport,chardev=vdagent,name=com.redhat.spice.0"]
        if settings.use_kvm and kvm_available():
            args += ["-enable-kvm", "-cpu", "host"]
        elif settings.use_kvm or in_vm():
            # Sin KVM (dentro de una VM sin KVM anidado, o /dev/kvm sin permisos): emulación pura,
            # al menos repartida en hilos. Sin esto QEMU usa un solo hilo y arranca mucho más lento.
            args += ["-accel", "tcg,thread=multi", "-cpu", "max"]
        if self.extra_args:
            args += shlex.split(self.extra_args)
        if self.firmware == "bios" and indexed:
            # En BIOS el cargador lee el CD mucho más rápido por SATA que por IDE (en UEFI es al revés).
            # La controladora va al final para no mover la ranura PCI de los demás dispositivos.
            i = next(n for n, a in enumerate(args) if a.startswith("ide-cd,drive=cd0"))
            args[i] += ",bus=cdsata.0"
            args[i - 1:i + 1], cd_device = [], args[i - 1:i + 1]
            boot_device += ["-device", "ich9-ahci,id=cdsata", *cd_device]
        return args + boot_device
