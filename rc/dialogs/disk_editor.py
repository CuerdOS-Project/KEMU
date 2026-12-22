"""Editor de discos virtuales: información, conversión, tamaño, compactado, comprobación y diferenciales."""

import math
import os
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QToolButton, QVBoxLayout,
    QWidget,
)

from rc.core import disks
from rc.core.libvirt_backend import NATIVE_FORMATS
from rc.core.manager import VMManager
from rc.core.vm import safe_name
from rc.ui.widgets import combo, spin

ERRORS = (OSError, RuntimeError, ValueError, disks.QemuImgError)


class Worker(QThread):
    """Ejecuta una función larga (qemu-img) con progreso y cancelación."""

    progress = Signal(float)

    def __init__(self, func) -> None:
        super().__init__()
        self.func, self.result, self.error = func, None, ""
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True

    def run(self) -> None:
        try:
            self.result = self.func(self.progress.emit, lambda: self.stopped)
        except Exception as e:  # se muestra al usuario
            self.error = str(e)


class NewDiskDialog(QDialog):
    """Datos de un disco nuevo. En modo biblioteca solo pide nombre (la ruta la decide la biblioteca)."""

    def __init__(self, start_dir: str, library: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Nuevo disco virtual")
        self.library_mode = library
        self.name = QLineEdit()
        self.name.setPlaceholderText("Nombre del disco")
        self.folder = QLineEdit(start_dir)
        browse = QPushButton("Examinar…")
        browse.clicked.connect(lambda _c=False: self._browse())
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        self.format = combo({k: disks.DISK_FORMATS[k] for k in disks.CREATE_FORMATS}, "qcow2")
        self.size = spin(20, 1, 65536, " GiB")
        self.prealloc = QCheckBox("Reservar todo el espacio ahora (qcow2 y raw)")
        self.to_library = QCheckBox("Añadir a la biblioteca")
        self.to_library.setChecked(True)
        form = QFormLayout()
        form.addRow("Nombre:", self.name)
        if not library:
            form.addRow("Carpeta:", folder_row)
        form.addRow("Formato:", self.format)
        form.addRow("Tamaño:", self.size)
        form.addRow("", self.prealloc)
        if not library:
            form.addRow("", self.to_library)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def _browse(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Carpeta del disco", self.folder.text())
        if path:
            self.folder.setText(path)

    def accept(self) -> None:
        if not self.name.text().strip():
            QMessageBox.warning(self, "Nombre", "Escribe un nombre para el disco.")
            return
        if not self.library_mode and not Path(self.folder.text()).expanduser().is_dir():
            QMessageBox.warning(self, "Carpeta", "La carpeta no existe.")
            return
        super().accept()

    def target(self) -> str:
        fmt = self.format.currentData()
        return str(Path(self.folder.text()).expanduser() / f"{safe_name(self.name.text().strip())}."
                                                           f"{disks.default_extension(fmt)}")


class ConvertDialog(QDialog):
    def __init__(self, source: str, current: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Convertir disco")
        self.source = Path(source)
        self.format = combo({k: v for k, v in disks.DISK_FORMATS.items() if k in (*disks.CREATE_FORMATS, "qed")},
                            "qcow2" if current != "qcow2" else "raw")
        self.compress = QCheckBox("Comprimir (solo qcow2; más lento de leer y escribir)")
        self.output = QLineEdit()
        browse = QPushButton("Examinar…")
        browse.clicked.connect(lambda _c=False: self._browse())
        row = QHBoxLayout()
        row.addWidget(self.output, 1)
        row.addWidget(browse)
        self.to_library = QCheckBox("Añadir el resultado a la biblioteca")
        self.to_library.setChecked(True)
        note = QLabel("El disco original no se modifica: se crea un archivo nuevo.")
        note.setWordWrap(True)
        form = QFormLayout()
        form.addRow("Formato de destino:", self.format)
        form.addRow("", self.compress)
        form.addRow("Guardar como:", row)
        form.addRow("", self.to_library)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)
        self.format.currentIndexChanged.connect(self._sync)
        self._sync()
        self.resize(520, 220)

    def _sync(self) -> None:
        fmt = self.format.currentData()
        self.compress.setEnabled(fmt in disks.COMPRESSIBLE)
        if not self.compress.isEnabled():
            self.compress.setChecked(False)
        suffix = f".{disks.default_extension(fmt)}"
        current = Path(self.output.text()) if self.output.text() else None
        if current is None or current.parent == self.source.parent:
            self.output.setText(str(self.source.with_name(self.source.stem + "-convertido" + suffix)))

    def _browse(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Guardar como", self.output.text())
        if path:
            self.output.setText(path)


class DiskEditorDialog(QDialog):
    def __init__(self, manager: VMManager, path: str = "", parent=None) -> None:
        super().__init__(parent)
        self.manager = manager
        self.settings = manager.settings
        self.path = ""
        self.remote = False  # disco del pool de libvirt: se lee y se edita por libvirt, con autorización
        self.fixed = bool(path)
        self.worker: Worker | None = None
        self.setWindowTitle("Editor de discos virtuales")
        self.resize(600, 300)

        self.title = QLabel()
        self.title.setTextFormat(Qt.TextFormat.RichText)
        self.title.setWordWrap(True)
        self.title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        pick_menu = QMenu(self)
        pick_menu.addAction("Abrir archivo…", self.open_file)
        pick_menu.addAction("Desde la biblioteca…", self.open_library)
        pick_menu.addAction("Crear uno nuevo…", self.new_disk)
        self.pick = QToolButton()
        self.pick.setText("Cambiar de disco")
        self.pick.setMenu(pick_menu)
        self.pick.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.pick.setVisible(not self.fixed)
        head = QHBoxLayout()
        head.addWidget(self.title, 1)
        head.addWidget(self.pick, 0, Qt.AlignmentFlag.AlignTop)

        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.RichText)
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        # Acciones: las frecuentes a la vista y el resto en «Más». Con un disco de libvirt solo quedan las que
        # libvirt puede hacer (ampliar y convertir); las demás se ocultan en vez de fallar.
        self.act: dict[str, object] = {}
        bar_actions = QHBoxLayout()
        for key, text, slot, tip in (
                ("resize", "Redimensionar…", self.resize_disk, "Amplía el disco (o lo reduce, con riesgo)."),
                ("convert", "Convertir…", self.convert, "Crea una copia en otro formato."),
                ("compact", "Compactar", self.compact, "Reescribe el disco sin bloques vacíos para recuperar espacio."),
                ("check", "Comprobar", self.check, "Busca errores en las estructuras del disco.")):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _c=False, f=slot: f())
            bar_actions.addWidget(b)
            self.act[key] = b
        more_menu = QMenu(self)
        for key, text, slot in (("repair", "Reparar…", self.repair),
                                ("overlay", "Disco diferencial…", self.overlay),
                                ("commit", "Consolidar en el base", self.commit),
                                ("reveal", "Copiar la ruta", self.reveal)):
            self.act[key] = more_menu.addAction(text, slot)
        self.more = QToolButton()
        self.more.setText("Más")
        self.more.setMenu(more_menu)
        self.more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        bar_actions.addWidget(self.more)
        bar_actions.addStretch()

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        self.log.hide()
        self.progress = QProgressBar()
        self.progress.hide()
        self.cancel = QPushButton("Cancelar")
        self.cancel.hide()
        self.cancel.clicked.connect(lambda _c=False: self.worker and self.worker.stop())
        bar = QHBoxLayout()
        bar.addWidget(self.progress, 1)
        bar.addWidget(self.cancel)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(head)
        layout.addWidget(self.summary)
        layout.addLayout(bar_actions)
        layout.addWidget(self.log, 1)
        layout.addStretch(1)
        layout.addLayout(bar)
        layout.addWidget(buttons)
        self.set_disk(path)

    # --- Selección y datos ---------------------------------------------------

    def set_disk(self, path: str) -> None:
        self.path = path
        self.refresh()

    def open_file(self) -> None:
        start = str(Path(self.path).parent) if self.path else self.settings.disk_dir
        path, _ = QFileDialog.getOpenFileName(self, "Abrir disco virtual", start, disks.FILE_FILTER)
        if path:
            self.set_disk(path)

    def open_library(self) -> None:
        from rc.dialogs.library import LibraryDialog
        dialog = LibraryDialog(self.manager, kind="disk", pick=True, parent=self)
        dialog.use_row.hide()  # aquí siempre se edita el original
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected:
            self.set_disk(dialog.selected.path)

    def new_disk(self) -> None:
        dialog = NewDiskDialog(self.settings.disk_dir, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        target, fmt = dialog.target(), dialog.format.currentData()
        gib, prealloc = dialog.size.value(), dialog.prealloc.isChecked()
        self._run(f"Creando {Path(target).name}",
                  lambda p, c: disks.create_disk(self.settings.qemu_img, target, fmt, gib, prealloc),
                  done=lambda _r: self._created(target, dialog.to_library.isChecked()), progress=False)

    def _created(self, path: str, to_library: bool) -> None:
        if to_library:
            self._add_to_library(path)
        self.set_disk(path)

    def _add_to_library(self, path: str) -> None:
        try:
            self.manager.library.add(path, mode="link")
        except ERRORS as e:
            self._log(f"No se pudo añadir a la biblioteca: {e}")

    def _info(self) -> dict | None:
        self._error = ""
        try:
            if self.remote:
                return self.manager.libvirt.volume_info(self.path)
            return disks.info(self.settings.qemu_img, self.path)
        except (*ERRORS, ValueError) as e:
            self._error = str(e)
            self._log(self._error)
            return None

    def refresh(self) -> None:
        busy = bool(self.worker and self.worker.isRunning())
        self.remote = bool(self.path) and self.manager.pool_disk(self.path)
        have = bool(self.path) and (self.remote or os.path.isfile(self.path))
        self.title.setText(f"<b>{Path(self.path).name}</b><br><small>{self.path}</small>" if self.path
                           else "<i>Elige un disco virtual para editarlo.</i>")
        allowed = ("resize", "convert") if self.remote else tuple(self.act)
        for key, widget in self.act.items():
            widget.setEnabled(have and not busy)
            widget.setVisible(key in allowed)
        self.more.setVisible(not self.remote)
        if not have:
            self.summary.setText("" if not self.path
                                 else "<span style='color:#d64545'>El archivo no existe.</span>")
            return
        data = self._info()
        if data is None:
            detail = f"<br><small>{self._error}</small>" if self._error else ""
            self.summary.setText(f"<span style='color:#d64545'>No se pudo leer el disco.</span>{detail}")
            for widget in self.act.values():
                widget.setEnabled(False)
            return
        virtual = int(data.get("virtual-size", 0))
        actual = int(data["actual-size"]) if "actual-size" in data else Path(self.path).stat().st_size
        rows = [("Formato", disks.DISK_FORMATS.get(data.get("format", ""), data.get("format", "?"))),
                ("Tamaño virtual", disks.human_size(virtual)),
                ("Ocupa en el anfitrión", disks.human_size(actual))]
        if data.get("backing-filename"):
            rows.append(("Archivo base", data.get("full-backing-filename") or data["backing-filename"]))
        if data.get("snapshots"):
            rows.append(("Instantáneas internas", str(len(data["snapshots"]))))
        if data.get("encrypted"):
            rows.append(("Cifrado", "sí"))
        if self.remote:
            rows.append(("Acceso", "con autorización de administrador"))
        user = self.manager.disk_user(self.path)
        if user:
            rows.append(("En uso por", f"<span style='color:#d9822b'>{user} (encendida): apágala para editar</span>"))
        text = "".join(f"<tr><td><b>{k}&nbsp;&nbsp;</b></td><td>{v}</td></tr>" for k, v in rows)
        self.summary.setText(f"<table>{text}</table>")
        has_base = bool(data.get("backing-filename"))
        self.act["commit"].setEnabled(not busy and has_base)
        self.act["compact"].setEnabled(not busy and not has_base)

    # --- Ejecución -----------------------------------------------------------

    def _log(self, text: str) -> None:
        if not self.log.isVisible():
            self.log.show()
            self.resize(max(self.width(), 640), max(self.height(), 460))
        self.log.appendPlainText(text)

    def _guard(self, writes: bool = True) -> bool:
        """No se toca un disco que una máquina encendida tiene abierto."""
        if not self.path:
            return False
        user = self.manager.disk_user(self.path)
        if writes and user:
            QMessageBox.warning(self, "Disco en uso", f"La máquina «{user}» está encendida y usa este disco.\n"
                                                      "Apágala antes de modificarlo.")
            return False
        return True

    def _run(self, title: str, func, done=None, progress: bool = True) -> None:
        if self.worker and self.worker.isRunning():
            return
        self._log(f"▶ {title}…")
        self.worker = Worker(func)
        self.progress.setRange(0, 100 if progress else 0)
        self.progress.setValue(0)
        self.progress.show()
        self.cancel.setVisible(progress)
        for widget in self.act.values():
            widget.setEnabled(False)
        self.worker.progress.connect(lambda value: self.progress.setValue(int(value)))
        self.worker.finished.connect(lambda: self._finished(title, done))
        self.worker.start()

    def _finished(self, title: str, done) -> None:
        worker = self.worker
        self.progress.hide()
        self.cancel.hide()
        if worker and worker.error:
            self._log(f"✖ {title}: {worker.error}")
            QMessageBox.critical(self, title, worker.error)
            self.refresh()
            return
        self._log(f"✔ {title}")
        if done:
            done(worker.result if worker else None)
        self.refresh()

    # --- Acciones ------------------------------------------------------------

    def convert(self) -> None:
        if not self._guard(writes=False):
            return
        if self.remote:
            self._convert_remote()
            return
        data = self._info() or {}
        dialog = ConvertDialog(self.path, data.get("format", ""), self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        src, dst = self.path, dialog.output.text().strip()
        fmt, compress = dialog.format.currentData(), dialog.compress.isChecked()
        if not dst:
            return
        self._run(f"Convirtiendo a {fmt}",
                  lambda p, c: disks.convert_disk(self.settings.qemu_img, src, dst, fmt, compress, p, c),
                  done=lambda _r: dialog.to_library.isChecked() and self._add_to_library(dst))

    def _convert_remote(self) -> None:
        labels = {k: v for k, v in disks.DISK_FORMATS.items() if k in NATIVE_FORMATS}
        label, ok = QInputDialog.getItem(self, "Convertir", "Formato de la copia (se guarda en la carpeta de libvirt;\n"
                                         "el disco original no se modifica):", list(labels.values()), 0, False)
        if not ok:
            return
        fmt = next(k for k, v in labels.items() if v == label)
        path, stem = self.path, Path(self.path).stem
        self._run(f"Convirtiendo a {fmt}",
                  lambda p, c: self.manager.libvirt.convert_volume(path, fmt, stem),
                  done=lambda new: self._log(f"Copia creada: {new}"), progress=False)

    def resize_disk(self) -> None:
        if not self._guard():
            return
        data = self._info()
        if not data:
            return
        current = math.ceil(int(data["virtual-size"]) / 1024 ** 3)
        gib, ok = QInputDialog.getInt(self, "Redimensionar", f"Nuevo tamaño virtual (GiB). Ahora: {current} GiB.",
                                      current, current if self.remote else 1, 65536)
        if not ok or gib == current:
            return
        shrink = gib < current
        if shrink and QMessageBox.warning(
                self, "Reducir el disco",
                "Reducir un disco DESTRUYE los datos que estén más allá del nuevo tamaño.\n\n"
                "Antes hay que reducir el sistema de archivos y las particiones dentro del invitado. "
                "Haz una copia de seguridad.\n\n¿Continuar?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        path = self.path
        grow = (lambda p, c: self.manager.libvirt.resize_volume(path, gib)) if self.remote else \
            (lambda p, c: disks.resize_disk(self.settings.qemu_img, path, gib, shrink))
        self._run("Redimensionando", grow,
                  done=lambda _r: self._log("Recuerda ampliar la partición dentro del sistema invitado."
                                            if not shrink else "Comprueba que el invitado sigue arrancando."),
                  progress=False)

    def compact(self) -> None:
        if not self._guard():
            return
        if QMessageBox.question(self, "Compactar",
                                "Se reescribirá el disco sin bloques vacíos. Hace falta espacio libre temporal "
                                "igual al tamaño actual.\n\nSolo se recupera lo que el invitado haya puesto a cero "
                                "o liberado (p. ej. con fstrim). ¿Continuar?") != QMessageBox.StandardButton.Yes:
            return
        path = self.path

        def done(result) -> None:
            before, after = result
            self._log(f"Tamaño en el anfitrión: {disks.human_size(before)} → {disks.human_size(after)}")

        self._run("Compactando", lambda p, c: disks.compact_disk(self.settings.qemu_img, path, p, c), done=done)

    def check(self) -> None:
        if not self._guard(writes=False):
            return
        path = self.path
        self._run("Comprobando", lambda p, c: disks.check_disk(self.settings.qemu_img, path),
                  done=lambda out: self._log(out.strip() or "Sin errores."), progress=False)

    def repair(self) -> None:
        if not self._guard():
            return
        labels = {"leaks": "Solo fugas de espacio (seguro)", "all": "Todo, incluida la corrupción (arriesgado)"}
        label, ok = QInputDialog.getItem(self, "Reparar", "Qué reparar:", list(labels.values()), 0, False)
        if not ok:
            return
        mode = next(k for k, v in labels.items() if v == label)
        if QMessageBox.warning(self, "Reparar",
                               "Reparar modifica el disco. Si es valioso, copia el archivo antes.\n\n¿Continuar?",
                               QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                               QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        path = self.path
        self._run("Reparando", lambda p, c: disks.check_disk(self.settings.qemu_img, path, mode),
                  done=lambda out: self._log(out.strip()), progress=False)

    def overlay(self) -> None:
        if not self._guard(writes=False):
            return
        base = Path(self.path)
        suggestion = str(base.with_name(base.stem + "-diff.qcow2"))
        target, _ = QFileDialog.getSaveFileName(self, "Disco diferencial", suggestion, "qcow2 (*.qcow2)")
        if not target:
            return
        backing = self.path
        QMessageBox.information(self, "Disco diferencial",
                                "El disco base pasa a ser de solo lectura en la práctica: si lo modificas, "
                                "el diferencial se corrompe. No lo uses en otra máquina mientras tanto.")
        self._run("Creando disco diferencial",
                  lambda p, c: disks.create_disk(self.settings.qemu_img, target, "qcow2", 0, backing=backing),
                  done=lambda _r: self.set_disk(target), progress=False)

    def commit(self) -> None:
        if not self._guard():
            return
        if QMessageBox.question(self, "Consolidar",
                                "Los cambios de este disco se escribirán en su archivo base. "
                                "Otros discos diferenciales que dependan del base quedarían inválidos.\n\n"
                                "¿Continuar?") != QMessageBox.StandardButton.Yes:
            return
        path = self.path
        self._run("Consolidando", lambda p, c: disks.commit_disk(self.settings.qemu_img, path, p, c))

    def reveal(self) -> None:
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(self.path)
        self._log(f"Ruta copiada: {self.path}")

    def closeEvent(self, event) -> None:
        if self.worker and self.worker.isRunning():
            event.ignore()  # un hilo en marcha no puede destruirse
            return
        super().closeEvent(event)

    def reject(self) -> None:
        self._close_checked()

    def accept(self) -> None:
        self._close_checked()

    def _close_checked(self) -> None:
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, "Editor de discos", "Espera a que termine la operación o cancélala.")
            return
        super().accept()
