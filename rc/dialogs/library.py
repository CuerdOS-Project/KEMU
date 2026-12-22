"""Biblioteca de imágenes de disco: catálogo de discos virtuales e ISOs para añadir a las máquinas."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from rc.core import disks
from rc.core.library import ADD_MODES, KINDS, USE_MODES, LibraryEntry
from rc.core.manager import VMManager
from rc.dialogs.disk_editor import DiskEditorDialog, NewDiskDialog
from rc.dialogs.move import run_busy
from rc.ui.widgets import combo

ERRORS = (OSError, RuntimeError, ValueError, disks.QemuImgError)
ENTRY = Qt.ItemDataRole.UserRole
COLUMNS = ("Nombre", "Tipo", "Formato", "Tamaño virtual", "En disco", "Estado")


class LibraryDialog(QDialog):
    """Gestiona la biblioteca. Con `pick=True` devuelve la imagen elegida en `selected` y el modo de uso."""

    def __init__(self, manager: VMManager, kind: str | None = None, pick: bool = False, parent=None) -> None:
        super().__init__(parent)
        self.manager, self.library, self.settings = manager, manager.library, manager.settings
        self.kind, self.pick = kind, pick
        self.selected: LibraryEntry | None = None
        self.setWindowTitle("Biblioteca de imágenes" if not pick else "Elegir de la biblioteca")
        self.resize(760, 480)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Buscar…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _t: self.fill())
        self.filter = combo({"all": "Discos e ISOs", "disk": "Solo discos", "iso": "Solo ISOs"}, kind or "all")
        self.filter.setEnabled(kind is None)
        self.filter.currentIndexChanged.connect(lambda _i: self.fill())
        top = QHBoxLayout()
        top.addWidget(self.search, 1)
        top.addWidget(self.filter)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 220)
        self.table.itemSelectionChanged.connect(self._sync)
        self.table.itemDoubleClicked.connect(lambda _i: self._double_click())

        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setEnabled(False)

        def tool(text: str, slot, tip: str = "") -> QPushButton:
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _c=False: slot())
            return b

        self.btn_edit = tool("Editar disco…", self.edit, "Convertir, redimensionar, compactar…")
        self.btn_rename = tool("Renombrar…", self.rename)
        self.btn_note = tool("Notas…", self.edit_note)
        self.btn_remove = tool("Quitar…", self.remove, "Quita la imagen del catálogo")
        self.btn_locate = tool("Localizar…", self.locate, "Indica dónde está ahora el archivo")
        tools = QHBoxLayout()
        for b in (tool("Añadir archivos…", self.add_files, "Discos virtuales o ISOs"),
                  tool("Añadir carpeta…", self.add_folder, "Añade todo lo que contenga"),
                  tool("Nuevo disco…", self.new_disk), self.btn_edit, self.btn_rename, self.btn_note,
                  self.btn_locate, self.btn_remove):
            tools.addWidget(b)
        tools.addStretch()

        self.use_mode = combo(USE_MODES, "copy")
        self.use_row = QWidget()
        use = QHBoxLayout(self.use_row)
        use.setContentsMargins(0, 0, 0, 0)
        use.addWidget(QLabel("Al añadirla a la máquina:"))
        use.addWidget(self.use_mode, 1)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel if pick
                                        else QDialogButtonBox.StandardButton.Close)
        self.ok = None
        if pick:
            self.ok = self.buttons.addButton("Usar esta imagen", QDialogButtonBox.ButtonRole.AcceptRole)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.note)
        layout.addLayout(tools)
        if pick:
            layout.addWidget(self.use_row)
        layout.addWidget(self.buttons)

        added = self.library.scan_downloads()  # las ISO descargadas desde KEMU aparecen solas
        if added:
            self.note.setText(f"Se añadieron {added} imagen(es) de la carpeta de descargas.")
        self.fill()

    # --- Tabla ---------------------------------------------------------------

    def _filter_kind(self) -> str | None:
        value = self.filter.currentData()
        return None if value == "all" else value

    def current(self) -> LibraryEntry | None:
        row = self.table.currentRow()
        item = self.table.item(row, 0) if row >= 0 else None
        return self.library.get(item.data(ENTRY)) if item else None

    def fill(self, keep: str | None = None) -> None:
        keep = keep or (self.current().id if self.current() else None)
        text = self.search.text().strip().lower()
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            entries = [e for e in self.library.of_kind(self._filter_kind()) if text in e.name.lower()]
            for entry in entries:
                if entry.exists and entry.kind == "disk" and not entry.virtual:
                    self.library.refresh_info(entry, self.settings.qemu_img)
            self.library.save()
        finally:
            QApplication.restoreOverrideCursor()
        self.table.setRowCount(len(entries))
        for row, entry in enumerate(sorted(entries, key=lambda e: e.name.lower())):
            user = self.manager.disk_user(entry.path) if entry.exists else None
            state = "Falta el archivo" if not entry.exists else (f"En uso por {user}" if user else "Disponible")
            cells = [entry.name, KINDS.get(entry.kind, entry.kind), entry.fmt or "?",
                     disks.human_size(entry.virtual) if entry.virtual and entry.kind == "disk" else "—",
                     disks.human_size(entry.actual) if entry.exists else "—", state]
            for column, value in enumerate(cells):
                item = QTableWidgetItem(value)
                item.setData(ENTRY, entry.id)
                item.setToolTip(entry.path + (f"\n{entry.note}" if entry.note else ""))
                if not entry.exists:
                    item.setForeground(QColor("#d64545"))
                self.table.setItem(row, column, item)
            if entry.id == keep:
                self.table.selectRow(row)
        self._sync()

    def _sync(self) -> None:
        entry = self.current()
        have = entry is not None
        for b in (self.btn_rename, self.btn_note, self.btn_remove):
            b.setEnabled(have)
        self.btn_edit.setEnabled(have and entry.kind == "disk" and entry.exists)
        self.btn_locate.setEnabled(have and not entry.exists)
        if entry and entry.note:
            self.note.setText(entry.note)
        elif not self.note.text().startswith("Se añadieron"):
            self.note.setText("")
        if self.ok:
            self.ok.setEnabled(have and entry.exists)
        self.use_row.setVisible(self.pick and not (entry and entry.kind == "iso"))

    def _double_click(self) -> None:
        if self.pick and self.ok and self.ok.isEnabled():
            self.accept()

    # --- Acciones ------------------------------------------------------------

    def _ask_mode(self) -> str | None:
        label, ok = QInputDialog.getItem(self, "Añadir a la biblioteca", "Qué hacer con los archivos:",
                                         list(ADD_MODES.values()), 0, False)
        return next(k for k, v in ADD_MODES.items() if v == label) if ok else None

    def add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Añadir imágenes", self.settings.disk_dir, disks.FILE_FILTER)
        if not paths:
            return
        mode = self._ask_mode()
        if mode is None:
            return
        errors = []

        def work() -> None:
            for path in paths:
                try:
                    self.library.add(path, mode=mode)
                except (OSError, ValueError) as e:
                    errors.append(f"{Path(path).name}: {e}")

        error = run_busy(self, "Añadiendo a la biblioteca…", work)
        if error:
            errors.append(str(error))
        if errors:
            QMessageBox.warning(self, "Biblioteca", "\n".join(errors))
        self.fill()

    def add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Carpeta con imágenes", self.settings.disk_dir)
        if folder:
            added = self.library.scan(folder)
            QMessageBox.information(self, "Biblioteca", f"Se añadieron {added} imagen(es).")
            self.fill()

    def new_disk(self) -> None:
        dialog = NewDiskDialog("", library=True, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        name, fmt = dialog.name.text().strip(), dialog.format.currentData()
        gib, prealloc = dialog.size.value(), dialog.prealloc.isChecked()
        result: list[LibraryEntry] = []
        error = run_busy(self, "Creando el disco…", lambda: result.append(
            self.library.create_disk(self.settings.qemu_img, name, fmt, gib, prealloc)))
        if error:
            QMessageBox.critical(self, "Nuevo disco", str(error))
        self.fill(result[0].id if result else None)

    def edit(self) -> None:
        entry = self.current()
        if entry:
            DiskEditorDialog(self.manager, entry.path, self).exec()
            entry.virtual = 0  # el tamaño pudo cambiar: se vuelve a leer
            self.fill(entry.id)

    def rename(self) -> None:
        entry = self.current()
        if not entry:
            return
        name, ok = QInputDialog.getText(self, "Renombrar", "Nombre:", text=entry.name)
        if ok and name.strip():
            self.library.update(entry, name=name)
            self.fill(entry.id)

    def edit_note(self) -> None:
        entry = self.current()
        if not entry:
            return
        text, ok = QInputDialog.getMultiLineText(self, "Notas", entry.name, entry.note)
        if ok:
            self.library.update(entry, note=text.strip())
            self.fill(entry.id)

    def locate(self) -> None:
        entry = self.current()
        if not entry:
            return
        path, _ = QFileDialog.getOpenFileName(self, "Localizar el archivo", str(Path(entry.path).parent),
                                              disks.FILE_FILTER)
        if path:
            self.library.update(entry, path=path, virtual=0)
            self.fill(entry.id)

    def remove(self) -> None:
        entry = self.current()
        if not entry:
            return
        managed = False
        try:
            managed = Path(entry.path).resolve().is_relative_to(self.library.images.resolve())
        except OSError:
            pass
        box = QMessageBox(QMessageBox.Icon.Question, "Quitar de la biblioteca",
                          f"¿Quitar «{entry.name}» de la biblioteca?", parent=self)
        only = box.addButton("Quitar del catálogo", QMessageBox.ButtonRole.AcceptRole)
        delete = box.addButton("Quitar y borrar el archivo", QMessageBox.ButtonRole.DestructiveRole) if managed else None
        box.addButton("Cancelar", QMessageBox.ButtonRole.RejectRole)
        if managed:
            box.setInformativeText("El archivo está guardado dentro de la biblioteca.")
        else:
            box.setInformativeText("El archivo no se borra: está fuera de la biblioteca.")
        box.exec()
        clicked = box.clickedButton()
        if clicked is not None and (clicked is only or clicked is delete):
            if clicked is delete and self.manager.disk_user(entry.path):
                QMessageBox.warning(self, "Biblioteca", "Una máquina encendida usa este archivo.")
                return
            self.library.remove(entry.id, delete_file=clicked is delete)
            self.fill()

    # --- Resultado -----------------------------------------------------------

    def accept(self) -> None:
        if self.pick:
            entry = self.current()
            if not entry or not entry.exists:
                return
            self.selected = entry
        super().accept()

    def chosen_mode(self) -> str:
        return self.use_mode.currentData()
