"""Mover los discos de una máquina a otra carpeta o unidad."""

import os
import shutil
import time
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QProgressDialog

from rc.core.libvirt_backend import StorageNotAccessible  # noqa: F401  (se reexporta)
from rc.core.manager import VMManager
from rc.dialogs.relocate import replace
from rc.core.vm import VM, safe_name

CHUNK = 8 * 1024 * 1024


class Cancelled(Exception):
    pass


def movable(vm: VM) -> list[str]:
    return [d for d in vm.disks if d and Path(d).is_file()]


def preflight(files: list[str], dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    device = dest.stat().st_dev
    needed = sum(Path(f).stat().st_size for f in files if Path(f).stat().st_dev != device)
    if needed > shutil.disk_usage(dest).free:
        raise OSError(f"No hay espacio suficiente en {dest}: hacen falta {needed / 1024 ** 3:.1f} GiB.")


def transfer(src: Path, dst: Path, on_bytes, cancelled) -> None:
    if dst.exists():
        raise FileExistsError(f"Ya existe un archivo con ese nombre en el destino:\n{dst}")
    size = src.stat().st_size
    try:
        os.rename(src, dst)
        on_bytes(size)
        return
    except OSError:
        pass  # otra unidad: se copia y luego se borra el original
    part = dst.with_name(dst.name + ".part")
    try:
        with open(src, "rb") as source, open(part, "wb") as target:
            while chunk := source.read(CHUNK):
                if cancelled():
                    raise Cancelled
                target.write(chunk)
                on_bytes(len(chunk))
        shutil.copystat(src, part)
        os.replace(part, dst)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    src.unlink()


class MoveWorker(QThread):
    progress = Signal(int)

    def __init__(self, files: list[str], dest: Path) -> None:
        super().__init__()
        self.files, self.dest = files, dest
        self.done: dict[str, str] = {}
        self.error = ""
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True

    def run(self) -> None:
        total = sum(Path(f).stat().st_size for f in self.files) or 1
        moved = 0

        def on_bytes(count: int) -> None:
            nonlocal moved
            moved += count
            self.progress.emit(min(100, moved * 100 // total))

        try:
            for src in self.files:
                target = self.dest / Path(src).name
                if target == Path(src):
                    continue
                transfer(Path(src), target, on_bytes, lambda: self.stopped)
                self.done[src] = str(target)
        except Cancelled:
            pass
        except OSError as e:
            self.error = str(e)


class _ProgressTask(QThread):
    progress = Signal(int)

    def __init__(self, func) -> None:
        super().__init__()
        self.func, self.error, self.stopped = func, None, False

    def run(self) -> None:
        try:
            self.func(self.progress.emit, lambda: self.stopped)
        except Exception as e:
            self.error = e


def run_progress(parent, text: str, func) -> Exception | None:
    """Como run_busy, pero con barra de progreso y botón Cancelar.

    `func(on_percent, cancelled)`. Devuelve su error; si el usuario canceló, devuelve Cancelled().
    """
    task = _ProgressTask(func)
    dialog = QProgressDialog(text, "Cancelar", 0, 100, parent)
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    dialog.setMinimumDuration(0)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    task.progress.connect(dialog.setValue)

    def stop() -> None:
        task.stopped = True

    dialog.canceled.connect(stop)
    task.start()
    while task.isRunning():
        QApplication.processEvents()
        time.sleep(0.03)
    QApplication.processEvents()
    dialog.canceled.disconnect(stop)
    dialog.close()
    return Cancelled() if task.stopped else task.error


def offer_libvirt_storage(parent, manager: VMManager, name: str, paths: list[str]) -> bool:
    """Ofrece pasar archivos a la carpeta de imágenes de libvirt, donde su usuario sí puede leerlos."""
    vm = manager.vms[name]
    images = manager.libvirt.images_dir()
    lines = [f"• {p}" + (" (se copia)" if p == vm.iso else "") for p in paths]
    answer = QMessageBox.question(
        parent, "Almacenamiento de la máquina protegida",
        "libvirt ejecuta la máquina con un usuario aparte, que no puede entrar en tu carpeta personal.\n\n"
        f"KEMU puede pasar estos archivos a {images}, donde libvirt los gestiona "
        "(los discos se mueven; la imagen ISO se copia):\n\n" + "\n".join(lines) +
        "\n\nSe pedirá la autorización de polkit. ¿Continuar?")
    if answer != QMessageBox.StandardButton.Yes:
        return False
    try:
        manager.libvirt.write_conn()  # autorizar antes de lanzar el hilo
    except (OSError, RuntimeError, ValueError) as e:
        QMessageBox.critical(parent, "Autorización Polkit", str(e))
        return False
    error = run_progress(parent, "Moviendo a la carpeta de libvirt…",
                         lambda progress, cancelled: manager.move_to_libvirt(name, paths, progress, cancelled))
    if isinstance(error, Cancelled):
        QMessageBox.information(parent, "Mover", "Movimiento cancelado.")
        return False
    if error:
        QMessageBox.critical(parent, "Mover", str(error))
        return False
    return True


def move_vm(parent, manager: VMManager, name: str) -> bool:
    vm = manager.vms[name]
    if vm.engine == "protected":
        images = Path(manager.libvirt.images_dir())
        pending = [d for d in movable(vm) if Path(d).resolve().parent != images]
        if not pending:
            QMessageBox.information(parent, "Mover", f"Los discos de esta máquina ya están en {images}.")
            return False
        return offer_libvirt_storage(parent, manager, name, pending)
    files = movable(vm)
    if not files:
        QMessageBox.information(parent, "Mover", "Esta máquina no tiene discos que mover.")
        return False
    start = str(Path(files[0]).parent.parent)
    chosen = QFileDialog.getExistingDirectory(parent, "Mover los discos a…", start)
    if not chosen:
        return False
    dest = Path(chosen) / safe_name(name)
    try:
        preflight(files, dest)
    except OSError as e:
        QMessageBox.critical(parent, "Mover", str(e))
        return False

    worker = MoveWorker(files, dest)
    dialog = QProgressDialog(f"Moviendo {name}…", "Cancelar", 0, 100, parent)
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    dialog.setMinimumDuration(0)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    worker.progress.connect(dialog.setValue)
    dialog.canceled.connect(worker.stop)
    worker.start()
    while worker.isRunning():
        QApplication.processEvents()
        time.sleep(0.03)
    QApplication.processEvents()
    dialog.canceled.disconnect(worker.stop)
    dialog.close()

    for old, new in worker.done.items():
        replace(vm, old, new)
    if worker.done:
        manager.update(name, vm)
    if worker.error:
        QMessageBox.critical(parent, "Mover", worker.error)
    elif worker.stopped:
        QMessageBox.information(parent, "Mover", "Movimiento cancelado.")
    return bool(worker.done)


class _Task(QThread):
    def __init__(self, func) -> None:
        super().__init__()
        self.func, self.error = func, None

    def run(self) -> None:
        try:
            self.func()
        except Exception as e:
            self.error = e


def run_busy(parent, text: str, func) -> Exception | None:
    """Ejecuta `func` en otro hilo con un aviso de espera; devuelve su error, si lo hubo."""
    task = _Task(func)
    dialog = QProgressDialog(text, "", 0, 0, parent)
    dialog.setCancelButton(None)
    dialog.setWindowModality(Qt.WindowModality.WindowModal)
    dialog.setMinimumDuration(0)
    task.start()
    while task.isRunning():
        QApplication.processEvents()
        time.sleep(0.03)
    dialog.close()
    return task.error
