"""Ventana de una máquina: la pantalla y una cabecera mínima."""

from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QActionGroup, QDesktopServices
from PySide6.QtWidgets import QDialog, QFileDialog, QLabel, QMainWindow, QMenu, QMessageBox

from rc.display.display import QemuDisplayWidget
from rc.ui.header import FullscreenBar, HeaderBar, button
from rc.ui.icons import icon
from rc.ui.panel import IconPanel
from rc.core.manager import VMManager
from rc.core.bootsplash import needs_overlay
from rc.core.uefilogo import patched_firmware
from rc.core.vm import find_ovmf
from rc.core.settings import HOST_KEYS, ISO_DIR, Settings
from rc.core.usb import list_usb
from rc.dialogs.usb_access import ask_usb_access



def _uefi_logo_ready() -> bool:
    """True si OVMF arranca con la copia parcheada (logo de KEMU dentro del firmware)."""
    try:
        return bool(patched_firmware(find_ovmf()[0]))
    except OSError:
        return False

class VMWindow(QMainWindow):
    closed = Signal(str)
    properties_requested = Signal(str)
    shutdown_requested = Signal(str)  # la ventana principal pide el apagado y vigila el final

    def __init__(self, name: str, manager: VMManager, settings: Settings) -> None:
        super().__init__()  # sin padre: es una ventana aparte del gestor
        self.name = name
        self.manager = manager
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"{name} - KEMU")
        self.setWindowIcon(icon(f"os-{manager.vms[name].guest_os}"))
        self.resize(1024, 768)

        self.display = QemuDisplayWidget(self)
        self.settings = settings
        self._display_error_shown = False
        self.display.set_mode(settings.display_mode)
        self.display.set_auto_resize(settings.auto_resize)
        self.display.clipboard_enabled = manager.vms[name].clipboard
        self.display.host_key_getter = lambda: self.settings.host_key
        self.display.fullscreen_requested.connect(self.toggle_fullscreen)
        self.display.capture_changed.connect(self._update_capture)
        self.setCentralWidget(self.display)
        self.display.screen_ready.connect(lambda: self.manager.resume_boot(self.name))
        self.display.screen_ready.connect(lambda: self.display.allow_boot_keys())
        vm = manager.vms[name]
        uefi = vm.firmware == "uefi"
        # Las máquinas protegidas (libvirt) no pueden llevar el bootscreen dentro del firmware: se dibuja sobre la
        # ventana, en BIOS y en UEFI. En las clásicas solo hace falta como respaldo de UEFI si OVMF no se parcheó.
        if needs_overlay(vm.engine, vm.firmware, uefi and _uefi_logo_ready()):
            self.display.show_boot_screen(uefi=uefi)
            self.display.screen_ready.connect(lambda: self.display.show_boot_screen(uefi=uefi))
        # respaldo por si la pantalla no llega a conectar
        QTimer.singleShot(5000, self, lambda: self.manager.resume_boot(self.name))

        self._captured = False

        screen = QMenu(self)
        auto = screen.addAction("Resolución automática")
        auto.setCheckable(True)
        auto.setChecked(settings.auto_resize)
        auto.toggled.connect(self._set_auto)
        hide_cursor = screen.addAction("Ocultar el cursor del anfitrión")
        hide_cursor.setCheckable(True)
        hide_cursor.setChecked(settings.hide_host_cursor)
        hide_cursor.setToolTip("Actívalo si ves dos cursores: algunos invitados dibujan el suyo en la imagen.\n"
                               "Con la máquina capturada se oculta el del anfitrión sobre su pantalla.")
        hide_cursor.toggled.connect(self._set_hide_host_cursor)
        self.display.set_hide_host_cursor(settings.hide_host_cursor)
        screen.setToolTipsVisible(True)
        screen.addSeparator()
        modes = QActionGroup(self)
        for key, text in (("fit", "Escalar (mantener proporción)"), ("stretch", "Estirar hasta los bordes"),
                          ("real", "Tamaño real (100 %)")):
            action = screen.addAction(text)
            action.setCheckable(True)
            action.setChecked(settings.display_mode == key)
            action.triggered.connect(lambda _on=False, k=key: self._set_mode(k))
            modes.addAction(action)

        menu = IconPanel(self)
        self.btn_pause = menu.add_power("media-playback-pause", "Pausar", self.toggle_pause)
        menu.add_power("system-reboot", "Forzar reinicio", self.reset)
        menu.add_power("system-shutdown", "Apagar", self.shutdown)
        menu.add_power("process-stop", "Forzar apagado", self.force_off)
        menu.add_tile("camera-photo", "Captura", self.save_screenshot)
        menu.add_tile("ctrl-alt-del", "Ctrl+Alt+Supr", self.display.send_ctrl_alt_del)
        # Teclado, USB, CD/DVD y Carpeta son páginas del mismo popup (con «atrás»), no menús aparte
        menu.add_submenu("input-keyboard", "Teclado", self._fill_keys)
        menu.add_submenu("drive-removable-media-usb", "USB", self._fill_usb)
        menu.add_submenu("media-optical", "CD/DVD", self._fill_cd)
        menu.add_submenu("folder-share", "Carpeta", self._fill_share)
        menu.add_tile("document-properties", "Propiedades", lambda: self.properties_requested.emit(self.name))

        self.header = HeaderBar("", self)
        self.overlay = FullscreenBar("", self)
        self.display.top_edge.connect(self._show_overlay)
        self.overlay.left.addWidget(button("view-restore", "Salir de pantalla completa", self.toggle_fullscreen))
        self.header.left.addWidget(button("view-fullscreen", "Pantalla completa (Tecla host + F)", self.toggle_fullscreen))
        for bar in (self.header, self.overlay):
            bar.right.addWidget(button("video-display", "Pantalla y resolución", menu=screen))
            opener = button("open-menu", "Menú")
            opener.clicked.connect(lambda _c=False, b=opener: menu.popup_below(b))
            bar.right.addWidget(opener)
        self._capture_labels = [self.header.title, self.overlay.title]
        for label in self._capture_labels:
            font = label.font()
            font.setBold(True)
            label.setFont(font)
        self._update_capture(False)
        self.addToolBar(self.header)

    def _fill_keys(self, page) -> None:
        page.add_item("Enviar Ctrl+Alt+Supr", self.display.send_ctrl_alt_del)
        key = HOST_KEYS.get(self.settings.host_key, HOST_KEYS["ctrl_r"])[0]
        page.add_item("Capturar teclado", self.display.capture, enabled=not self._captured)
        page.add_item(f"Liberar teclado ({key})", self.display.release_capture, enabled=self._captured)

    def _update_capture(self, captured: bool) -> None:
        key = HOST_KEYS.get(self.settings.host_key, HOST_KEYS["ctrl_r"])[0]
        if captured:
            text = f"Capturado · {key} para liberar"
            tip = f"El ratón y el teclado están dentro de la máquina. Pulsa y suelta {key} para devolverlos."
        else:
            text = "Clic en la pantalla para capturar"
            tip = (f"Haz clic en la pantalla para aislar el ratón y el teclado en la máquina; "
                   f"{key} los libera.\nCon {key} pulsada: F = pantalla completa, Supr = Ctrl+Alt+Supr.")
        for label in self._capture_labels:
            label.setText(text)
            label.setToolTip(tip)
            label.setVisible(not captured)
        self._captured = captured

    def _set_mode(self, mode: str) -> None:
        self.settings.display_mode = mode
        self.settings.save()
        self.display.set_mode(mode)

    def _set_hide_host_cursor(self, enabled: bool) -> None:
        self.settings.hide_host_cursor = enabled
        self.settings.save()
        self.display.set_hide_host_cursor(enabled)

    def _set_auto(self, enabled: bool) -> None:
        self.settings.auto_resize = enabled
        self.settings.save()
        self.display.set_auto_resize(enabled)

    def _show_overlay(self) -> None:
        if self.isFullScreen():
            self.display.release_capture()  # así se alcanzan los botones de la barra
            self.overlay.reveal()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.overlay.isVisible():
            self.overlay.reveal()

    def _current_disc(self) -> str:
        """Imagen que hay en la unidad ahora (el invitado también puede expulsarla)."""
        try:
            for block in self.manager.command(self.name, "query-block"):
                if block.get("device") in ("cd0", "cdrom0") or "cdrom0" in str(block.get("qdev", "")):
                    return block.get("inserted", {}).get("file", "")
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return self.manager.vms[self.name].iso
        return ""

    def _fill_cd(self, page) -> None:
        """Un solo botón que alterna: «Insertar disco…» con la unidad vacía, «Expulsar disco» si hay uno."""
        disc = self._current_disc()
        page.add_label(f"Disco: {Path(disc).name}" if disc else "Unidad vacía")
        page.add_separator()
        if disc:
            page.add_item("Expulsar disco", self.eject_disc, close=False)
        else:
            page.add_item("Insertar disco…", self.insert_disc)
            page.add_item("Insertar desde la biblioteca…", self.insert_from_library)

    def _set_disc(self, path: str) -> None:
        """Pone `path` en la unidad (o la vacía si es ''). Si ya hay un disco se cambia directamente: no hace falta
        expulsarlo antes (el invitado puede tener la bandeja bloqueada; se fuerza, como el botón de la unidad)."""
        try:
            if not path:
                self._eject_now()
            elif self.manager.protected(self.name):
                try:
                    self.manager.command(self.name, "blockdev-change-medium", {"id": "cdrom0", "filename": path})
                except (OSError, RuntimeError, ValueError):
                    self._eject_now()  # libvirt no deja reemplazar con la bandeja bloqueada: expulsar e insertar
                    self.manager.command(self.name, "blockdev-change-medium", {"id": "cdrom0", "filename": path})
            else:
                if self._current_disc():
                    self._eject_now()
                self.manager.command(self.name, "blockdev-change-medium", {"id": "cdrom0", "filename": path})
        except (OSError, RuntimeError, ValueError) as e:
            QMessageBox.critical(self, "CD/DVD", str(e))
            return
        self.manager.vms[self.name].iso = path
        self.manager.save()

    def _eject_now(self) -> None:
        self.manager.command(self.name, "eject", {"id": "cdrom0", "force": True})

    def insert_disc(self) -> None:
        current = self._current_disc()
        start = str(Path(current).parent) if current else str(ISO_DIR if ISO_DIR.is_dir() else Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "Insertar disco", start,
                                              "Imágenes de disco (*.iso *.img);;Todos (*)")
        if path:
            self._set_disc(path)

    def insert_from_library(self) -> None:
        from rc.dialogs.library import LibraryDialog
        dialog = LibraryDialog(self.manager, kind="iso", pick=True, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.selected:
            self._set_disc(dialog.selected.path)

    def eject_disc(self) -> None:
        self._set_disc("")

    def _fill_share(self, page) -> None:
        vm = self.manager.vms[self.name]
        if not vm.share_dir:
            page.add_label("Sin carpeta compartida")
            page.add_item("Configurar en Propiedades…", lambda: self.properties_requested.emit(self.name))
            return
        page.add_label(vm.share_dir)
        page.add_check("Carpeta compartida activada", vm.share_enabled, self._toggle_share)
        page.add_item("Abrir carpeta", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(vm.share_dir)),
                      enabled=Path(vm.share_dir).is_dir())

    def _toggle_share(self, on: bool) -> None:
        self.manager.vms[self.name].share_enabled = on
        self.manager.save()
        if self.manager.status(self.name) != "detenida":
            QMessageBox.information(self, "Carpeta compartida",
                                    "Se " + ("activará" if on else "desactivará") +
                                    " la próxima vez que inicies la máquina: no se puede cambiar en caliente.")

    def _fill_usb(self, page) -> None:
        devices = list_usb()
        if not devices:
            page.add_label("No se detectan dispositivos USB")
            return
        attached = self.manager.usb_attached(self.name)
        for device in devices:
            page.add_check(device.label, device.qemu_id in attached,
                           lambda on, d=device: self._toggle_usb(d, on))

    def _toggle_usb(self, device, on: bool) -> None:
        try:
            # Protegidas: lo abre libvirt. Clásicas: tu usuario necesita permiso sobre ese USB (QEMU no es root).
            if on and not self.manager.protected(self.name) and not ask_usb_access(self, device):
                return
            (self.manager.usb_attach if on else self.manager.usb_detach)(self.name, device)
        except (OSError, RuntimeError, ValueError) as e:
            QMessageBox.warning(self, "USB", str(e))

    def update_state(self, state: str) -> None:
        paused = state == "paused"
        self.display.set_paused(paused)
        self.btn_pause.setToolTip("Reanudar" if paused else "Pausar")
        self.btn_pause.setIcon(icon("media-playback-start" if paused else "media-playback-pause"))
        title = f"{self.name} (pausada)" if state == "paused" else self.name
        self.setWindowTitle(f"{title} - KEMU")
        if self.manager.protected(self.name):
            # Sin puerto de red: libvirt entrega un descriptor ya conectado a la pantalla
            if not self.display.is_active(self.name):
                try:
                    sock = self.manager.libvirt.open_display(self.manager.vms[self.name])
                except (OSError, RuntimeError, ValueError) as error:
                    if not self._display_error_shown:
                        self._display_error_shown = True
                        QMessageBox.critical(self, "Pantalla protegida", str(error))
                    return
                self._display_error_shown = False
                self.display.connect_vm(self.name, 0, sock)
            return
        path = self.manager.display_socket(self.name)
        if path:
            self.display.connect_vm(self.name, 0, unix_path=path)

    def _command(self, execute: str) -> None:
        try:
            self.manager.command(self.name, execute)
        except (OSError, RuntimeError, ValueError) as e:
            QMessageBox.critical(self, "Error", str(e))

    def _confirm(self, question: str) -> bool:
        return QMessageBox.question(self, self.name, question) == QMessageBox.StandardButton.Yes

    def toggle_pause(self) -> None:
        self._command("cont" if self.manager.status(self.name) == "paused" else "stop")
        self.update_state(self.manager.status(self.name))

    def shutdown(self) -> None:
        self.shutdown_requested.emit(self.name)

    def reset(self) -> None:
        if self._confirm("¿Forzar el reinicio? Es como pulsar el botón reset: se perderá lo que no esté guardado."):
            self._command("system_reset")

    def force_off(self) -> None:
        if self._confirm("¿Forzar el apagado? Es como desconectar la corriente."):
            self.manager.force_stop(self.name)
            self.close()

    def toggle_fullscreen(self) -> None:
        full = not self.isFullScreen()
        self.header.setVisible(not full)
        if full:
            self.showFullScreen()
            QTimer.singleShot(200, self._show_overlay)  # enseña dónde está la barra
        else:
            self.overlay.dismiss()
            self.showNormal()
        self.display.setFocus()
        self.display.update()  # el borde de captura depende de si hay pantalla completa

    def save_screenshot(self) -> None:
        image = self.display.screenshot()
        if image is None:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Guardar captura", f"{self.name}.png", "PNG (*.png)")
        if path and not image.save(path, "PNG"):
            QMessageBox.critical(self, "Error", "No se pudo guardar la captura.")

    def closeEvent(self, event) -> None:
        # Como en Boxes: cerrar la ventana no apaga la máquina
        self.display.disconnect_vm()
        self.closed.emit(self.name)
        event.accept()
