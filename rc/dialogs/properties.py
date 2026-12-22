"""Propiedades de una máquina, como en Boxes: pocas opciones y claras."""

import math
import os
import shutil

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame,
    QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox,
    QPushButton, QScrollArea, QStackedWidget, QTabWidget, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from rc.core import libvirt_backend
from rc.core.manager import VMManager
from rc.dialogs.disks_tab import DisksTab
from rc.dialogs.library import LibraryDialog
from rc.dialogs.network_ui import NetworkTab
from rc.core.usb import list_usb
from rc.dialogs.usb_access import ask_usb_access
from rc.core.disks import human_size
from rc.core.vm import ENGINES, FIRMWARES, OS_TYPES, SHARE_MODES, VM, has_uefi
from rc.ui.widgets import Card, ResourcePicker, combo, os_combo, spin

ERRORS = (OSError, RuntimeError, ValueError)
MEMORY_PRESETS = (2048, 4096, 8192)
SHUTDOWN_HINT = "Requiere la máquina apagada."
INSTANT_HINT = "Se aplica al momento, sin esperar a Aceptar."


def free_memory_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def button(text: str, slot) -> QPushButton:
    b = QPushButton(text)
    b.clicked.connect(lambda _checked=False: slot())
    return b


class PropertiesDialog(QDialog):
    def __init__(self, name: str, manager: VMManager, parent=None) -> None:
        super().__init__(parent)
        self.name = name
        self.manager = manager
        self.vm = manager.vms[name]
        self.running = manager.status(name) != "detenida"
        self.setWindowTitle(f"Propiedades de {name}")
        self.resize(620, 460)
        tabs = QTabWidget()
        self.tabs = tabs

        general = self._form(tabs, "General")
        self.name_edit = QLineEdit(name)
        self.name_edit.setEnabled(not self.running)
        general.addRow("Nombre:", self.name_edit)
        self.guest_os = os_combo(OS_TYPES, self.vm.guest_os)
        general.addRow("Sistema:", self.guest_os)
        self.engine = combo(ENGINES, self.vm.engine)
        self.engine.setEnabled(not self.running)
        self.engine.setToolTip("Clásica: QEMU como tu usuario, con todas las opciones.\n"
                               "Protegida: libvirt del sistema; iniciar y editar la definición requiere "
                               "autorización de Polkit en esta sesión.")
        self.adopt_button = button("Instalar credenciales…", self.adopt_manifest)
        self.adopt_button.setToolTip("Guarda la huella fuera de la carpeta de la VM y requiere confirmación.")
        engine_row = QHBoxLayout()
        engine_row.addWidget(self.engine, 1)
        engine_row.addWidget(self.adopt_button)
        general.addRow("Tipo de máquina:", engine_row)
        self.engine_note = QLabel()
        self.engine_note.setWordWrap(True)
        self.engine_note.setEnabled(False)
        general.addRow("", self.engine_note)
        self.iso_edit = QLineEdit()
        self.iso_edit.setReadOnly(True)
        self.iso_edit.setPlaceholderText("Sin imagen")
        general.addRow("Imagen de disco:", self.iso_edit)
        row = QHBoxLayout()
        self.cd_toggle = button("", self.toggle_cd)
        self.cd_change = button("Cambiar…", self.insert_cd)
        self.cd_library = button("Biblioteca…", self.insert_cd_library)
        for widget in (self.cd_toggle, self.cd_change, self.cd_library):
            widget.setToolTip(INSTANT_HINT)
            row.addWidget(widget)
        row.addStretch()
        general.addRow("", row)
        self.cd_status = QLabel()
        self.cd_status.setWordWrap(True)
        self.cd_status.setEnabled(False)
        general.addRow("", self.cd_status)
        self._sync_cd()

        resources = self._page(tabs, "Recursos")
        host_mb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 1048576
        host_cpus = os.cpu_count() or 1
        self.memory = ResourcePicker(self.vm.memory, 128, max(host_mb, self.vm.memory), host_mb, " MB", 128)
        self.cpus = ResourcePicker(self.vm.cpus, 1, max(host_cpus, self.vm.cpus), host_cpus, "")
        self.memory.valueChanged.connect(lambda v: self._advise(self.memory, v, host_mb, free_memory_mb(), "MB"))
        self.cpus.valueChanged.connect(lambda v: self._advise(self.cpus, v, host_cpus, None, "núcleos"))
        presets = QHBoxLayout()
        self.preset_buttons = []
        for mb in MEMORY_PRESETS:
            presets.addWidget(self._preset(f"{mb // 1024} GB", lambda mb=mb: mb))
        presets.addWidget(self._preset("x2", lambda: self.memory.value() * 2))
        presets.addStretch()
        free = free_memory_mb()
        memory_card = Card("memory-chip", "Memoria",
                           f"Equipo: {host_mb} MB. Libre ahora: {free} MB. Recomendado: hasta {host_mb // 2} MB.")
        memory_card.body.addWidget(self.memory)
        memory_card.body.addLayout(presets)
        cpu_card = Card("cpu", "Procesadores",
                        f"Equipo: {host_cpus} núcleos. Recomendado: hasta {max(1, host_cpus // 2)}.")
        cpu_card.body.addWidget(self.cpus)
        resources.addWidget(memory_card)
        resources.addWidget(cpu_card)
        system = QFormLayout()
        resources.addLayout(system)
        resources.addStretch(1)
        self._advise(self.memory, self.memory.value(), host_mb, free, "MB")
        self._advise(self.cpus, self.cpus.value(), host_cpus, None, "núcleos")
        self.firmware = combo(FIRMWARES, self.vm.firmware)
        self.firmware.setEnabled(not self.running)
        self.firmware.setToolTip("Cambiarlo en un sistema ya instalado suele impedir que arranque. " + SHUTDOWN_HINT)
        system.addRow("Firmware:", self.firmware)
        self.firmware.model().item(self.firmware.findData("uefi")).setEnabled(has_uefi())
        if not has_uefi():
            system.addRow(QLabel("No se encontró el firmware UEFI (OVMF_CODE y OVMF_VARS)."))
        self.firmware_note = QLabel("Al cambiar el firmware de una máquina ya instalada hay que reinstalar "
                                    "o reconfigurar el arranque dentro del sistema.")
        self.firmware_note.setWordWrap(True)
        self.firmware_note.setEnabled(False)
        self.firmware_note.hide()
        self.firmware.currentIndexChanged.connect(
            lambda _i: self.firmware_note.setVisible(self.firmware.currentData() != self.vm.firmware))
        system.addRow("", self.firmware_note)
        self.disk_gib = 0
        self.disk_size = spin(1, 1, 65536, " GiB")
        system.addRow("Ampliar disco principal:", self.disk_size)
        self.disk_note = QLabel("Solo amplía el disco principal; no se puede reducir. "
                                "Los demás discos se gestionan en la pestaña Discos.")
        self.disk_note.setWordWrap(True)
        self.disk_note.setEnabled(False)
        system.addRow("", self.disk_note)
        self.load_disk()
        for widget in (self.memory, self.cpus):
            widget.setEnabled(not self.running)
            widget.setToolTip(SHUTDOWN_HINT)
        for widget in self.preset_buttons:
            widget.setEnabled(not self.running)
        if self.running:
            system.addRow(QLabel("Apaga la máquina para cambiar estos valores."))

        self.disks_tab = DisksTab(self.vm, manager, self.running)
        tabs.addTab(self.disks_tab, "Discos")

        devices = self._page(tabs, "Dispositivos")
        self.accel3d = QCheckBox()
        self.accel3d.setChecked(self.vm.accel3d)
        self.sound = QCheckBox()
        self.sound.setChecked(self.vm.sound)
        self.microphone = QCheckBox()
        self.microphone.setChecked(self.vm.microphone)
        self.sound.toggled.connect(lambda on: self.microphone.setEnabled(on and not self.running))
        self.clipboard = QCheckBox()
        self.clipboard.setChecked(self.vm.clipboard)
        for card in (Card("graphics-3d", "Aceleración 3D", "Gráficos más fluidos. Impide las instantáneas en caliente.",
                          self.accel3d),
                     Card("audio-volume-high", "Sonido", "El audio del invitado sale por el anfitrión.", self.sound),
                     Card("audio-input-microphone", "Micrófono",
                          "Los auriculares Bluetooth bajarán de calidad.", self.microphone),
                     Card("edit-paste", "Portapapeles compartido",
                          "Copia y pega entre anfitrión e invitado. Impide las instantáneas en caliente.",
                          self.clipboard)):
            devices.addWidget(card)
        devices.addWidget(self._share_card())
        for widget in (self.accel3d, self.sound, self.clipboard):
            widget.setEnabled(not self.running)
            widget.setToolTip(SHUTDOWN_HINT)
        self.microphone.setEnabled(self.vm.sound and not self.running)
        self._add_usb(devices)
        devices.addStretch(1)
        self.engine.currentIndexChanged.connect(lambda _i: self._sync_engine())
        self._sync_engine()

        self.network = NetworkTab(self.vm, manager)
        self.network.setEnabled(not self.running)
        net_page = QWidget()
        net_layout = QVBoxLayout(net_page)
        net_layout.addWidget(self.network)
        if self.running:
            net_layout.addWidget(QLabel("Apaga la máquina para cambiar la red."))
        tabs.addTab(net_page, "Red")

        tabs.addTab(self._snapshots_page(), "Instantáneas")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.pending = QLabel()
        self.pending.setEnabled(False)
        footer = QHBoxLayout()
        footer.addWidget(self.pending, 1)
        footer.addWidget(buttons)
        outer = QVBoxLayout(self)
        outer.addWidget(tabs)
        outer.addLayout(footer)

        QShortcut(QKeySequence("Ctrl+Tab"), self, activated=lambda: self._step_tab(1))
        QShortcut(QKeySequence("Ctrl+Shift+Tab"), self, activated=lambda: self._step_tab(-1))
        self._baseline = self.result_vm().to_dict()
        self._watch()
        self._refresh_pending()

    def _step_tab(self, direction: int) -> None:
        self.tabs.setCurrentIndex((self.tabs.currentIndex() + direction) % self.tabs.count())

    def _watch(self) -> None:
        for signal in (self.name_edit.textChanged, self.guest_os.currentIndexChanged, self.engine.currentIndexChanged,
                       self.memory.valueChanged, self.cpus.valueChanged, self.firmware.currentIndexChanged,
                       self.disk_size.valueChanged, self.sound.toggled, self.microphone.toggled,
                       self.clipboard.toggled, self.accel3d.toggled, self.share_edit.textChanged,
                       self.share_mode.currentIndexChanged, self.share_enabled.toggled,
                       self.disks_tab.changed, self.tabs.currentChanged):
            signal.connect(lambda *_a: self._refresh_pending())

    def _refresh_pending(self) -> None:
        try:
            changed = self.result_vm().to_dict() != self._baseline or (
                self.disk_size.isEnabled() and self.disk_size.value() > self.disk_gib)
        except ERRORS:
            changed = True
        self.pending.setText("Cambios pendientes: se guardan con Aceptar" if changed else "")

    @staticmethod
    def _advise(picker: ResourcePicker, value: int, host: int, free: int | None, unit: str) -> None:
        if free is not None and value > free:
            picker.set_note(f"Ahora mismo solo hay {free} {unit} libres: la máquina podría no iniciar o ir muy lenta.",
                            "bad")
        elif value > max(1, int(host * 0.75)):
            picker.set_note(f"Supera lo recomendado ({max(1, int(host * 0.75))} {unit}): el anfitrión podría quedarse sin recursos.",
                            "bad")
        elif value > host * 0.5:
            picker.set_note(f"Uso alto: queda poco para el anfitrión (lo recomendado es hasta {max(1, host // 2)} {unit}).",
                            "warn")
        else:
            picker.set_note("Dentro de lo recomendado.", "ok")

    def _preset(self, text: str, value) -> QPushButton:
        b = button(text, lambda: self.memory.setValue(min(value(), self.memory.maximum())))
        b.setToolTip(SHUTDOWN_HINT)
        self.preset_buttons.append(b)
        return b

    def _snapshots_page(self) -> QWidget:
        self.snapshot_stack = QStackedWidget()
        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.addStretch(1)
        self.snapshot_empty = QLabel("Aún no hay instantáneas")
        self.snapshot_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.snapshot_empty.setEnabled(False)
        empty_layout.addWidget(self.snapshot_empty)
        self.snapshot_first = button("Crear…", self.create_snapshot)
        self.snapshot_first.setToolTip(INSTANT_HINT)
        empty_layout.addWidget(self.snapshot_first, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addStretch(1)

        filled = QWidget()
        layout = QVBoxLayout(filled)
        self.snapshot_list = QTreeWidget()
        self.snapshot_list.setHeaderLabels(("Nombre", "Fecha", "Estado de RAM"))
        self.snapshot_list.setRootIsDecorated(False)
        header = self.snapshot_list.header()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.snapshot_list.itemSelectionChanged.connect(self._sync_snapshots)
        layout.addWidget(self.snapshot_list)
        row = QHBoxLayout()
        self.snapshot_buttons = {}
        for key, text, slot in (("create", "Crear…", self.create_snapshot), ("apply", "Restaurar", self.restore_snapshot),
                                ("delete", "Borrar", self.delete_snapshot)):
            self.snapshot_buttons[key] = button(text, slot)
            self.snapshot_buttons[key].setToolTip(INSTANT_HINT)
            row.addWidget(self.snapshot_buttons[key])
        row.addStretch()
        layout.addLayout(row)
        self.snapshot_stack.addWidget(empty)
        self.snapshot_stack.addWidget(filled)
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.addWidget(self.snapshot_stack)
        note = QLabel("Las instantáneas se aplican al momento.")
        note.setEnabled(False)
        outer.addWidget(note)
        self.reload_snapshots()
        return page

    def _sync_snapshots(self) -> None:
        selected = self._selected() is not None
        self.snapshot_buttons["apply"].setEnabled(selected)
        self.snapshot_buttons["delete"].setEnabled(selected)

    def _sync_engine(self) -> None:
        """Sonido, portapapeles y 3D también están en la rama protegida (audio, qemu-vdagent, egl-headless)."""
        protected = self.engine.currentData() == "protected"
        for widget in (self.sound, self.clipboard, self.accel3d):
            widget.setEnabled(not self.running)
        self.microphone.setEnabled(self.sound.isChecked() and not self.running)
        if protected:
            lines = ["Se pedirá la contraseña de administrador al guardar cambios y al gestionar la máquina."]
            if not libvirt_backend.available():
                lines.append("⚠ Falta python3-libvirt; no se usará qemu:///session como respaldo.")
            if self.vm.engine != "protected" and self.vm.firmware == "uefi":
                lines.append("⚠ Al cambiar de tipo, las variables UEFI de la máquina empiezan desde cero.")
            self.engine_note.setText("\n".join(lines))
        else:
            self.engine_note.setText("")
        self.adopt_button.setVisible(protected and self.vm.engine == "protected")
        smb = self.share_mode.findData("smb")
        self.share_mode.model().item(smb).setEnabled(not protected)
        if protected and self.share_mode.currentData() == "smb":
            self.share_mode.setCurrentIndex(self.share_mode.findData("9p"))
        self._sync_share()

    def adopt_manifest(self) -> None:
        answer = QMessageBox.question(
            self, "Instalar credenciales",
            "Se reemplazará la huella externa por el manifiesto actual. "
            "Hazlo solo si verificaste que la configuración y el disco son los correctos. ¿Continuar?",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.manager.adopt(self.name)
            self._sync_engine()

    def _page(self, tabs: QTabWidget, title: str) -> QVBoxLayout:
        page = QWidget()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(page)
        tabs.addTab(scroll, title)
        return QVBoxLayout(page)

    def _form(self, tabs: QTabWidget, title: str) -> QFormLayout:
        form = QFormLayout()
        self._page(tabs, title).addLayout(form)
        return form

    def load_disk(self) -> None:
        try:
            _fmt, size = self.manager.disk_info(self.vm.disk)
        except (*ERRORS, KeyError):
            self.disk_size.setEnabled(False)
            self.disk_size.setSpecialValueText("No se pudo leer")
            self.disk_note.hide()
            return
        self.disk_gib = math.ceil(size / 1024 ** 3)
        self.disk_size.setRange(self.disk_gib, 65536)
        self.disk_size.setValue(self.disk_gib)
        self.disk_size.setEnabled(not self.running)
        self.disk_size.setToolTip("Solo se puede aumentar. Después, extiende la partición dentro del sistema. "
                                  + SHUTDOWN_HINT)

    # --- CD y USB se aplican al momento --------------------------------------

    def toggle_cd(self) -> None:
        if self.vm.iso:
            self.eject_cd()
        else:
            self.insert_cd()

    def _sync_cd(self) -> None:
        inserted = bool(self.vm.iso)
        self.iso_edit.setText(Path(self.vm.iso).name)
        self.iso_edit.setToolTip(self.vm.iso)
        self.cd_toggle.setText("Expulsar" if inserted else "Insertar…")
        self.cd_change.setVisible(inserted)
        self.cd_library.setVisible(not inserted)
        self.cd_status.setText("Unidad de CD/DVD de solo lectura; la máquina arranca desde ella antes que del disco. "
                               "Se mantiene insertada al reiniciar. " + INSTANT_HINT if inserted
                               else "Unidad de CD/DVD vacía. " + INSTANT_HINT)

    def insert_cd(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Insertar imagen de disco", "",
                                              "Imágenes de disco (*.iso);;Todos (*)")
        if path:
            self._set_cd(path)

    def insert_cd_library(self) -> None:
        dialog = LibraryDialog(self.manager, kind="iso", pick=True, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected:
            self._set_cd(dialog.selected.path)

    def eject_cd(self) -> None:
        self._set_cd("")

    def _set_cd(self, path: str) -> None:
        try:
            if self.running and path:
                self.manager.command(self.name, "blockdev-change-medium", {"id": "cdrom0", "filename": path})
            elif self.running:
                self.manager.command(self.name, "eject", {"id": "cdrom0", "force": True})
        except ERRORS as e:
            QMessageBox.critical(self, "Imagen de disco", str(e))
            return
        self.vm.iso = path
        self._sync_cd()
        self.manager.save()

    def _add_usb(self, page: QVBoxLayout) -> None:
        devices = list_usb()
        page.addWidget(QLabel("<b>Dispositivos USB</b>" if devices else "No se detectan dispositivos USB."))
        attached = self.manager.usb_attached(self.name) if self.running else set()
        protected = self.manager.protected(self.name)
        for device in devices:
            check = QCheckBox()
            connected = device.qemu_id in attached
            check.setChecked(connected)
            usable = self.running  # si falta permiso, se pide al marcarlo (pkexec)
            check.setEnabled(usable)
            check.clicked.connect(lambda on, d=device, c=check: self._toggle_usb(d, c, on))
            if not self.running:
                state = "Inicia la máquina para conectarlo."
            elif connected:
                state = "Conectado a la máquina."
            elif usable and (protected or device.accessible()):
                state = "Disponible."
            else:
                state = f"Disponible (se pedirá autorización para abrir {device.node})."
            page.addWidget(Card("drive-removable-media-usb", device.label, state, check))

    def _toggle_usb(self, device, check: QCheckBox, on: bool) -> None:
        try:
            # Protegidas: lo abre libvirt. Clásicas: tu usuario necesita permiso sobre ese USB (QEMU no es root).
            if on and not self.manager.protected(self.name) and not ask_usb_access(self, device):
                check.setChecked(False)
                return
            (self.manager.usb_attach if on else self.manager.usb_detach)(self.name, device)
        except ERRORS as e:
            check.setChecked(not on)
            QMessageBox.warning(self, "USB", str(e))

    def _share_card(self) -> Card:
        self.share_enabled = QCheckBox()
        self.share_enabled.setChecked(self.vm.share_enabled)
        self.share_enabled.setEnabled(not self.running)
        self.share_enabled.setToolTip(SHUTDOWN_HINT)
        card = Card("folder-share", "Carpeta compartida", "Intercambia archivos con el invitado.", self.share_enabled)
        self.share_edit = QLineEdit(self.vm.share_dir)
        self.share_edit.setPlaceholderText("Ninguna")
        self.share_button = button("Elegir…", self.choose_share)
        self.share_open = button("Abrir", self.open_share)
        row = QHBoxLayout()
        for widget in (self.share_edit, self.share_button, self.share_open):
            row.addWidget(widget)
        row.setStretch(0, 1)
        self.share_mode = combo(SHARE_MODES, self.vm.share_mode)
        mode_row = QFormLayout()
        mode_row.addRow("Tipo:", self.share_mode)
        self.share_guide = QLabel()
        self.share_guide.setWordWrap(True)
        self.share_guide.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.share_copy = button("Copiar", self.copy_share_command)
        guide_row = QHBoxLayout()
        guide_row.addWidget(self.share_guide, 1)
        guide_row.addWidget(self.share_copy, 0, Qt.AlignmentFlag.AlignTop)
        card.body.addLayout(row)
        card.body.addLayout(mode_row)
        card.body.addLayout(guide_row)
        for widget in (self.share_edit, self.share_button, self.share_mode):
            widget.setEnabled(not self.running)
            widget.setToolTip(SHUTDOWN_HINT)
        self.share_edit.textChanged.connect(self._sync_share)
        self.share_mode.currentIndexChanged.connect(self._sync_share)
        self.share_enabled.toggled.connect(self._sync_share)
        self._sync_share()
        return card

    def _share_instructions(self) -> tuple[str, str]:
        """(texto para mostrar, comando para copiar) según el tipo y la rama de la máquina."""
        if not self.share_edit.text().strip() or not self.share_enabled.isChecked():
            return "", ""
        if self.share_mode.currentData() == "smb":
            command = r"\\10.0.2.4\qemu"
            text = (f"En Windows abre {command} en el Explorador. En Linux: "
                    "mount -t cifs //10.0.2.4/qemu /mnt/compartida -o guest\nNecesita un adaptador en modo NAT.")
            if not shutil.which("smbd") and not Path("/usr/sbin/smbd").exists():
                text += "\nFalta Samba (smbd) en el anfitrión: instálalo para usar este tipo."
            return text, command
        if self.engine.currentData() == "protected":
            command = "sudo mkdir -p /mnt/compartida && sudo mount -t virtiofs kemu /mnt/compartida"
        else:
            command = ("sudo mkdir -p /mnt/compartida && sudo modprobe 9pnet_virtio && "
                       "sudo mount -t 9p -o trans=virtio,version=9p2000.L kemu /mnt/compartida")
        return f"En el invitado Linux, ejecuta:\n{command}\nSi falla, mira el motivo con: dmesg | tail", command

    def copy_share_command(self) -> None:
        QApplication.clipboard().setText(self._share_instructions()[1])

    def _sync_share(self) -> None:
        text, command = self._share_instructions()
        self.share_guide.setText(text)
        self.share_guide.setVisible(bool(text))
        self.share_copy.setVisible(bool(command))
        self.share_open.setEnabled(Path(self.share_edit.text().strip()).is_dir())

    def open_share(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.share_edit.text().strip()))

    def choose_share(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Carpeta compartida", self.share_edit.text())
        if path:
            self.share_edit.setText(path)

    # --- Instantáneas --------------------------------------------------------

    def reload_snapshots(self) -> None:
        self.snapshot_list.clear()
        try:
            entries = self.manager.snapshots(self.name)
        except ERRORS:
            self.snapshot_empty.setText("No disponibles para este disco")
            self.snapshot_first.hide()
            self.snapshot_stack.setCurrentIndex(0)
            return
        self.snapshot_empty.setText("Aún no hay instantáneas")
        self.snapshot_first.show()
        for tag, date, ram in entries:
            item = QTreeWidgetItem((tag, date, f"Sí ({human_size(ram)})" if ram else "No"))
            item.setData(0, Qt.ItemDataRole.UserRole, tag)
            self.snapshot_list.addTopLevelItem(item)
        self.snapshot_stack.setCurrentIndex(1 if entries else 0)
        self._sync_snapshots()

    def _snapshot(self, action: str, tag: str) -> None:
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        error = ""
        try:
            self.manager.snapshot(self.name, action, tag)
        except ERRORS as e:
            error = str(e)
        finally:
            QApplication.restoreOverrideCursor()
        if error:
            QMessageBox.critical(self, "Instantáneas", error)
        self.reload_snapshots()

    def _selected(self) -> str | None:
        item = self.snapshot_list.currentItem()
        return item.data(0, Qt.ItemDataRole.UserRole) if item and item.isSelected() else None

    def _confirm(self, text: str) -> bool:
        return QMessageBox.question(self, "Instantáneas", text) == QMessageBox.StandardButton.Yes

    def create_snapshot(self) -> None:
        tag, ok = QInputDialog.getText(self, "Nueva instantánea", "Nombre:")
        if ok and tag.strip():
            self._snapshot("create", tag.strip().replace(" ", "_"))

    def restore_snapshot(self) -> None:
        tag = self._selected()
        if tag and self._confirm(f"¿Volver a «{tag}»? Se pierden los cambios posteriores."):
            self._snapshot("apply", tag)

    def delete_snapshot(self) -> None:
        tag = self._selected()
        if tag and self._confirm(f"¿Borrar «{tag}»?"):
            self._snapshot("delete", tag)

    # --- Resultado -----------------------------------------------------------

    def accept(self) -> None:
        name = self.name_edit.text().strip()
        if not name or (name != self.name and name in self.manager.vms):
            QMessageBox.warning(self, "Nombre", "Escribe un nombre que no esté en uso.")
            return
        problem = self.network.error() if not self.running else ""
        if problem:
            QMessageBox.warning(self, "Red", problem)
            return
        if self.engine.currentData() == "protected" and not self.running:
            if not libvirt_backend.available():
                QMessageBox.warning(self, "Máquina protegida",
                                    "Hace falta el módulo de Python de libvirt (paquete python3-libvirt).")
                return
            issues = libvirt_backend.blocking_problems(self.result_vm())
            if issues:
                QMessageBox.warning(self, "Máquina protegida",
                                    "Estas opciones no se pueden usar en una máquina protegida:\n\n• "
                                    + "\n• ".join(issues))
                return
            try:
                # Polkit authenticates through the active desktop agent. Acquire the
                # write connection before any local disk mutation in this dialog.
                self.manager.libvirt.write_conn()
            except ERRORS as e:
                QMessageBox.warning(self, "Autorización Polkit", str(e))
                return
        gib = self.disk_size.value()
        if self.disk_size.isEnabled() and gib > self.disk_gib:
            try:
                self.manager.grow_disk(self.name, self.vm.disk, gib)
            except ERRORS as e:
                QMessageBox.critical(self, "Almacenamiento", str(e))
                self.load_disk()
                return
        super().accept()

    def result_vm(self) -> VM:
        """Conserva los campos que no se muestran (red, video, firmware…)."""
        data = self.vm.to_dict()
        data.update(name=self.name_edit.text().strip(), guest_os=self.guest_os.currentData())
        if not self.running:
            data.update(engine=self.engine.currentData(), disk_bus=self.disks_tab.main_bus(),
                        extra_disks=self.disks_tab.extra(), memory=self.memory.value(), cpus=self.cpus.value(), sound=self.sound.isChecked(), microphone=self.microphone.isChecked(),
                        clipboard=self.clipboard.isChecked(), accel3d=self.accel3d.isChecked(),
                        firmware=self.firmware.currentData(), share_dir=self.share_edit.text().strip(),
                        share_mode=self.share_mode.currentData(), share_enabled=self.share_enabled.isChecked(),
                        adapters=self.network.adapters())
        return VM.from_dict(data)
