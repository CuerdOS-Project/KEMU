"""Archivos de una máquina que faltan: detección y reparación."""

from pathlib import Path

from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QVBoxLayout,
)

from rc.core.vm import VM


def referenced(vm: VM) -> list[str]:
    paths: list[str] = []
    for path in (*vm.disks, vm.iso, vm.share_dir):
        if path and path not in paths:
            paths.append(path)
    return paths


def missing(vm: VM) -> list[str]:
    return [p for p in referenced(vm) if not Path(p).exists()]


def replace(vm: VM, old: str, new: str) -> None:
    if vm.disk == old:
        vm.disk = new
    vm.extra_disks = [{**d, "path": new if d["path"] == old else d["path"]} for d in vm.extra_disks]
    if vm.iso == old:
        vm.iso = new
    if vm.share_dir == old:
        vm.share_dir = new


def search(folder: Path, name: str) -> Path | None:
    """Busca `name` en la carpeta y, un nivel más abajo, en sus subcarpetas."""
    direct = folder / name
    if direct.exists():
        return direct
    try:
        for sub in sorted(p for p in folder.iterdir() if p.is_dir()):
            if (sub / name).exists():
                return sub / name
    except OSError:
        pass
    return None


class RelocateDialog(QDialog):
    def __init__(self, vm: VM, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Archivos no encontrados - {vm.name}")
        self.resize(620, 340)
        self.vm = VM.from_dict(vm.to_dict())
        self.entries: list[tuple[str, QListWidgetItem]] = []
        self.current: dict[str, str] = {}

        intro = QLabel("Estos archivos ya no están donde la máquina los espera. "
                       "Indica qué pasó con ellos.")
        intro.setWordWrap(True)
        self.list = QListWidget()
        for path in missing(vm):
            item = QListWidgetItem()
            self.list.addItem(item)
            self.entries.append((path, item))
            self.current[path] = path
            self._show(path)
        self.list.setCurrentRow(0)
        self.status = QLabel()
        self.status.setWordWrap(True)

        folder = QPushButton("Cambió la carpeta…")
        folder.setToolTip("Elige la carpeta donde están ahora; se buscan por su nombre.")
        folder.clicked.connect(self.folder_changed)
        renamed = QPushButton("Cambió el nombre…")
        renamed.setToolTip("Elige el archivo seleccionado de la lista con su nombre nuevo.")
        renamed.clicked.connect(self.file_renamed)
        row = QHBoxLayout()
        row.addWidget(folder)
        row.addWidget(renamed)
        row.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        for widget in (intro, self.list):
            layout.addWidget(widget)
        layout.addLayout(row)
        layout.addWidget(self.status)
        layout.addWidget(buttons)

    def _show(self, original: str) -> None:
        now = self.current[original]
        item = dict(self.entries)[original]
        item.setText(f"Encontrado: {now}" if Path(now).exists() else f"Falta: {now}")

    def _apply(self, original: str, new: str) -> None:
        replace(self.vm, self.current[original], new)
        self.current[original] = new
        self._show(original)

    def _unresolved(self) -> list[str]:
        return [o for o, _item in self.entries if not Path(self.current[o]).exists()]

    def folder_changed(self) -> None:
        start = str(Path(self.current[self.entries[0][0]]).parent)
        chosen = QFileDialog.getExistingDirectory(self, "Carpeta donde están ahora", start)
        if not chosen:
            return
        for original in self._unresolved():
            found = search(Path(chosen), Path(original).name)
            if found:
                self._apply(original, str(found))
        left = len(self._unresolved())
        self.status.setText("Se encontraron todos los archivos." if not left
                            else f"Siguen sin aparecer {left} archivo(s) en esa carpeta.")

    def file_renamed(self) -> None:
        row = self.list.currentRow()
        if row < 0:
            return
        original = self.entries[row][0]
        old = Path(self.current[original])
        start = str(old.parent if old.parent.exists() else Path.home())
        if old.suffix or not original:
            chosen, _filter = QFileDialog.getOpenFileName(self, f"Nuevo nombre de {old.name}", start)
        else:
            chosen = QFileDialog.getExistingDirectory(self, f"Nuevo nombre de {old.name}", start)
        if chosen:
            self._apply(original, chosen)
            self.status.setText("")
