"""Asistente para crear máquinas virtuales, por páginas y con valores recomendados."""

import os
import shutil
import subprocess
from pathlib import Path

from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QRadioButton, QSizePolicy, QVBoxLayout, QWidget, QWizard, QWizardPage,
)

from rc.core import disks as disk_tools, libvirt_backend
from rc.core.library import USE_MODES, LibraryEntry
from rc.dialogs.library import LibraryDialog
from rc.dialogs.move import run_busy
from rc.ui.icons import pixmap
from rc.core.manager import VMManager
from rc.core.settings import Settings
from rc.core.vm import ENGINES, OS_TYPES, VM, guess_os, has_uefi, safe_name
from rc.ui.widgets import SliderSpin, combo, os_combo

DISK_IMAGES = "Discos (*.qcow2 *.img *.raw *.vmdk);;Todos (*)"
RECOMMENDED_MEMORY = {"windows": 4096, "macos": 4096, "linux": 2048, "freebsd": 2048,
                      "openindiana": 2048, "openbsd": 1024, "netbsd": 1024, "haiku": 1024}
RECOMMENDED_DISK = {"windows": 50, "macos": 50, "linux": 25, "freebsd": 20, "openbsd": 16,
                    "netbsd": 16, "haiku": 16, "openindiana": 25}
NEEDS_LEGACY_DEVICES = ("windows", "macos", "haiku")
NETWORKS = {"nat": "NAT (salida a internet)", "none": "Sin red"}
GOOD, WARN, BAD = "#2e9d4f", "#d9822b", "#d64545"


def host_memory_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return 8192


def colored(label: QLabel, text: str, color: str) -> None:
    label.setText(text)
    label.setStyleSheet(f"color: {color};")


class EnginePage(QWizardPage):
    """Las dos ramas: máquina clásica (QEMU directo) o protegida (libvirt + polkit)."""

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.setTitle("Tipo de máquina")
        self.setSubTitle("Elige cómo se ejecutará. Se puede cambiar después en Propiedades.")
        self.classic = QRadioButton("Máquina clásica (QEMU)")
        self.classic.setChecked(True)
        self.protected = QRadioButton("Máquina protegida (libvirt)")
        group = QButtonGroup(self)
        group.addButton(self.classic)
        group.addButton(self.protected)
        classic_text = QLabel("QEMU se ejecuta con tu usuario. Admite todo: sonido, portapapeles compartido, "
                              "aceleración 3D, redes internas, redirección de puertos y NVMe.")
        protected_text = QLabel(f"libvirt del sistema ejecuta la máquina con un usuario aparte y aislamiento "
                                f"(AppArmor/SELinux). Sus discos se crean en la carpeta de imágenes de libvirt "
                                f"y la pantalla no usa ningún puerto de red. Iniciar y gestionar requiere la "
                                f"autorización de polkit, que pide {settings.polkit_agent}.")
        status = QLabel()
        for label in (classic_text, protected_text, status):
            label.setWordWrap(True)
            label.setContentsMargins(24, 0, 0, 0)
        classic_text.setEnabled(False)
        protected_text.setEnabled(False)
        if not libvirt_backend.available():
            self.protected.setEnabled(False)
            colored(status, "No disponible: falta el módulo de Python de libvirt (paquete python3-libvirt).", BAD)
        elif not libvirt_backend.polkit_agent_running(settings.polkit_agent):
            colored(status, f"No se detecta «{settings.polkit_agent}» en esta sesión: polkit no podrá "
                            "mostrar la autorización hasta que se inicie.", WARN)
        else:
            colored(status, f"Agente de polkit «{settings.polkit_agent}» detectado.", GOOD)
        layout = QVBoxLayout(self)
        layout.addWidget(self.classic)
        layout.addWidget(classic_text)
        layout.addSpacing(10)
        layout.addWidget(self.protected)
        layout.addWidget(protected_text)
        layout.addWidget(status)
        layout.addStretch(1)

    def engine(self) -> str:
        return "protected" if self.protected.isChecked() else "classic"


class NamePage(QWizardPage):
    def __init__(self, settings: Settings, manager: VMManager) -> None:
        super().__init__()
        self.settings, self.manager = settings, manager
        self.engine_page: EnginePage | None = None  # lo asigna el asistente
        self.touched = False
        self.setTitle("Nombre y sistema operativo")
        self.setSubTitle("Elige cómo se llamará la máquina y qué vas a instalar en ella.")

        self.name = QLineEdit()
        self.warning = QLabel()
        self.where = QLabel()
        self.where.setEnabled(False)
        self.where.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.iso = QLineEdit()
        self.iso.setPlaceholderText("Archivo .iso de instalación")
        browse = QPushButton("Examinar…")
        browse.clicked.connect(lambda _checked=False: self._browse())
        from_library = QPushButton("Biblioteca…")
        from_library.clicked.connect(lambda _checked=False: self._library())
        iso_row = QHBoxLayout()
        iso_row.addWidget(self.iso, 1)
        iso_row.addWidget(browse)
        iso_row.addWidget(from_library)
        self.no_iso = QCheckBox("No usar una imagen ISO por ahora")
        self.guest_os = os_combo(OS_TYPES, "vmtipica")
        self.logo = QLabel()

        form = QFormLayout()
        form.addRow("Nombre:", self.name)
        form.addRow("", self.warning)
        form.addRow("Se creará en:", self.where)
        form.addRow("Imagen ISO:", iso_row)
        form.addRow("", self.no_iso)
        os_row = QHBoxLayout()
        os_row.addWidget(self.guest_os, 1)
        os_row.addWidget(self.logo)
        form.addRow("Sistema operativo:", os_row)
        self.setLayout(form)

        self.name.textEdited.connect(self._name_edited)
        self.name.textChanged.connect(self._refresh)
        self.iso.textChanged.connect(self._iso_changed)
        self.no_iso.toggled.connect(self._refresh)
        self.guest_os.currentIndexChanged.connect(self._os_changed)
        self._os_changed()

    def _name_edited(self, _text: str) -> None:
        self.touched = True

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Imagen de instalación", self.settings.disk_dir,
                                              "Imágenes ISO (*.iso);;Todos (*)")
        if path:
            self.iso.setText(path)

    def _library(self) -> None:
        dialog = LibraryDialog(self.manager, kind="iso", pick=True, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected:
            self.iso.setText(dialog.selected.path)

    def _iso_changed(self, text: str) -> None:
        if text:
            self.no_iso.setChecked(False)
            if not self.touched:
                self.name.setText(Path(text).stem)
            guess = guess_os(text)
            if guess != "other":
                self.guest_os.setCurrentIndex(self.guest_os.findData(guess))
        self._refresh()

    def _os_changed(self) -> None:
        self.logo.setPixmap(pixmap(f"os-{self.guest_os.currentData()}", 32))
        if self.wizard():
            self.wizard().setPixmap(QWizard.WizardPixmap.LogoPixmap,
                                    pixmap(f"os-{self.guest_os.currentData()}", 48))

    def initializePage(self) -> None:
        self._os_changed()

    def _refresh(self, *_args) -> None:
        name = self.name.text().strip()
        self.iso.setEnabled(not self.no_iso.isChecked())
        where = ""
        if name:
            where = str(self.manager.root / safe_name(name))
            if self.engine_page and self.engine_page.engine() == "protected":
                where += f"\nDiscos en: {self.manager.libvirt.images_dir()} (carpeta de libvirt)"
        self.where.setText(where)
        self.where.setToolTip(where)
        if name in self.manager.vms:
            colored(self.warning, f"Ya existe una máquina llamada «{name}».", BAD)
        elif self.iso.text() and not self.iso_valid():
            colored(self.warning, "El archivo de la imagen ISO no existe.", WARN)
        else:
            self.warning.setText("")
        self.completeChanged.emit()

    def iso_valid(self) -> bool:
        return Path(self.iso.text()).is_file()

    def iso_path(self) -> str:
        return "" if self.no_iso.isChecked() else self.iso.text().strip()

    def isComplete(self) -> bool:
        name = self.name.text().strip()
        if not name or name in self.manager.vms:
            return False
        return self.no_iso.isChecked() or self.iso_valid()


class HardwarePage(QWizardPage):
    def __init__(self, settings: Settings, name: NamePage) -> None:
        super().__init__()
        self.settings, self.name_page = settings, name
        self.host_mb, self.host_cpus = host_memory_mb(), os.cpu_count() or 1
        self.setTitle("Hardware")
        self.setSubTitle("Memoria, procesadores y red de la máquina. Los valores se pueden cambiar luego.")

        self.memory = SliderSpin(settings.default_memory, 128, 1048576, " MB",
                                 slider_high=self.host_mb, step=256)
        self.memory_note = QLabel()
        self.cpus = SliderSpin(settings.default_cpus, 1, 256, slider_high=self.host_cpus)
        self.cpu_note = QLabel()
        self.efi = QCheckBox("Habilitar EFI (UEFI)")
        self.network = combo(NETWORKS, "nat")

        form = QFormLayout(self)
        form.addRow(QLabel(f"Tu equipo tiene {self.host_mb} MB de memoria y {self.host_cpus} procesadores."))
        form.addRow("Memoria:", self.memory)
        form.addRow("", self.memory_note)
        form.addRow("Procesadores:", self.cpus)
        form.addRow("", self.cpu_note)
        form.addRow("Red:", self.network)
        form.addRow("Firmware:", self.efi)
        self.memory.valueChanged.connect(self._check)
        self.cpus.valueChanged.connect(self._check)

    def initializePage(self) -> None:
        key = self.name_page.guest_os.currentData()
        self.memory.setValue(min(RECOMMENDED_MEMORY.get(key, self.settings.default_memory), self.host_mb // 2))
        self.efi.setEnabled(has_uefi())
        self.efi.setChecked(False)
        self.efi.setToolTip("" if has_uefi() else "No se encontró el firmware UEFI (OVMF_CODE y OVMF_VARS).")
        self._check()

    def _check(self, *_args) -> None:
        share = self.memory.value() / self.host_mb
        if share <= 0.5:
            colored(self.memory_note, "Cantidad adecuada.", GOOD)
        elif share <= 0.75:
            colored(self.memory_note, "Es bastante: al anfitrión le quedará poca memoria.", WARN)
        else:
            colored(self.memory_note, "Demasiada: el equipo podría quedarse sin memoria.", BAD)
        if self.cpus.value() <= max(1, self.host_cpus // 2):
            colored(self.cpu_note, "Cantidad adecuada.", GOOD)
        elif self.cpus.value() <= self.host_cpus:
            colored(self.cpu_note, "Dejará pocos procesadores al anfitrión.", WARN)
        else:
            colored(self.cpu_note, "Más procesadores que los del equipo; irá lenta.", BAD)


class DiskPage(QWizardPage):
    def __init__(self, settings: Settings, manager: VMManager, name: NamePage) -> None:
        super().__init__()
        self.settings, self.manager, self.name_page = settings, manager, name
        self.engine_page: EnginePage | None = None  # lo asigna el asistente
        self.setTitle("Disco duro virtual")
        self.setSubTitle("Aquí se instalará el sistema operativo.")

        self.create = QRadioButton("Crear un disco duro virtual ahora")
        self.existing = QRadioButton("Usar un archivo de disco existente")
        self.from_library = QRadioButton("Elegir un disco de la biblioteca")
        self.create.setChecked(True)
        group = QButtonGroup(self)
        group.addButton(self.create)
        group.addButton(self.existing)
        group.addButton(self.from_library)
        self.library_entry: LibraryEntry | None = None

        self.size = SliderSpin(25, 1, 4096, " GiB", slider_high=512)
        self.format = combo({"qcow2": "qcow2 (crece según se usa)", "raw": "raw (compatible con todo)",
                             "vmdk": "vmdk (VMware)", "vdi": "vdi (VirtualBox)", "vhdx": "vhdx (Hyper-V)"}, "qcow2")
        self.prealloc = QCheckBox("Reservar todo el espacio ahora")
        self.space = QLabel()
        new_form = QFormLayout()
        new_form.addRow("Tamaño:", self.size)
        new_form.addRow("Formato:", self.format)
        new_form.addRow("", self.prealloc)
        new_form.addRow("", self.space)
        self.new_box = QWidget()
        self.new_box.setLayout(new_form)

        self.path = QLineEdit()
        browse = QPushButton("Examinar…")
        browse.clicked.connect(lambda _checked=False: self._browse())
        row = QHBoxLayout()
        row.addWidget(self.path, 1)
        row.addWidget(browse)
        self.existing_box = QWidget()
        self.existing_box.setLayout(row)

        self.library_label = QLabel("Ninguno elegido")
        pick = QPushButton("Elegir…")
        pick.clicked.connect(lambda _checked=False: self._pick_library())
        self.use_mode = combo(USE_MODES, "copy")
        lib_form = QFormLayout()
        lib_row = QHBoxLayout()
        lib_row.addWidget(self.library_label, 1)
        lib_row.addWidget(pick)
        lib_form.addRow("Disco:", lib_row)
        lib_form.addRow("Al crear la máquina:", self.use_mode)
        self.library_box = QWidget()
        self.library_box.setLayout(lib_form)

        layout = QVBoxLayout(self)
        layout.addWidget(self.create)
        layout.addWidget(self.new_box)
        layout.addSpacing(8)
        layout.addWidget(self.existing)
        layout.addWidget(self.existing_box)
        layout.addSpacing(8)
        layout.addWidget(self.from_library)
        layout.addWidget(self.library_box)
        layout.addStretch(1)

        self.create.toggled.connect(self._sync)
        self.from_library.toggled.connect(self._sync)
        self.size.valueChanged.connect(self._sync)
        self.prealloc.toggled.connect(self._sync)
        self.path.textChanged.connect(lambda _text: self.completeChanged.emit())
        self._sync()

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Disco existente", self.settings.disk_dir, DISK_IMAGES)
        if path:
            self.path.setText(path)

    def initializePage(self) -> None:
        self.size.setValue(RECOMMENDED_DISK.get(self.name_page.guest_os.currentData(), 25))

    def _pick_library(self) -> None:
        dialog = LibraryDialog(self.manager, kind="disk", pick=True, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected:
            self.library_entry = dialog.selected
            self.use_mode.setCurrentIndex(self.use_mode.findData(dialog.chosen_mode()))
            self.library_label.setText(dialog.selected.name)
            self.completeChanged.emit()

    def _sync(self, *_args) -> None:
        creating = self.create.isChecked()
        self.new_box.setEnabled(creating)
        self.existing_box.setEnabled(self.existing.isChecked())
        self.library_box.setEnabled(self.from_library.isChecked())
        protected = bool(self.engine_page and self.engine_page.engine() == "protected")
        folder = Path(self.manager.libvirt.images_dir()) if protected else self.manager.root
        try:
            free = shutil.disk_usage(folder if folder.exists() else Path.home()).free
        except OSError:
            free = 0
        gib = free / 1024 ** 3
        if self.prealloc.isChecked() and self.size.value() > gib:
            colored(self.space, f"No hay espacio: quedan {gib:.1f} GiB libres.", BAD)
        elif self.size.value() > gib:
            colored(self.space, f"Quedan {gib:.1f} GiB libres; el disco podría llenarse.", WARN)
        else:
            colored(self.space, f"Espacio libre en {'la carpeta de libvirt' if protected else 'la carpeta de máquinas'}: "
                                f"{gib:.1f} GiB.", GOOD)
        self.completeChanged.emit()

    def isComplete(self) -> bool:
        if self.create.isChecked():
            return not (self.prealloc.isChecked() and "No hay espacio" in self.space.text())
        if self.from_library.isChecked():
            return self.library_entry is not None and self.library_entry.exists
        return Path(self.path.text()).is_file()


class SummaryPage(QWizardPage):
    def __init__(self, engine: EnginePage, name: NamePage, hardware: HardwarePage, disk: DiskPage,
                 manager: VMManager) -> None:
        super().__init__()
        self.engine_page, self.name_page, self.hardware, self.disk, self.manager = engine, name, hardware, disk, manager
        self.setTitle("Resumen")
        self.setSubTitle("Revisa los datos. Al pulsar Crear se prepara la máquina.")
        self.text = QLabel()
        self.text.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.addWidget(self.text)
        layout.addStretch(1)

    def initializePage(self) -> None:
        n, h, d = self.name_page, self.hardware, self.disk
        if d.create.isChecked():
            disk = f"nuevo, {d.size.value()} GiB, {d.format.currentData()}"
            if self.engine_page.engine() == "protected":
                disk += f" — en {self.manager.libvirt.images_dir()}"
        elif d.from_library.isChecked() and d.library_entry:
            disk = f"{d.library_entry.name} (biblioteca) — {USE_MODES[d.use_mode.currentData()]}"
        else:
            disk = d.path.text()
        rows = [
            ("Tipo de máquina", ENGINES[self.engine_page.engine()]),
            ("Nombre", n.name.text().strip()),
            ("Carpeta", str(self.manager.root / safe_name(n.name.text().strip()))),
            ("Sistema operativo", OS_TYPES[n.guest_os.currentData()]),
            ("Imagen ISO", n.iso_path() or "ninguna"),
            ("Memoria", f"{h.memory.value()} MB"),
            ("Procesadores", str(h.cpus.value())),
            ("Firmware", "UEFI" if h.efi.isChecked() else "BIOS"),
            ("Red", NETWORKS[h.network.currentData()]),
            ("Disco", disk),
        ]
        self.text.setText("<table cellpadding='4'>" + "".join(
            f"<tr><td><b>{k}</b></td><td>{v}</td></tr>" for k, v in rows) + "</table>")


class NewVMWizard(QWizard):
    def __init__(self, settings: Settings, manager: VMManager, parent=None) -> None:
        super().__init__(parent)
        self.settings, self.manager = settings, manager
        self.vm: VM | None = None
        self.setWindowTitle("Nueva máquina virtual")
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.setOption(QWizard.WizardOption.NoCancelButtonOnLastPage, False)
        for button, text in ((QWizard.WizardButton.NextButton, "Siguiente >"),
                             (QWizard.WizardButton.BackButton, "< Atrás"),
                             (QWizard.WizardButton.CancelButton, "Cancelar"),
                             (QWizard.WizardButton.FinishButton, "Crear")):
            self.setButtonText(button, text)
        self.engine_page = EnginePage(settings)
        self.name_page = NamePage(settings, manager)
        self.hardware = HardwarePage(settings, self.name_page)
        self.disk = DiskPage(settings, manager, self.name_page)
        self.summary = SummaryPage(self.engine_page, self.name_page, self.hardware, self.disk, manager)
        self.name_page.engine_page = self.disk.engine_page = self.engine_page
        self.engine_page.protected.toggled.connect(lambda _on: (self.name_page._refresh(), self.disk._sync()))
        for page in (self.engine_page, self.name_page, self.hardware, self.disk, self.summary):
            self.addPage(page)
        self.resize(640, 460)

    def _create_disk(self, name: str) -> tuple[str, str]:
        folder = self.manager.new_folder(name)  # aquí solo queda la configuración si es protegida
        fmt = self.disk.format.currentData()
        target = self.manager.root / folder / f"{safe_name(name)}.{disk_tools.default_extension(fmt)}"
        try:
            if self.engine_page.engine() == "protected":
                # En la carpeta de libvirt, no en /home: su usuario no podría leerlo
                size, prealloc = self.disk.size.value(), self.disk.prealloc.isChecked()
                result: list[str] = []
                error = run_busy(self, "Creando el disco en la carpeta de libvirt…\n"
                                       "(el agente Polkit de tu sesión puede pedir autorización)",
                                 lambda: result.append(
                                     self.manager.libvirt.create_disk(safe_name(name), fmt, size, prealloc)))
                if error or not result:
                    raise error or RuntimeError("No se pudo crear el disco.")
                return result[0], folder
            disk_tools.create_disk(self.settings.qemu_img, str(target), fmt, self.disk.size.value(),
                                   self.disk.prealloc.isChecked())
        except (OSError, RuntimeError, ValueError, disk_tools.QemuImgError):
            try:
                (self.manager.root / folder).rmdir()
            except OSError:
                pass
            raise
        return str(target), folder

    def _from_library(self, name: str) -> tuple[str, str]:
        entry, mode = self.disk.library_entry, self.disk.use_mode.currentData()
        if mode == "direct":
            return entry.path, ""
        folder = self.manager.new_folder(name)
        result: list[str] = []
        error = run_busy(self, "Preparando el disco…", lambda: result.append(
            self.manager.library.materialize(entry, self.manager.root / folder, self.settings.qemu_img, mode)))
        if error or not result:
            try:
                (self.manager.root / folder).rmdir()
            except OSError:
                pass
            raise error or RuntimeError("No se pudo preparar el disco.")
        return result[0], folder

    def accept(self) -> None:
        name = self.name_page.name.text().strip()
        if name in self.manager.vms:
            QMessageBox.warning(self, "Nombre duplicado", f"Ya existe una VM llamada «{name}».")
            return
        folder = ""
        if self.disk.create.isChecked() or self.disk.from_library.isChecked():
            try:
                disk, folder = (self._create_disk(name) if self.disk.create.isChecked()
                                else self._from_library(name))
            except (OSError, RuntimeError, ValueError) as e:
                QMessageBox.critical(self, "Error al preparar el disco", str(e))
                return
        else:
            disk = self.disk.path.text()
        iso = self.name_page.iso_path()
        self.vm = VM(name, disk, self.hardware.memory.value(), self.hardware.cpus.value(), iso,
                     firmware="uefi" if self.hardware.efi.isChecked() else "bios", folder=folder,
                     guest_os=self.name_page.guest_os.currentData(), engine=self.engine_page.engine())
        if self.vm.engine == "protected":
            self.vm.sound = False  # libvirt del sistema no tiene acceso al audio de tu sesión
        self.vm.adapters[0]["enabled"] = self.hardware.network.currentData() != "none"
        if iso and self.vm.guest_os in NEEDS_LEGACY_DEVICES:
            # sus instaladores no traen controladores VirtIO
            self.vm.disk_bus = "ide"
            self.vm.adapters[0]["model"] = "e1000"
        super().accept()
