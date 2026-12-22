"""Pestaña «Discos» de las propiedades: disco principal y discos adicionales de la máquina."""

import os
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMenu, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from rc.core import disks
from rc.core.manager import VMManager
from rc.core.vm import DISK_BUSES, VM, safe_name
from rc.dialogs.disk_editor import DiskEditorDialog, NewDiskDialog
from rc.dialogs.library import LibraryDialog
from rc.dialogs.move import run_busy
from rc.ui.widgets import combo

COLUMNS = ("Disco", "Formato", "Tamaño", "Estado", "Bus", "Solo lectura")
BUS_COLUMN, READONLY_COLUMN = 4, 5


class DisksTab(QWidget):
    changed = Signal()

    def __init__(self, vm: VM, manager: VMManager, running: bool, parent=None) -> None:
        super().__init__(parent)
        self.vm, self.manager, self.running = vm, manager, running
        self.rows: list[dict] = [{"path": vm.disk, "bus": vm.disk_bus, "readonly": False}] + \
                                [dict(d) for d in vm.extra_disks]
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self.table.itemSelectionChanged.connect(self._sync)
        self.table.doubleClicked.connect(lambda _i: self.edit())

        add_menu = QMenu(self)
        add_menu.addAction("Archivo de disco existente…", self.add_file)
        add_menu.addAction("Desde la biblioteca…", self.add_library)
        add_menu.addAction("Crear un disco nuevo…", self.add_new)
        self.add_button = QToolButton()
        self.add_button.setText("Añadir")
        self.add_button.setMenu(add_menu)
        self.add_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.remove_button = self._button("Quitar", self.remove)
        self.edit_button = self._button("Editar disco…", self.edit)
        tools = QHBoxLayout()
        for w in (self.add_button, self.remove_button, self.edit_button):
            tools.addWidget(w)
        tools.addStretch()

        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setEnabled(False)
        text = []
        if running:
            text.append("Apaga la máquina para cambiar sus discos. «Editar disco…» solo permite ver el estado.")
        if vm.engine == "protected":
            text.append("Máquina protegida: el bus NVMe no está disponible. Los discos deben estar en la carpeta "
                        "de imágenes de libvirt; si añades uno de otro sitio, KEMU te ofrecerá moverlo al iniciar.")
        self.note.setText("\n".join(text))
        layout = QVBoxLayout(self)
        layout.addWidget(self.table, 1)
        layout.addLayout(tools)
        layout.addWidget(self.note)
        self.fill()

    @staticmethod
    def _button(text: str, slot) -> QPushButton:
        b = QPushButton(text)
        b.clicked.connect(lambda _c=False: slot())
        return b

    # --- Datos ---------------------------------------------------------------

    def fill(self, select: int | None = None) -> None:
        qemu_img = self.manager.settings.qemu_img
        self.table.setRowCount(len(self.rows))
        for index, row in enumerate(self.rows):
            path = row["path"]
            try:
                fmt, size = self.manager.disk_info(path)
            except (OSError, RuntimeError, KeyError, ValueError):
                fmt, size = disks.disk_format(path), 0
            name = Path(path).name + ("  (principal)" if index == 0 else "")
            status = self._status(path)
            for column, value in enumerate((name, fmt, disks.human_size(size) if size else "—", status)):
                item = QTableWidgetItem(value)
                item.setToolTip(path if os.path.exists(path) else f"{path}\n(el archivo no existe)")
                self.table.setItem(index, column, item)
            bus = combo(DISK_BUSES, row["bus"])
            bus.setEnabled(not self.running)
            bus.currentIndexChanged.connect(lambda _i, r=row, b=bus: self._set(r, "bus", b.currentData()))
            self.table.setCellWidget(index, BUS_COLUMN, bus)
            check = QCheckBox()
            check.setChecked(row["readonly"])
            check.setEnabled(not self.running and index > 0)
            check.setToolTip("El disco principal no puede ser de solo lectura." if index == 0 else "")
            check.toggled.connect(lambda on, r=row: self._set(r, "readonly", on))
            holder = QWidget()
            hl = QHBoxLayout(holder)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hl.addWidget(check)
            self.table.setCellWidget(index, READONLY_COLUMN, holder)
        if select is not None and 0 <= select < len(self.rows):
            self.table.selectRow(select)
        self._sync()
        self.changed.emit()

    def _set(self, row: dict, key: str, value) -> None:
        row[key] = value
        self.changed.emit()

    def _status(self, path: str) -> str:
        if self.manager.pool_disk(path):
            return "en el pool"
        if not os.path.exists(path):
            return "faltante"
        return "en uso" if self.manager.disk_user(path) else "listo"

    def _sync(self) -> None:
        row = self.table.currentRow()
        self.add_button.setEnabled(not self.running)
        self.remove_button.setEnabled(not self.running and row > 0)
        self.edit_button.setEnabled(row >= 0)

    def main_bus(self) -> str:
        return self.rows[0]["bus"]

    def extra(self) -> list[dict]:
        return [dict(d) for d in self.rows[1:]]

    # --- Acciones ------------------------------------------------------------

    def _append(self, path: str) -> None:
        if path in [r["path"] for r in self.rows]:
            QMessageBox.information(self, "Discos", "Este disco ya está en la máquina.")
            return
        self.rows.append({"path": path, "bus": "virtio", "readonly": False})
        self.fill(len(self.rows) - 1)

    def add_file(self) -> None:
        start = self.manager.settings.disk_dir
        path, _ = QFileDialog.getOpenFileName(self, "Añadir disco", start, disks.FILE_FILTER)
        if path:
            if disks.is_iso(path):
                QMessageBox.information(self, "Discos", "Los ISO se insertan en la unidad de CD/DVD (pestaña General).")
                return
            self._append(path)

    def add_library(self) -> None:
        dialog = LibraryDialog(self.manager, kind="disk", pick=True, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.selected:
            return
        entry, mode = dialog.selected, dialog.chosen_mode()
        if mode == "direct":
            user = self.manager.disk_user(entry.path)
            if user:
                QMessageBox.warning(self, "Discos", f"La máquina «{user}» está encendida y usa este disco.")
                return
            self._append(entry.path)
            return
        folder = self.manager.root / (self.vm.folder or self.manager.new_folder(self.vm.name))
        result: list[str] = []
        error = run_busy(self, "Preparando el disco…", lambda: result.append(
            self.manager.library.materialize(entry, folder, self.manager.settings.qemu_img, mode)))
        if error:
            QMessageBox.critical(self, "Discos", str(error))
        elif result:
            self._append(result[0])

    def add_new(self) -> None:
        protected = self.vm.engine == "protected"
        folder = (self.manager.libvirt.images_dir() if protected else
                  str(self.manager.root / self.vm.folder) if self.vm.folder else str(self.manager.root))
        dialog = NewDiskDialog(folder, parent=self)
        if protected:
            dialog.folder.setReadOnly(True)  # los discos de máquinas protegidas viven en la carpeta de libvirt
            dialog.folder.setToolTip("Carpeta de imágenes de libvirt: su usuario no puede leer tu carpeta personal.")
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        target, fmt = dialog.target(), dialog.format.currentData()
        gib, prealloc = dialog.size.value(), dialog.prealloc.isChecked()
        if protected:
            created: list[str] = []
            error = run_busy(self, "Creando el disco en la carpeta de libvirt…",
                             lambda: created.append(self.manager.libvirt.create_disk(
                                 safe_name(dialog.name.text().strip()), fmt, gib, prealloc)))
            if not error and created:
                target = created[0]
        else:
            error = run_busy(self, "Creando el disco…",
                             lambda: disks.create_disk(self.manager.settings.qemu_img, target, fmt, gib, prealloc))
        if error:
            QMessageBox.critical(self, "Discos", str(error))
            return
        if dialog.to_library.isChecked():
            try:
                self.manager.library.add(target, mode="link")
            except (OSError, ValueError):
                pass
        self._append(target)

    def remove(self) -> None:
        row = self.table.currentRow()
        if row > 0:
            del self.rows[row]
            self.fill(min(row, len(self.rows) - 1))

    def _context_menu(self, pos) -> None:
        row = self.table.rowAt(pos.y())
        if row < 0:
            return
        self.table.selectRow(row)
        menu = QMenu(self)
        menu.addAction("Editar disco…", self.edit)
        menu.addAction("Convertir o compactar…", self.edit).setEnabled(not self.running)
        clone = menu.addAction("Clonar…", self.clone)
        clone.setEnabled(not self.manager.pool_disk(self.rows[row]["path"]))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def clone(self) -> None:
        row = self.table.currentRow()
        if row < 0:
            return
        src = self.rows[row]["path"]
        user = self.manager.disk_user(src)
        if user:
            QMessageBox.warning(self, "Discos", f"La máquina «{user}» está encendida y usa este disco.")
            return
        source = Path(src)
        suggested = str(source.with_name(f"{source.stem}-copia{source.suffix}"))
        dst, _ = QFileDialog.getSaveFileName(self, "Clonar disco", suggested, disks.FILE_FILTER)
        if not dst:
            return
        error = run_busy(self, "Clonando el disco…",
                         lambda: disks.copy_disk(self.manager.settings.qemu_img, src, dst))
        if error:
            QMessageBox.critical(self, "Discos", str(error))
            return
        QMessageBox.information(self, "Discos", f"Copia creada:\n{dst}\nPuedes añadirla desde «Archivo de disco existente…».")

    def edit(self) -> None:
        row = self.table.currentRow()
        if row >= 0:
            DiskEditorDialog(self.manager, self.rows[row]["path"], self).exec()
            self.fill(row)
