"""Colección de máquinas al estilo GNOME Boxes."""

import time
from pathlib import Path

from PySide6.QtCore import QEventLoop, QProcess, QSize, Qt, QTimer
from PySide6.QtGui import QIcon, QKeySequence, QPainter, QPalette, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QProgressDialog, QStackedWidget, QVBoxLayout, QWidget,
)

from rc import __version__
from rc.dialogs.about_dialog import AboutDialog
from rc.dialogs.disk_editor import DiskEditorDialog
from rc.dialogs.library import LibraryDialog
from rc.ui.header import HeaderBar, button
from rc.ui.icons import SVG_DIR, icon, pixmap
from rc.core import platform
from rc.core.manager import VMManager
from rc.core.libvirt_backend import StorageNotAccessible
from rc.dialogs.move import move_vm, offer_libvirt_storage, run_busy
from rc.dialogs.network_ui import NetworkManagerDialog
from rc.dialogs.properties import PropertiesDialog
from rc.dialogs.relocate import RelocateDialog, missing
from rc.core.settings import Settings
from rc.dialogs.settings_dialog import SettingsDialog
from rc.core.vm import VM, disk_format
from rc.windows.vm_window import VMWindow
from rc.dialogs.wizard import NewVMWizard

NAME = Qt.ItemDataRole.UserRole
THUMB = QSize(240, 180)
ERRORS = (OSError, RuntimeError, ValueError)


class MainWindow(QMainWindow):
    def __init__(self, manager: VMManager, settings: Settings) -> None:
        super().__init__()
        self.manager = manager
        self.settings = settings
        self.windows: dict[str, VMWindow] = {}
        self.states: dict[str, str] = {}
        self.lost: set[str] = set()
        self.setWindowTitle("KEMU")
        self.resize(880, 600)
        manager.libvirt.busy = self._busy  # la autorización de polkit puede tardar: ventana de espera
        QTimer.singleShot(600, self._vm_notice)

        header = HeaderBar("", self)
        header.left.addWidget(button("list-add", "Nueva máquina", self.new_vm))
        self.tools = {
            "start": button("media-playback-start", "Iniciar / abrir", lambda: self._on_selected(self.open_vm)),
            "stop": button("system-shutdown", "Apagar (ACPI)", lambda: self._on_selected(self.shutdown)),
            "properties": button("document-properties", "Propiedades", lambda: self._on_selected(self.properties)),
            "move": button("folder-move", "Mover los discos a otra ubicación", lambda: self._on_selected(self.move)),
            "clone": button("edit-copy", "Clonar", lambda: self._on_selected(self.clone_vm)),
            "delete": button("edit-delete", "Eliminar", lambda: self._on_selected(self.delete_vm)),
        }
        for tool in self.tools.values():
            header.left.addWidget(tool)
        header.right.addWidget(button("system-search", "Buscar", self.toggle_search))
        menu = QMenu(self)
        menu.addAction("Preferencias", self.preferences)
        menu.addAction("Biblioteca de imágenes…", self.open_library)
        menu.addAction("Editor de discos virtuales…", self.open_disk_editor)
        menu.addAction("Gestor de redes…", lambda: NetworkManagerDialog(self.manager, self).exec())
        menu.addAction("Acerca de KEMU", self.about)
        menu.addAction("Salir", self.close)
        header.right.addWidget(button("open-menu", "Menú", menu=menu))
        self.addToolBar(header)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Buscar…")
        self.search.setClearButtonEnabled(True)
        self.search.hide()
        self.search.textChanged.connect(lambda _text: self.refresh())
        QShortcut(QKeySequence.StandardKey.Find, self, self.toggle_search)

        self.grid = QListWidget()
        self.grid.setViewMode(QListWidget.ViewMode.IconMode)
        self.grid.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.grid.setMovement(QListWidget.Movement.Static)
        self.grid.setIconSize(THUMB)
        self.grid.setSpacing(16)
        self.grid.setFrameShape(QListWidget.Shape.NoFrame)
        self.grid.itemActivated.connect(lambda item: self.open_vm(item.data(NAME)))
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._context_menu)
        self.grid.currentItemChanged.connect(lambda *_: self._sync_tools())

        self.empty = QLabel("No hay máquinas\n\nPulsa + para crear la primera")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.grid)
        self.stack.addWidget(self.empty)

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.search)
        layout.addWidget(self.stack)
        self.setCentralWidget(body)

        self.refresh()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(2000)
        # Tras pedir un apagado ACPI se vigila esa máquina cada 250 ms para reflejar el final al instante
        self._off_watch: dict[str, float] = {}
        self._off_timer = QTimer(self)
        self._off_timer.setInterval(250)
        self._off_timer.timeout.connect(self._poll_shutdown)

    def bring_to_front(self) -> None:
        """Otra copia de KEMU intentó abrirse: se muestra esta ventana (y se avisa si el sistema no deja enfocar)."""
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        QApplication.alert(self)

    def _busy(self, text: str, func):
        """Ejecuta `func` en otro hilo mostrando una espera; relanza su error."""
        box: list = []
        error = run_busy(self, text, lambda: box.append(func()))
        if error:
            raise error
        return box[0] if box else None

    def open_library(self) -> None:
        LibraryDialog(self.manager, parent=self).exec()

    def open_disk_editor(self) -> None:
        DiskEditorDialog(self.manager, parent=self).exec()

    def preferences(self) -> None:
        dialog = SettingsDialog(self.settings, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        new = Path(dialog.new_vm_dir).expanduser()
        if new == self.manager.root:
            return
        answer = QMessageBox.question(
            self, "Carpeta de máquinas",
            f"¿Mover las máquinas existentes a\n{new}?\n\nSe mueven sus carpetas, configuraciones y los discos "
            "que estén dentro de ellas. Puede tardar si hay que copiar entre unidades.")
        if answer != QMessageBox.StandardButton.Yes:
            return
        error = run_busy(self, "Moviendo las máquinas…", lambda: self.manager.move_library(new))
        if error:
            QMessageBox.critical(self, "Carpeta de máquinas", str(error))
            return
        self.settings.vm_dir = str(new)
        self.settings.save()
        self.refresh()

    def about(self) -> None:
        AboutDialog(
            self, name="KEMU", version=__version__, logo=str(SVG_DIR / "kemu.svg"),
            description="Gestor de máquinas virtuales QEMU al estilo semi-avanzado.",
        ).exec()

    def _vm_notice(self) -> None:
        """Avisa una sola vez si KEMU corre dentro de una VM que no ofrece KVM."""
        if self.settings.vm_notice_seen or not platform.in_vm() or platform.kvm_available():
            return
        self.settings.vm_notice_seen = True
        self.settings.save()
        QMessageBox.information(
            self, "KEMU dentro de una máquina virtual",
            f"KEMU se está ejecutando dentro de una VM ({platform.hypervisor()}) sin KVM anidado.\n\n"
            "Las máquinas funcionarán por emulación pura y irán más lentas, y la aceleración 3D no estará "
            "disponible.\n\nPara acelerarlas, activa la virtualización anidada en el anfitrión "
            "(p. ej. «Pasar la CPU del anfitrión» / «host-passthrough» en virt-manager).")

    def _selected(self) -> str | None:
        item = self.grid.currentItem()
        return item.data(NAME) if item else None

    def _on_selected(self, action) -> None:
        name = self._selected()
        if name:
            action(name)

    def _sync_tools(self) -> None:
        name = self._selected()
        state = self.states.get(name) if name else None
        off = state == "detenida"
        enabled = {"start": name is not None, "stop": name is not None and not off,
                   "properties": name is not None, "move": off, "clone": off, "delete": off}
        for key, tool in self.tools.items():
            tool.setEnabled(enabled[key])

    def shutdown(self, name: str) -> None:
        if name in self._off_watch:  # segunda pulsación: el invitado no responde o está tardando
            answer = QMessageBox.question(
                self.windows.get(name) or self, name,
                "Ya se pidió apagar y la máquina sigue encendida.\n\n¿Forzar el apagado? "
                "Es como desconectar la corriente.")
            if answer == QMessageBox.StandardButton.Yes:
                self._off_watch.pop(name, None)
                self.manager.force_stop(name)
                self.refresh()
            return
        try:
            if self.manager.status(name) == "paused":
                self.manager.command(name, "cont")  # en pausa el invitado no puede atender la orden
            self.manager.command(name, "system_powerdown")
        except ERRORS as e:
            QMessageBox.critical(self, "Apagar", str(e))
            return
        self.watch_shutdown(name)

    def watch_shutdown(self, name: str) -> None:
        """Vigila una máquina a la que se pidió apagar: en cuanto QEMU termina, se limpia y se actualiza todo."""
        self._off_watch[name] = time.monotonic() + 120  # si el invitado ignora el ACPI, se deja de vigilar
        if not self._off_timer.isActive():
            self._off_timer.start()

    def _poll_shutdown(self) -> None:
        done = False
        for name, deadline in list(self._off_watch.items()):
            try:
                state = self.manager.status(name)
            except ERRORS:
                state = "detenida"
            if state == "shutdown":
                self.manager.force_stop(name)  # QEMU queda esperando tras apagarse: se cierra al momento
                state = "detenida"
            if state == "detenida" or time.monotonic() > deadline:
                del self._off_watch[name]
                done = done or state == "detenida"
        if not self._off_watch:
            self._off_timer.stop()
        if done:
            self.refresh()

    def toggle_search(self) -> None:
        self.search.setVisible(self.search.isHidden())
        if self.search.isHidden():
            self.search.clear()
        else:
            self.search.setFocus()

    def _thumbnail(self, name: str) -> QIcon:
        badge = f"os-{self.manager.vms[name].guest_os}"
        shot = QPixmap()
        if self.states.get(name) != "detenida":
            shot.load(str(self.manager.thumbnail_path(name)))
        canvas = QPixmap(THUMB)
        canvas.fill(self.palette().color(QPalette.ColorRole.Base))
        painter = QPainter(canvas)
        if shot.isNull():
            painter.drawPixmap((THUMB.width() - 96) // 2, (THUMB.height() - 96) // 2, pixmap(badge, 96))
        else:
            shot = shot.scaled(THUMB, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            painter.drawPixmap((THUMB.width() - shot.width()) // 2, (THUMB.height() - shot.height()) // 2, shot)
            painter.drawPixmap(THUMB.width() - 44, THUMB.height() - 44, pixmap(badge, 36))
        painter.end()
        result = QIcon()
        for mode in (QIcon.Mode.Normal, QIcon.Mode.Selected):
            result.addPixmap(canvas, mode)  # sin tinte al seleccionar
        return result

    def refresh(self) -> None:
        current = self.grid.currentItem()
        selected = current.data(NAME) if current else None
        for name in self.manager.vms:
            state = self.manager.status(name)
            if state == "shutdown":
                self.manager.force_stop(name)
                state = "detenida"
            elif state == "prelaunch" and name not in self.windows:
                self.manager.resume_boot(name)
            elif state == "running" and (self.isActiveWindow()
                                         or not self.manager.thumbnail_path(name).exists()):
                # La captura frena un instante la máquina y la interfaz: solo si se está mirando la colección
                self.manager.update_thumbnail(name)
            self.states[name] = state

        self.lost = {n for n, vm in self.manager.vms.items()
                     if self.states[n] == "detenida" and missing(vm)}
        text = self.search.text().lower()
        self.grid.clear()
        for name in sorted(self.manager.vms, key=str.lower):
            if text not in name.lower():
                continue
            status = {"detenida": "Apagada", "paused": "Pausada"}.get(self.states[name], "Encendida")
            if name in self.lost:
                status = "Archivos no encontrados"
            if self.manager.vms[name].engine == "protected":
                status += " · protegida"
            item = QListWidgetItem(self._thumbnail(name), f"{name}\n{status}")
            item.setData(NAME, name)
            item.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
            self.grid.addItem(item)
            if name == selected:
                self.grid.setCurrentItem(item)
        self.stack.setCurrentIndex(0 if self.manager.vms else 1)
        self._sync_tools()

        for name, window in list(self.windows.items()):
            if self.states.get(name) == "detenida":
                window.close()  # el invitado se apagó
            else:
                window.update_state(self.states[name])

    def _context_menu(self, pos) -> None:
        item = self.grid.itemAt(pos)
        if not item:
            return
        name = item.data(NAME)
        off = self.states.get(name) == "detenida"
        menu = QMenu(self)
        menu.addAction("Abrir", lambda: self.open_vm(name))
        if not off:
            menu.addAction(icon("system-shutdown"), "Apagar", lambda: self.shutdown(name))
            menu.addAction(icon("system-reboot"), "Forzar reinicio", lambda: self.force_reset(name))
            menu.addAction(icon("process-stop"), "Forzar apagado", lambda: self.force_off(name))
        menu.addSeparator()
        if name in self.lost:
            menu.addAction("Localizar archivos…", lambda: self.locate(name))
        menu.addAction("Mover…", lambda: self.move(name)).setEnabled(off)
        menu.addAction("Clonar", lambda: self.clone_vm(name)).setEnabled(off)
        menu.addAction("Eliminar", lambda: self.delete_vm(name)).setEnabled(off)
        menu.addSeparator()
        menu.addAction("Propiedades", lambda: self.properties(name))
        menu.exec(self.grid.viewport().mapToGlobal(pos))

    def open_vm(self, name: str) -> None:
        """Como en Boxes: abrir una máquina apagada la enciende."""
        if self.manager.status(name) == "detenida" and missing(self.manager.vms[name]) and not self.locate(name):
            return
        if self.manager.status(name) == "detenida":
            try:
                try:
                    self.manager.start(name)
                except StorageNotAccessible as e:
                    # Archivos en /home u otro sitio que el usuario de libvirt no alcanza: ofrecer moverlos
                    if not offer_libvirt_storage(self, self.manager, name, e.paths):
                        return
                    self.manager.start(name)
            except ERRORS as e:
                QMessageBox.critical(self, "Error al iniciar", str(e))
                return
        if self.manager.warning:
            QMessageBox.warning(self, "Sin aceleración KVM", self.manager.warning)
            self.manager.warning = ""
        if self.manager.libvirt.notice:
            QMessageBox.information(self, "Sin sonido", self.manager.libvirt.notice)
            self.manager.libvirt.notice = ""
        if self.manager.protected(name) and not self.manager.libvirt.authorized():
            try:
                self.manager.libvirt.write_conn()  # la pantalla se abre con la conexión autorizada
            except ERRORS as e:
                QMessageBox.warning(self, "Autorización Polkit", str(e))
        window = self.windows.get(name)
        if window is None:
            window = self.windows[name] = VMWindow(name, self.manager, self.settings)
            window.closed.connect(lambda n: self.windows.pop(n, None))
            window.properties_requested.connect(self.properties)
            window.shutdown_requested.connect(self.shutdown)
        window.show()
        window.raise_()
        window.activateWindow()
        window.update_state(self.manager.status(name))
        window.display.setFocus()

    def locate(self, name: str) -> bool:
        dialog = RelocateDialog(self.manager.vms[name], self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                self.manager.update(name, dialog.vm)
            except OSError as e:
                QMessageBox.critical(self, "Archivos", str(e))
        self.refresh()
        return not missing(self.manager.vms[name])

    def move(self, name: str) -> None:
        if move_vm(self, self.manager, name):
            self.refresh()

    def properties(self, name: str) -> None:
        dialog = PropertiesDialog(name, self.manager, self.windows.get(name) or self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.refresh()
            return
        vm = dialog.result_vm()
        self.states.pop(name, None)
        try:
            self.manager.update(name, vm)
        except ERRORS as e:
            QMessageBox.critical(self, "Propiedades", str(e))
        self.refresh()

    def force_reset(self, name: str) -> None:
        answer = QMessageBox.question(self, name, "¿Forzar el reinicio? Es como pulsar el botón reset: "
                                                  "se perderá lo que no esté guardado.")
        if answer == QMessageBox.StandardButton.Yes:
            try:
                self.manager.command(name, "system_reset")
            except ERRORS as e:
                QMessageBox.critical(self, "Reiniciar", str(e))
            self.refresh()

    def force_off(self, name: str) -> None:
        answer = QMessageBox.question(self, name, "¿Forzar el apagado? Es como desconectar la corriente.")
        if answer == QMessageBox.StandardButton.Yes:
            self.manager.force_stop(name)
            self.refresh()

    def new_vm(self) -> None:
        wizard = NewVMWizard(self.settings, self.manager, self)
        if wizard.exec() == QDialog.DialogCode.Accepted:
            self._add(wizard.vm)
            if self.settings.open_window_on_start:
                self.open_vm(wizard.vm.name)

    def _add(self, vm: VM) -> None:
        self.manager.vms[vm.name] = vm
        self.manager.save()
        self.search.clear()
        self.refresh()

    def clone_vm(self, name: str) -> None:
        source = self.manager.vms[name]
        new, number = f"{name} (copia)", 2
        while new in self.manager.vms:
            new, number = f"{name} (copia {number})", number + 1
        data = {**source.to_dict(), "name": new}
        del data["uid"]
        data["folder"] = self.manager.new_folder(new)
        folder = self.manager.root / data["folder"]
        copies = []
        try:
            for index, disk in enumerate(source.disks):
                target = folder / f"disco{index or ''}.qcow2"
                copies.append(self._copy_disk(disk, target))
            extras = [{**old, "path": new} for old, new in zip(source.extra_disks, copies[1:])]
            clone = VM.from_dict({**data, "disk": copies[0], "extra_disks": extras})
            self.manager.clone_nvram(source, clone)
        except ERRORS as e:
            QMessageBox.critical(self, "Error al clonar", str(e))
            return
        self._add(clone)

    def _copy_disk(self, source: str, target: Path) -> str:
        """Copia un disco sin congelar la interfaz."""
        progress = QProgressDialog("Copiando disco…", "", 0, 0, self)
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.ApplicationModal)
        progress.show()
        process = QProcess(self)
        loop = QEventLoop()
        process.finished.connect(loop.quit)
        process.errorOccurred.connect(loop.quit)
        process.start(self.settings.qemu_img,
                      ["convert", "-f", disk_format(source), "-O", "qcow2", source, str(target)])
        loop.exec()
        progress.close()
        if process.error() == QProcess.ProcessError.FailedToStart or process.exitCode() != 0:
            raise RuntimeError(bytes(process.readAllStandardError()).decode(errors="replace")
                               or "No se pudo ejecutar qemu-img")
        return str(target)

    def delete_vm(self, name: str) -> None:
        answer = QMessageBox.question(
            self, "Eliminar", f"¿Eliminar «{name}»?\nEl disco NO se borra:\n{self.manager.vms[name].disk}")
        if answer == QMessageBox.StandardButton.Yes:
            try:
                self.manager.delete(name)
            except ERRORS as e:
                QMessageBox.critical(self, "Eliminar", str(e))
                return
            self.states.pop(name, None)
            self.refresh()

    def _running(self) -> list[str]:
        return [n for n in self.manager.vms if self.manager.status(n) != "detenida"]

    def closeEvent(self, event) -> None:
        running = self._running()
        action = self.settings.close_action
        if running and action == "ask":
            box = QMessageBox(QMessageBox.Icon.Question, "Salir de KEMU",
                              "Hay máquinas encendidas:\n" + "\n".join(running), parent=self)
            keep = box.addButton("Dejarlas encendidas", QMessageBox.ButtonRole.AcceptRole)
            off = box.addButton("Apagarlas", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Cancelar", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is off:
                action = "off"
            elif box.clickedButton() is keep:
                action = "keep"
            else:
                event.ignore()
                return
        if action == "off":
            for name in running:
                try:
                    self.manager.command(name, "system_powerdown")
                except ERRORS:
                    pass
        self.timer.stop()
        self._off_timer.stop()
        for window in list(self.windows.values()):
            window.display.disconnect_vm()
            window.deleteLater()
        self.windows.clear()
        self.manager.libvirt.close()
        event.accept()
        QApplication.quit()
