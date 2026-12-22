"""Diálogo de preferencias del gestor."""

from PySide6.QtWidgets import (
    QCheckBox, QDialog, QLabel, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLineEdit,
    QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from rc.core import libvirt_backend
from rc.core.settings import CLOSE_ACTIONS, HOST_KEYS, Settings
from rc.core.vm import AUDIO_BACKENDS
from rc.ui.widgets import combo, spin

DISPLAY_MODES = {"fit": "Escalar (mantener proporción)", "stretch": "Estirar hasta los bordes",
                 "real": "Tamaño real (100 %)"}


def _page(form: QFormLayout) -> QWidget:
    page = QWidget()
    page.setLayout(form)
    return page


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent=None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.new_vm_dir = settings.vm_dir
        self.setWindowTitle("Preferencias")
        self.resize(600, 340)
        s = settings

        self.close_action = combo(CLOSE_ACTIONS, s.close_action)
        self.autostart = QCheckBox("Iniciar la máquina al crearla")
        self.autostart.setChecked(s.open_window_on_start)
        general = QFormLayout()
        general.addRow("Al cerrar KEMU con máquinas encendidas:", self.close_action)
        general.addRow(self.autostart)
        self.host_key = combo({k: v[0] for k, v in HOST_KEYS.items()}, s.host_key)
        self.host_key.setToolTip("Pulsa y suelta esta tecla para liberar el ratón y el teclado de la máquina.\n"
                                 "Con ella pulsada: F = pantalla completa, Supr = Ctrl+Alt+Supr.")
        general.addRow("Tecla host:", self.host_key)

        self.memory = spin(s.default_memory, 128, 1048576, " MB")
        self.cpus = spin(s.default_cpus, 1, 256)
        self.vm_dir = QLineEdit(s.vm_dir)
        vm_browse = QPushButton("Examinar…")
        vm_browse.clicked.connect(lambda _checked=False: self._browse(self.vm_dir))
        vm_folder = QHBoxLayout()
        vm_folder.addWidget(self.vm_dir)
        vm_folder.addWidget(vm_browse)
        self.disk_dir = QLineEdit(s.disk_dir)
        browse = QPushButton("Examinar…")
        browse.clicked.connect(lambda _checked=False: self._browse(self.disk_dir))
        folder = QHBoxLayout()
        folder.addWidget(self.disk_dir)
        folder.addWidget(browse)
        machines = QFormLayout()
        machines.addRow("Memoria RAM por defecto:", self.memory)
        machines.addRow("CPUs por defecto:", self.cpus)
        machines.addRow("Carpeta de máquinas virtuales:", vm_folder)
        machines.addRow("Carpeta para elegir ISOs y discos:", folder)

        self.display_mode = combo(DISPLAY_MODES, s.display_mode)
        self.auto_resize = QCheckBox("Ajustar la resolución del invitado a la ventana")
        self.auto_resize.setChecked(s.auto_resize)
        display = QFormLayout()
        display.addRow("Escalado de pantalla:", self.display_mode)
        display.addRow(self.auto_resize)

        self.audio = combo(AUDIO_BACKENDS, s.audio_backend)
        self.kvm = QCheckBox("Usar aceleración KVM si está disponible")
        self.kvm.setChecked(s.use_kvm)
        self.qemu_bin = QLineEdit(s.qemu_bin)
        self.qemu_img = QLineEdit(s.qemu_img)
        advanced = QFormLayout()
        advanced.addRow("Salida de audio:", self.audio)
        advanced.addRow(self.kvm)
        advanced.addRow("Ejecutable de QEMU:", self.qemu_bin)
        advanced.addRow("Ejecutable de qemu-img:", self.qemu_img)

        self.library_dir = QLineEdit(s.library_dir)
        lib_browse = QPushButton("Examinar…")
        lib_browse.clicked.connect(lambda _checked=False: self._browse(self.library_dir))
        lib_folder = QHBoxLayout()
        lib_folder.addWidget(self.library_dir)
        lib_folder.addWidget(lib_browse)
        self.libvirt_uri = QLineEdit(s.libvirt_uri)
        self.polkit_agent = QLineEdit(s.polkit_agent)
        self.polkit_agent.setToolTip("Opcional: proceso que KEMU comprobará para mostrar una sugerencia. "
                                     "La autorización usa el agente Polkit activo del escritorio; "
                                     "agent-yelena no es obligatorio.")
        status = QLabel()
        status.setWordWrap(True)
        status.setText(("Módulo de libvirt: disponible." if libvirt_backend.available()
                        else "Módulo de libvirt: NO disponible (instala python3-libvirt).")
                       + "\nPolkit usa el agente de autenticación activo de tu escritorio; "
                       "cualquier agente estándar es válido.")
        protected = QFormLayout()
        protected.addRow("Conexión de libvirt:", self.libvirt_uri)
        protected.addRow("Proceso para mostrar aviso (opcional):", self.polkit_agent)
        protected.addRow(status)
        protected.addRow("Carpeta de la biblioteca de imágenes:", lib_folder)

        tabs = QTabWidget()
        for text, form in (("General", general), ("Máquinas", machines),
                           ("Pantalla", display), ("Protegidas y biblioteca", protected), ("Avanzado", advanced)):
            tabs.addTab(_page(form), text)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        layout.addWidget(buttons)

    def _browse(self, edit: QLineEdit) -> None:
        path = QFileDialog.getExistingDirectory(self, "Seleccionar carpeta", edit.text())
        if path:
            edit.setText(path)

    def accept(self) -> None:
        s = self.settings
        s.close_action = self.close_action.currentData()
        s.open_window_on_start = self.autostart.isChecked()
        s.host_key = self.host_key.currentData()
        s.default_memory = self.memory.value()
        s.default_cpus = self.cpus.value()
        s.disk_dir = self.disk_dir.text().strip() or s.disk_dir
        self.new_vm_dir = self.vm_dir.text().strip() or s.vm_dir
        s.display_mode = self.display_mode.currentData()
        s.auto_resize = self.auto_resize.isChecked()
        s.audio_backend = self.audio.currentData()
        s.use_kvm = self.kvm.isChecked()
        s.qemu_bin = self.qemu_bin.text().strip() or s.qemu_bin
        s.qemu_img = self.qemu_img.text().strip() or s.qemu_img
        s.libvirt_uri = self.libvirt_uri.text().strip() or s.libvirt_uri
        s.polkit_agent = self.polkit_agent.text().strip() or s.polkit_agent
        s.library_dir = self.library_dir.text().strip() or s.library_dir
        s.save()
        super().accept()
