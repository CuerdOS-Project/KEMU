"""Arranque, parada y estado de las máquinas virtuales."""

import json
import os
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path
from typing import Optional

from rc.core import disks as disk_tools
from rc.core import integrity
from rc.core.libvirt_backend import LibvirtBackend, ProtectedVMError, StorageNotAccessible
from rc.core.library import ImageLibrary
from rc.core.platform import in_vm, kvm_available, kvm_problem
from rc.core.qmp import qmp_command
from rc.core.procenv import clean_environment
from rc.core.secure_storage import (ensure_private_dir, make_private_file, open_private_log, read_private_text,
                                     write_private_text)
from rc.core.settings import CONFIG_DIR, LEGACY_VM_DIR, OLD_CONFIG_DIR, Settings
from rc.core.usb import USBDevice
from rc.core.vm import VM, disk_format, find_ovmf, safe_name


def rebase(vm: VM, before: Path, after: Path) -> None:
    """Corrige las rutas de la máquina que apuntaban dentro de `before`."""
    def moved(value: str) -> str:
        path = Path(value)
        return str(after / path.relative_to(before)) if value and path.is_relative_to(before) else value

    vm.disk, vm.iso, vm.share_dir = moved(vm.disk), moved(vm.iso), moved(vm.share_dir)
    vm.extra_disks = [{**d, "path": moved(d["path"])} for d in vm.extra_disks]


class VMManager:
    def __init__(self, settings: Settings, root: Path | None = None) -> None:
        self.settings = settings
        self.warning = ""  # aviso pendiente de enseñar al usuario (p. ej. arranque sin KVM)
        self.root = root or Path(settings.vm_dir).expanduser()
        self._default_root = root is None
        self.vms: dict[str, VM] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        self._cpu: dict[str, tuple[float, float]] = {}
        self.integrity: dict[str, str] = {}
        self.libvirt = LibvirtBackend(settings)  # rama «protegida»
        self.libvirt.sound_wanted = lambda: any(v.sound and v.engine == "protected" for v in self.vms.values())
        self.library = ImageLibrary(settings)  # biblioteca de imágenes de disco
        self.load()

    def load(self) -> None:
        ensure_private_dir(self.root)
        remaps = self._take_from(CONFIG_DIR)
        if self._default_root:
            remaps += self._take_from(LEGACY_VM_DIR)
        configs = sorted(self.root.glob("*/*.kmu"))
        configs += [c for c in sorted(self.root.glob("*/vm.json")) if not list(c.parent.glob("*.kmu"))]
        migrate = False
        for config in configs:
            try:
                ensure_private_dir(config.parent)
                data = json.loads(read_private_text(config))
                vm = VM.from_dict({**data, "folder": config.parent.name})
            except (OSError, ValueError, TypeError, RecursionError):
                continue  # una carpeta dañada no impide ver las demás
            for before, after in remaps:
                rebase(vm, before, after)
            vm.root = self.root
            self.vms.setdefault(vm.name, vm)
            self.integrity[vm.name] = integrity.validate(vm.uid, vm.to_dict())
            migrate = migrate or config.suffix != ".kmu" or bool(remaps)
        if migrate:
            self.save()
        self._import_old()

    def _take_from(self, source: Path) -> list[tuple[Path, Path]]:
        """Las máquinas guardadas en una carpeta anterior (~/.kemu, ~/Kemu VMs) pasan a la carpeta de máquinas."""
        if self.root == source or not source.is_dir():
            return []
        remaps = []
        found = [*source.glob("*/*.kmu"), *source.glob("*/vm.json")]
        for old in dict.fromkeys(c.parent for c in sorted(found)):
            if old.name == "iso" or not old.exists():
                continue
            target, number = self.root / old.name, 2
            while target.exists():
                target, number = self.root / f"{old.name}-{number}", number + 1
            try:
                shutil.move(str(old), str(target))
            except OSError:
                continue
            remaps.append((old, target))
        if source == LEGACY_VM_DIR:
            try:
                source.rmdir()  # solo si quedó vacía
            except OSError:
                pass
        return remaps

    def move_library(self, dest: Path) -> None:
        """Mueve todas las máquinas (carpeta, config y discos propios) a otra carpeta."""
        if any(self.status(n) != "detenida" for n in self.vms):
            raise RuntimeError("Apaga todas las máquinas antes de mover la biblioteca.")
        ensure_private_dir(dest)
        clash = [vm.folder for vm in self.vms.values() if (dest / vm.folder).exists()]
        if clash:
            raise FileExistsError("Ya existen estas carpetas en el destino:\n" + "\n".join(clash))
        done: list[tuple[Path, Path]] = []
        try:
            for vm in self.vms.values():
                before, after = self.root / vm.folder, dest / vm.folder
                if before.exists():
                    shutil.move(str(before), str(after))
                    done.append((before, after))
        except OSError:
            for before, after in reversed(done):
                shutil.move(str(after), str(before))
            raise
        for before, after in done:
            for vm in self.vms.values():
                rebase(vm, before, after)
        self.root = dest
        self.save()

    def _import_old(self) -> None:
        """Pasa las máquinas de ~/.config/kemu a ~/.kemu. Los discos no se mueven."""
        old = OLD_CONFIG_DIR / "vms.json"
        if not old.exists():
            return
        try:
            data = json.loads(read_private_text(old))
        except (OSError, ValueError, RecursionError):
            return
        for item in data.get("vms", []) if isinstance(data, dict) and isinstance(data.get("vms"), list) else []:
            if not isinstance(item, dict) or item.get("name") in self.vms:
                continue
            if isinstance(data.get("version"), int) and data["version"] < 2:
                item = {**item, "sound": True}
            try:
                vm = VM.from_dict(item)
            except ValueError:
                continue
            vm.folder = self.new_folder(vm.name)
            self.vms[vm.name] = vm
            self.save()
            nvram = OLD_CONFIG_DIR / "nvram" / f"{vm.uid}.qcow2"
            if nvram.exists():
                shutil.copyfile(nvram, vm.nvram)
                make_private_file(vm.nvram)
        old.rename(old.with_suffix(".json.importado"))

    def _config(self, vm: VM) -> Path:
        return self.root / vm.folder / f"{safe_name(vm.name)}.kmu"

    def new_folder(self, name: str) -> str:
        """Crea una carpeta libre para una máquina y devuelve su nombre."""
        ensure_private_dir(self.root)
        base = safe_name(name)
        folder, number = base, 2
        while (self.root / folder).exists() or folder == "iso":
            folder, number = f"{base}-{number}", number + 1
        ensure_private_dir(self.root / folder)
        return folder

    def save(self) -> None:
        ensure_private_dir(self.root)
        for vm in self.vms.values():
            vm.root = self.root
            if not vm.folder:
                vm.folder = self.new_folder(vm.name)
            folder = ensure_private_dir(self.root / vm.folder)
            write_private_text(self._config(vm), json.dumps(vm.to_dict(), indent=2, ensure_ascii=False))
            (folder / "vm.json").unlink(missing_ok=True)  # formato anterior

    def adopt(self, name: str) -> None:
        """Adopta/re-firma conscientemente el manifiesto actual, fuera de la VM."""
        vm = self.vms[name]
        integrity.adopt(vm.uid, vm.to_dict())
        self.integrity[name] = integrity.ADOPTED
        integrity.record_event(vm.uid, "adopt", vm.engine)

    def update(self, old_name: str, vm: VM) -> None:
        """Guarda cambios; al renombrar (máquina apagada) renombra también la carpeta."""
        old = self.vms[old_name]
        if old.engine != vm.engine and self.status(old_name) != "detenida":
            raise RuntimeError("Apaga la máquina antes de cambiar su tipo.")
        if old.engine == "protected" and vm.engine != "protected":
            self._export_from_pool(vm)  # la rama clásica corre como tu usuario: no puede leer el pool de root
            self.libvirt.forget(old)  # no dejar un dominio protegido huérfano sin autorización
        elif vm.engine == "protected":
            self.libvirt.define(vm, bool(self.settings.use_kvm and kvm_available()))
        if vm.name != old_name:
            self._config(old).unlink(missing_ok=True)
        if vm.name != old_name and safe_name(vm.name) != vm.folder:
            before = self.root / vm.folder
            target = safe_name(vm.name)
            number = 2
            while (self.root / target).exists() or target == "iso":
                target, number = f"{safe_name(vm.name)}-{number}", number + 1
            after = self.root / target
            if before.exists():
                before.rename(after)

            vm.folder = target
            rebase(vm, before, after)
        del self.vms[old_name]
        self.vms[vm.name] = vm
        self.save()
        self.adopt(vm.name)

    def _export_from_pool(self, vm: VM) -> None:
        """Al pasar a clásica, saca de /var/lib/libvirt/images los archivos que el usuario no puede abrir.

        Se descargan por la API de libvirt a la carpeta de la máquina; el volumen original se conserva."""
        pool = Path(self.libvirt.images_dir()).resolve()
        folder = ensure_private_dir(self.root / vm.folder)

        def blocked(value: str, write: bool) -> bool:
            if not value or not Path(value).exists():
                return False
            try:
                inside = Path(value).resolve().is_relative_to(pool)
            except OSError:
                return False
            return inside and not os.access(value, os.R_OK | (os.W_OK if write else 0))

        def export(value: str) -> str:
            name, number = Path(value).name, 1
            while (folder / name).exists():
                name, number = f"{Path(value).stem}-{number}{Path(value).suffix}", number + 1
            return self.libvirt.export_file(value, str(folder / name))

        vm.disk = export(vm.disk) if blocked(vm.disk, True) else vm.disk
        for extra in vm.extra_disks:
            if blocked(extra["path"], not extra.get("readonly")):
                extra["path"] = export(extra["path"])
        if blocked(vm.iso, False):
            vm.iso = export(vm.iso)

    def delete(self, name: str) -> None:
        """Quita la máquina. Los discos se conservan."""
        vm = self.vms[name]
        if vm.engine == "protected":
            self.libvirt.forget(vm)  # fallo cerrado: no borrar la referencia local si falta autorización
        self.vms.pop(name)
        folder = self.root / vm.folder
        self._config(vm).unlink(missing_ok=True)
        for file in ("vm.json", "nvram.qcow2", "thumbnail.ppm"):
            (folder / file).unlink(missing_ok=True)
        try:
            folder.rmdir()  # solo si quedó vacía
        except OSError:
            pass

    def start(self, name: str) -> None:
        if self.status(name) != "detenida":
            raise RuntimeError("La máquina virtual ya está en ejecución")
        vm = self.vms[name]
        for path in vm.disks:
            if not Path(path).exists():
                raise FileNotFoundError(f"El disco no existe:\n{path}")
        if vm.engine == "protected":
            status = self.integrity.get(name, integrity.UNADOPTED)
            if status != integrity.ADOPTED:
                raise RuntimeError(f"[{status}] La VM protegida no está adoptada de forma válida. "
                                   "Revisa el manifiesto externo y ejecuta una adopción/re-firma consciente.")
            blocked = self.libvirt.inaccessible(vm)
            if blocked:
                raise StorageNotAccessible(blocked)  # la interfaz ofrece moverlos a la carpeta de libvirt
            self.libvirt.start(vm, bool(self.settings.use_kvm and kvm_available()))
            integrity.record_event(vm.uid, "start", "qemu:///system")
            return
        Path(vm.qmp_socket).unlink(missing_ok=True)
        Path(vm.vnc_socket).unlink(missing_ok=True)

        if vm.firmware == "uefi" and not vm.nvram.exists():
            vm.nvram.parent.mkdir(parents=True, exist_ok=True)
            # qcow2 para que las instantáneas también funcionen con UEFI
            template = find_ovmf()[1]
            self._qemu_img("convert", "-f", disk_format(template), "-O", "qcow2", template, str(vm.nvram))
            make_private_file(vm.nvram)
        args = vm.build_args(self.settings)
        args.append("-S")  # espera a que la pantalla esté conectada (ver resume_boot)
        log_path = Path(vm.qmp_socket).with_suffix(".log")
        log_fd = open_private_log(log_path)  # 0600 y sin seguir enlaces simbólicos
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=subprocess.STDOUT,
                env=clean_environment(),  # sin tokens, agentes de claves ni LD_PRELOAD de la sesión
                close_fds=True,
                start_new_session=os.name == "posix",
            )
        finally:
            os.close(log_fd)
        if self._wait_ready(proc, vm.qmp_socket):
            self.processes[name] = proc
        else:
            detail = log_path.read_text(errors="replace").strip()[-2000:]
            raise RuntimeError(f"QEMU terminó al arrancar (código {proc.returncode}):\n\n{detail}")
        integrity.record_event(vm.uid, "start", "qemu:///session")
        if self.settings.use_kvm and not kvm_available() and not in_vm():
            self.warning = ("La máquina arrancó SIN aceleración KVM y irá muy lenta.\n\n" + kvm_problem())

    @staticmethod
    def _wait_ready(proc: subprocess.Popen, qmp_socket: str, seconds: float = 3.0) -> bool:
        """Espera solo hasta que QEMU responda por QMP (antes: 1 s fijo). False si el proceso terminó."""
        deadline = time.monotonic() + seconds
        while proc.poll() is None:
            try:
                qmp_command(qmp_socket, "query-status", timeout=0.2)
                return True
            except (OSError, ValueError):
                if time.monotonic() >= deadline:
                    return True  # sigue vivo, solo que tarda en contestar
                time.sleep(0.02)
        return False

    def move_to_libvirt(self, name: str, paths: list[str], on_progress=None, cancelled=lambda: False) -> None:
        """Pasa archivos de la máquina a la carpeta de imágenes de libvirt y corrige sus rutas.

        Los discos se mueven; la imagen ISO se copia (puede ser compartida con otras máquinas).
        """
        if self.status(name) != "detenida":
            raise RuntimeError("Apaga la máquina antes de moverla.")
        vm = self.vms[name]
        moving = {Path(path).resolve() for path in paths}
        # Mover el base de un overlay sin mover/rebasar también el overlay lo deja
        # apuntando a una ruta inexistente. El original nunca se borra en ese caso.
        for other in self.vms.values():
            for candidate in other.disks:
                if not candidate or not Path(candidate).exists() or Path(candidate).resolve() in moving:
                    continue
                try:
                    chain = {Path(p).resolve() for p in disk_tools.backing_chain(self.settings.qemu_img, candidate)}
                except OSError:
                    chain = set()
                if chain & moving:
                    raise RuntimeError("No se puede migrar un backing file mientras exista un disco diferencial "
                                       "que lo usa. Migra el overlay junto con su cadena o consolídalo primero.")
        for index, path in enumerate(paths):
            def part(percent: int, index=index) -> None:
                if on_progress:
                    on_progress((index * 100 + percent) // len(paths))
            new = self.libvirt.import_file(path, base=safe_name(name), move=path != vm.iso,
                                           on_progress=part, cancelled=cancelled)
            if vm.disk == path:
                vm.disk = new
            vm.extra_disks = [{**d, "path": new if d["path"] == path else d["path"]} for d in vm.extra_disks]
            if vm.iso == path:
                vm.iso = new
            self.save()  # tras cada archivo: si se corta a medias, lo ya movido queda registrado

    def protected(self, name: str) -> bool:
        vm = self.vms.get(name)
        return bool(vm and vm.engine == "protected")

    def status(self, name: str) -> str:
        if self.protected(name):
            try:
                return self.libvirt.state(self.vms[name])
            except ProtectedVMError:
                self.integrity[name] = integrity.BACKEND_UNAVAILABLE
                raise
        proc = self.processes.get(name)
        if proc and proc.poll() is not None:
            del self.processes[name]
            proc = None
        try:
            return qmp_command(self.vms[name].qmp_socket, "query-status")["return"]["status"]
        except (OSError, KeyError, ValueError):
            return "running" if proc else "detenida"

    # Órdenes QMP que la interfaz ya usaba -> acción equivalente en libvirt
    _POWER = {"system_powerdown": "powerdown", "system_reset": "reset", "stop": "pause",
              "cont": "resume", "quit": "destroy"}

    def _libvirt_command(self, name: str, execute: str, arguments: Optional[dict]):
        vm = self.vms[name]
        if execute in self._POWER:
            action = self._POWER[execute]
            result = self.libvirt.power(vm, action) or {}
            if action == "powerdown":
                integrity.record_event(vm.uid, "shutdown", "qemu:///system")
            elif action == "destroy":
                integrity.record_event(vm.uid, "destroy", "qemu:///system")
            return result
        if execute == "screendump":
            return self.libvirt.screenshot(vm, (arguments or {})["filename"]) or {}
        if execute == "blockdev-change-medium":
            return self.libvirt.set_disc(vm, (arguments or {})["filename"]) or {}
        if execute == "eject":
            return self.libvirt.set_disc(vm, "") or {}
        if execute == "query-block":
            return [{"device": "cdrom0", "inserted": {"file": self.libvirt.current_disc(vm)}}]
        raise RuntimeError("Esta acción no está disponible en máquinas protegidas.")

    def command(self, name: str, execute: str, arguments: Optional[dict] = None,
                timeout: float = 3.0) -> dict:
        if self.protected(name):
            return self._libvirt_command(name, execute, arguments)
        resp = qmp_command(self.vms[name].qmp_socket, execute, arguments, timeout=timeout)
        if "error" in resp:
            raise RuntimeError(resp["error"].get("desc", "Error de QEMU"))
        return resp["return"]

    def resume_boot(self, name: str) -> None:
        """Arranca una máquina que aún está detenida antes del firmware."""
        if self.status(name) == "prelaunch":
            try:
                self.command(name, "cont")
            except (OSError, RuntimeError, ValueError):
                pass

    def vnc_port(self, name: str) -> Optional[int]:
        """Puerto TCP de la pantalla. Ninguna rama lo usa ya (clásicas: socket Unix; protegidas: descriptor)."""
        if self.protected(name):
            return self.libvirt.vnc_port(self.vms[name])
        return None

    def display_socket(self, name: str) -> Optional[str]:
        """Socket Unix de la pantalla de una máquina clásica en marcha (None si aún no existe)."""
        path = self.vms[name].vnc_socket
        try:
            return path if stat.S_ISSOCK(os.lstat(path).st_mode) else None
        except OSError:
            return None

    def _qemu_pid(self, name: str) -> Optional[int]:
        """PID del QEMU de una máquina clásica: el hijo que lanzamos o, si KEMU se reinició, el del archivo pid.

        Con el archivo se comprueba en /proc que ese PID sigue siendo el QEMU de esta máquina (su línea de órdenes
        lleva el socket QMP propio): así nunca se mata un proceso ajeno que reutilizó el número."""
        proc = self.processes.get(name)
        if proc and proc.poll() is None:
            return proc.pid
        vm = self.vms[name]
        try:
            pid = int(Path(vm.pid_file).read_text().strip())
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (OSError, ValueError):
            return None
        return pid if vm.qmp_socket.encode() in cmdline else None

    @staticmethod
    def _alive(pid: int, proc: Optional[subprocess.Popen]) -> bool:
        if proc is not None:
            return proc.poll() is None  # también recoge el proceso zombi
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        try:  # un zombi que no es hijo nuestro ya no cuenta
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except (OSError, IndexError):
            return True

    @classmethod
    def _wait_gone(cls, pid: int, proc: Optional[subprocess.Popen], seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while cls._alive(pid, proc):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return True

    def force_stop(self, name: str) -> None:
        """Apagado inmediato (como quitar la corriente): `quit` por QMP y, si QEMU no cae en ~0,6 s, SIGKILL.
        Al volver, la máquina ya está detenida y sus sockets limpios."""
        if self.protected(name):
            vm = self.vms[name]
            try:
                self.libvirt.power(vm, "destroy")
                integrity.record_event(vm.uid, "destroy", "qemu:///system")
            except (OSError, RuntimeError, ValueError):
                pass
            return
        vm = self.vms[name]
        pid = self._qemu_pid(name)
        proc = self.processes.pop(name, None)
        try:
            self.command(name, "quit", timeout=0.8)
        except (OSError, RuntimeError, ValueError):
            pass
        if pid is not None and not self._wait_gone(pid, proc, 0.6):
            try:
                os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except (ProcessLookupError, PermissionError):
                pass
            self._wait_gone(pid, proc, 1.0)
        for path in (vm.qmp_socket, vm.vnc_socket, vm.pid_file):
            Path(path).unlink(missing_ok=True)

    # --- Consumo, miniaturas, instantáneas -----------------------------------

    def usage(self, name: str) -> Optional[tuple[float, int]]:
        """(% de CPU del anfitrión, MB residentes) del proceso QEMU. Solo Linux."""
        try:
            pid = int(Path(self.vms[name].pid_file).read_text())
            stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            rss = int(Path(f"/proc/{pid}/statm").read_text().split()[1])
        except (OSError, ValueError, IndexError):
            self._cpu.pop(name, None)
            return None
        seconds = (int(stat[11]) + int(stat[12])) / os.sysconf("SC_CLK_TCK")
        now = time.monotonic()
        before = self._cpu.get(name)
        self._cpu[name] = (now, seconds)
        percent = 0.0
        if before and now > before[0]:
            percent = 100 * (seconds - before[1]) / (now - before[0]) / (os.cpu_count() or 1)
        return max(0.0, percent), rss * os.sysconf("SC_PAGE_SIZE") // 1048576

    def thumbnail_path(self, name: str) -> Path:
        return self.vms[name].path / "thumbnail.ppm"

    def update_thumbnail(self, name: str) -> None:
        path = self.thumbnail_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.command(name, "screendump", {"filename": str(path)})
        except (OSError, RuntimeError, ValueError):
            pass

    def _qemu_img(self, *args: str) -> str:
        try:
            result = subprocess.run([self.settings.qemu_img, *args], check=True, capture_output=True,
                                    text=True, env=clean_environment())
        except subprocess.CalledProcessError as e:
            raise RuntimeError(e.stderr.strip()) from e
        return result.stdout

    def _monitor(self, name: str, line: str) -> str:
        return self.command(name, "human-monitor-command", {"command-line": line}, timeout=180)

    def pool_disk(self, path: str) -> bool:
        """Disco del pool de libvirt que tu usuario no puede abrir: solo se toca por libvirt, con autorización."""
        return not os.access(path, os.R_OK) and self.libvirt.in_pool(path)

    def disk_info(self, path: str) -> tuple[str, int]:
        """(formato, tamaño virtual en bytes)."""
        if self.pool_disk(path):
            info = self.libvirt.volume_info(path, prompt=False)
            return info["format"], info["virtual-size"]
        info = json.loads(self._qemu_img("info", "-U", "--output=json", path))
        return info["format"], info["virtual-size"]

    def disk_user(self, path: str) -> str | None:
        """Nombre de la máquina encendida que usa este disco (o None)."""
        try:
            real = Path(path).resolve()
        except OSError:
            return None
        for name, vm in self.vms.items():
            if any(Path(d).resolve() == real for d in vm.disks if d and os.path.exists(d)) \
                    and self.status(name) != "detenida":
                return name
        return None

    def grow_disk(self, name: str, path: str, gib: int) -> None:
        if self.status(name) != "detenida":
            raise RuntimeError("Apaga la máquina antes de ampliar el disco.")
        fmt, size = self.disk_info(path)
        if fmt in ("qcow", "qed"):
            raise RuntimeError(f"No se puede ampliar un disco {fmt}.")
        if gib * 1024 ** 3 <= size:
            raise RuntimeError("El tamaño nuevo debe ser mayor; reducir destruiría datos.")
        if self.pool_disk(path):
            self.libvirt.resize_volume(path, gib)
            return
        self._qemu_img("resize", "-f", fmt, path, f"{gib}G")

    def snapshots(self, name: str) -> list[tuple[str, str, int]]:
        """Lista (nombre, fecha, bytes de estado de RAM) de las instantáneas del disco principal."""
        disk = self.vms[name].disk
        info = json.loads(self._qemu_img("info", "-U", "--output=json", disk))
        return [(s["name"], time.strftime("%Y-%m-%d %H:%M", time.localtime(s["date-sec"])),
                 s.get("vm-state-size", 0)) for s in info.get("snapshots", [])]

    def snapshot(self, name: str, action: str, tag: str) -> None:
        """action: create, apply o delete."""
        if not tag.replace("-", "").replace("_", "").isalnum():
            raise RuntimeError("Usa solo letras, números, guiones y guiones bajos.")
        if self.protected(name) and self.status(name) != "detenida":
            raise RuntimeError("Apaga la máquina protegida para gestionar sus instantáneas.")
        if self.status(name) == "detenida":
            flag = {"create": "-c", "apply": "-a", "delete": "-d"}[action]
            vm = self.vms[name]
            if self.protected(name):
                locked = [d for d in vm.disks if d and Path(d).exists() and not os.access(d, os.R_OK | os.W_OK)]
                if locked:  # el pool es de root y qemu-img corre como tu usuario: mejor explicarlo que fallar a medias
                    raise RuntimeError("Las instantáneas de una máquina protegida necesitan abrir su disco, que está "
                                       "en el pool de libvirt y no es tuyo:\n" + "\n".join(locked) +
                                       "\nCámbiala a clásica (KEMU exporta el disco) o usa «virsh snapshot-create-as».")
            nvram = [str(vm.nvram)] if vm.firmware == "uefi" and vm.nvram.exists() else []
            for disk in vm.disks + nvram:
                self._qemu_img("snapshot", flag, tag, disk)
        else:
            verb = {"create": "savevm", "apply": "loadvm", "delete": "delvm"}[action]
            output = self._monitor(name, f"{verb} {tag}")
            if output.strip():
                hint = ""
                if any(w in output.lower() for w in ("migrat", "vdagent", "virgl")):
                    hint = ("\n\nEl portapapeles compartido y las carpetas 9p impiden las "
                            "instantáneas en caliente, igual que la aceleración 3D. Apaga la máquina para hacerla, o "
                            "desactívalos en Detalles → Compartir.")
                raise RuntimeError(output.strip() + hint)

    def clone_nvram(self, source: VM, target: VM) -> None:
        if source.nvram.exists():
            ensure_private_dir(target.path)
            shutil.copyfile(source.nvram, target.nvram)
            make_private_file(target.nvram)

    # --- USB del anfitrión ---------------------------------------------------

    def usb_attached(self, name: str) -> set[str]:
        if self.protected(name):
            return self.libvirt.usb_attached(self.vms[name])
        try:
            return {item["name"] for item in self.command(name, "qom-list", {"path": "/machine/peripheral"})}
        except (OSError, RuntimeError, ValueError):
            return set()

    def usb_attach(self, name: str, device: USBDevice) -> None:
        if self.protected(name):
            return self.libvirt.usb_attach(self.vms[name], device)
        self.command(name, "device_add", {"driver": "usb-host", "id": device.qemu_id,
                                          "vendorid": device.vendor, "productid": device.product})

    def usb_detach(self, name: str, device: USBDevice) -> None:
        if self.protected(name):
            return self.libvirt.usb_detach(self.vms[name], device)
        self.command(name, "device_del", {"id": device.qemu_id})
