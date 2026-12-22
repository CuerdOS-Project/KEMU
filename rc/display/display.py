"""Widget que pinta la pantalla de la VM y envía teclado y ratón."""

from typing import Callable, Optional

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QCursor, QGuiApplication, QImage, QKeyEvent, QMouseEvent, QPainter, QPixmap,
    QPolygon, QWheelEvent,
)
from PySide6.QtWidgets import QApplication, QWidget

from rc.display.keys import qt_key_to_keysym
from rc.display.rfb import RfbClientThread
from rc.core.settings import HOST_KEYS


class QemuDisplayWidget(QWidget):
    """Widget Qt que renderiza y controla la pantalla de QEMU vía VNC."""

    fullscreen_requested = Signal()
    top_edge = Signal()
    screen_ready = Signal()
    status_changed = Signal(str)
    capture_changed = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumSize(480, 360)

        self._thread: Optional[RfbClientThread] = None
        self._current_vm: Optional[str] = None
        self._current_port: Optional[int] = None

        self._frame: Optional[QImage] = None
        self._paused = False
        self._fb_width = 0
        self._fb_height = 0
        self._image_rect = QRect()
        self._mode = "fit"
        self._auto_resize = False
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(300)
        self._resize_timer.timeout.connect(self._request_guest_size)
        self._smooth_scaling = True
        # Los repintados se agrupan: muchos rectángulos pequeños dan un solo paintEvent
        self._repaint_timer = QTimer(self)
        self._repaint_timer.setSingleShot(True)
        self._repaint_timer.setInterval(8)
        self._repaint_timer.timeout.connect(self.update)
        # En Wayland no se puede mover ni confinar el puntero ni agarrar el ratón: solo se oculta
        self._wayland = QGuiApplication.platformName().startswith("wayland")
        self._boot_keys = False  # teclas hacia la VM sin capturar, mientras el firmware espera Esc/F2
        self._boot_screen = False  # pantalla de arranque de KEMU encima del firmware (UEFI y máquinas protegidas)
        self._boot_uefi = False  # qué pista dibuja: la de BIOS o la de UEFI
        self._last_pos = QPoint()  # QCursor.pos() no es fiable en Wayland: se usa el último evento
        self._logo = self._load_logo()
        blank = QPixmap(16, 16)  # más fiable que BlankCursor, que algunos compositores ignoran
        blank.fill(Qt.GlobalColor.transparent)
        self._blank_cursor = QCursor(blank)
        # El cursor es siempre el del anfitrión. Si el invitado pinta el suyo dentro de la imagen (cursor por
        # software), el usuario activa «Ocultar el cursor del anfitrión» y solo se ve el del invitado.
        self.hide_host_cursor = False
        self._x_grab = False

        self._placeholder = "Esperando la pantalla…"
        self._status_text = "Sin conexión"
        self._connected = False
        self._mouse_mask = 0
        self._pressed: set[int] = set()
        self.clipboard_enabled = True
        # Captura de ratón y teclado (como VirtualBox): se libera con la tecla host
        self.host_key_getter: Callable[[], str] = lambda: "ctrl_r"
        self._captured = False
        self._host_down = False
        self._host_combo = False
        QApplication.clipboard().dataChanged.connect(self._offer_clipboard)

    @staticmethod
    def _load_logo() -> QPixmap:
        from rc.ui.icons import pixmap
        return pixmap("kemu", 160)

    def allow_boot_keys(self, msec: int = 12000) -> None:
        """Durante el arranque las teclas (Esc, F2, Enter…) llegan al firmware sin tener que hacer clic antes."""
        self._boot_keys = True
        self.setFocus()
        QTimer.singleShot(msec, lambda: setattr(self, "_boot_keys", False))

    def show_boot_screen(self, msec: int = 5000, uefi: bool | None = None) -> None:
        """Dibuja la pantalla de arranque de KEMU sobre el firmware; una tecla o un clic la quitan.

        Se puede llamar varias veces (al abrir la ventana y al conectar la pantalla): reinicia el plazo.
        """
        self._boot_screen = True
        if uefi is not None:
            self._boot_uefi = uefi
        if getattr(self, "_boot_timer", None) is None:
            self._boot_timer = QTimer(self)
            self._boot_timer.setSingleShot(True)
            self._boot_timer.timeout.connect(self._hide_boot_screen)
        self._boot_timer.start(msec)
        self.update()

    def _hide_boot_screen(self) -> None:
        if self._boot_screen:
            self._boot_screen = False
            if getattr(self, "_boot_timer", None) is not None:
                self._boot_timer.stop()
            self.update()

    def _offer_clipboard(self) -> None:
        # Solo se comparte con la VM que tiene el foco
        if self.clipboard_enabled and self._thread and self.hasFocus():
            text = QApplication.clipboard().text()
            if text != self._thread._clip_text:
                self._thread.set_clipboard(text)

    def focusInEvent(self, event) -> None:
        self._offer_clipboard()
        super().focusInEvent(event)

    def _on_clipboard(self, text: str) -> None:
        if self.clipboard_enabled and self._thread:
            self._thread._clip_text = text  # evita devolverlo al invitado
            QApplication.clipboard().setText(text)

    def enterEvent(self, event) -> None:
        if self._captured:
            self._apply_cursor()
        super().enterEvent(event)

    def focusNextPrevChild(self, next_child: bool) -> bool:
        return False  # Tab debe llegar al invitado

    def focusOutEvent(self, event) -> None:
        self.release_capture()
        self.release_keys()
        super().focusOutEvent(event)

    def event(self, event) -> bool:
        # Capturado, ningún atajo de la aplicación debe robarse las teclas
        if event.type() == QEvent.Type.ShortcutOverride and self._captured:
            event.accept()
            return True
        return super().event(event)

    @property
    def captured(self) -> bool:
        return self._captured

    def capture(self) -> None:
        """Aísla ratón y teclado dentro de la máquina."""
        if self._captured or not (self._thread and self._connected):
            return
        self._captured = True
        self._host_down = self._host_combo = False
        self.setFocus()
        if not self._wayland:
            self._x_grab = False
            self._try_x_grab(8)  # solo teclado: el ratón es el del anfitrión y queda libre
        self._apply_cursor()
        handle = self.window().windowHandle()
        if handle:
            handle.setKeyboardGrabEnabled(True)
        self.capture_changed.emit(True)
        self.update()

    def release_capture(self) -> None:
        """Devuelve ratón y teclado al equipo anfitrión."""
        if not self._captured:
            return
        self._captured = False
        self._host_down = self._host_combo = False
        self.release_keys()
        if self._thread and self._connected and self._mouse_mask:
            pos = self._last_pos if self._wayland else self.mapFromGlobal(QCursor.pos())
            self._mouse_mask = 0
            self._send_mouse_mask(pos)
        self._mouse_mask = 0
        handle = self.window().windowHandle()
        if handle:
            handle.setKeyboardGrabEnabled(False)
        if not self._wayland:
            if self._x_grab:
                from rc.display import xgrab
                xgrab.release()
                self._x_grab = False
            self.releaseMouse()
        self.unsetCursor()
        self.capture_changed.emit(False)
        self.update()

    def _is_host_key(self, event: QKeyEvent) -> bool:
        _name, keysyms, scancode = HOST_KEYS.get(self.host_key_getter(), HOST_KEYS["ctrl_r"])
        return event.nativeVirtualKey() in keysyms or event.nativeScanCode() == scancode

    def release_keys(self) -> None:
        """Suelta en el invitado las teclas que quedaron pulsadas."""
        if self._thread and self._connected:
            for ks in self._pressed:
                self._thread.send_key(False, ks)
        self._pressed.clear()

    def send_ctrl_alt_del(self) -> None:
        if self._thread and self._connected:
            keys = (0xFFE3, 0xFFE9, 0xFFFF)
            for ks in keys:
                self._thread.send_key(True, ks)
            for ks in reversed(keys):
                self._thread.send_key(False, ks)

    def screenshot(self) -> Optional[QImage]:
        return self._frame.copy() if self._frame is not None else None

    def set_mode(self, mode: str) -> None:
        self._mode = mode
        self.update()

    def set_auto_resize(self, enabled: bool) -> None:
        self._auto_resize = enabled
        self._resize_timer.start()

    def resizeEvent(self, event) -> None:
        self._resize_timer.start()
        super().resizeEvent(event)

    def _request_guest_size(self) -> None:
        """Pide al invitado una resolución igual al tamaño de la ventana."""
        if self._auto_resize and self._thread and self._connected:
            ratio = self.devicePixelRatioF()
            width = max(640, int(self.width() * ratio) // 8 * 8)
            height = max(480, int(self.height() * ratio))
            self._thread.set_desktop_size(width, height)

    def is_active(self, vm_name: str) -> bool:
        return self._current_vm == vm_name and self._thread is not None and self._thread.isRunning()

    def connect_vm(self, vm_name: str, vnc_port: int, sock=None, unix_path: str = "") -> None:
        if (
            self._current_vm == vm_name
            and self._current_port == vnc_port
            and self._thread is not None
            and self._thread.isRunning()
        ):
            return

        self.disconnect_vm(clear_placeholder=False)

        self._current_vm = vm_name
        self._current_port = vnc_port
        self._placeholder = f"Conectando a la pantalla de {vm_name}…"
        self._status_text = "Conectando…"
        self.status_changed.emit(self._status_text)
        self._connected = False
        self._frame = None
        self._fb_width = 0
        self._fb_height = 0
        self.update()

        thread = RfbClientThread("127.0.0.1", vnc_port, self, sock=sock, unix_path=unix_path)
        thread.connected_signal.connect(self._on_connected)
        thread.batch_ready.connect(self._on_batch)
        thread.size_changed.connect(self._on_size_changed)
        thread.error_signal.connect(self._on_error)
        thread.disconnected_signal.connect(self._on_disconnected)
        thread.resize_supported.connect(self._resize_timer.start)
        thread.clipboard_received.connect(self._on_clipboard)
        self._thread = thread
        thread.start()

    def disconnect_vm(self, clear_placeholder: bool = True) -> None:
        self.release_capture()
        thread = self._thread
        self._thread = None
        if thread:
            thread.stop()
            thread.wait(1000)

        self._current_vm = None
        self._current_port = None
        self._connected = False
        self._frame = None
        self._fb_width = 0
        self._fb_height = 0
        self._mouse_mask = 0
        self._status_text = "Sin conexión"
        self.status_changed.emit(self._status_text)
        if clear_placeholder:
            self._placeholder = "Máquina detenida"
        self.update()

    def _ensure_frame(self) -> None:
        if self._fb_width <= 0 or self._fb_height <= 0:
            return
        if (
            self._frame is None
            or self._frame.width() != self._fb_width
            or self._frame.height() != self._fb_height
        ):
            self._frame = QImage(self._fb_width, self._fb_height, QImage.Format.Format_RGB32)
            self._frame.fill(Qt.GlobalColor.black)

    def _on_connected(self, width: int, height: int) -> None:
        self.screen_ready.emit()
        self._connected = True
        self._fb_width = width
        self._fb_height = height
        self._frame = QImage(width, height, QImage.Format.Format_RGB32)
        self._frame.fill(Qt.GlobalColor.black)
        self._status_text = f"Conectado — {width}×{height}"
        self.status_changed.emit(self._status_text)
        self._placeholder = f"Esperando imagen de {self._current_vm}…"
        self.update()

    def _on_size_changed(self, width: int, height: int) -> None:
        self._fb_width = width
        self._fb_height = height
        self._ensure_frame()
        self._status_text = f"Conectado — {width}×{height}"
        self.status_changed.emit(self._status_text)
        self.update()

    def _schedule_update(self) -> None:
        if not self._repaint_timer.isActive():
            self._repaint_timer.start()

    def _on_batch(self, ops: list) -> None:
        """Aplica al framebuffer las operaciones de una actualización (imagen, relleno, copia)."""
        thread = self._thread
        if self._fb_width > 0 and self._fb_height > 0:
            self._ensure_frame()
        if self._frame is not None:
            fw, fh = self._fb_width, self._fb_height
            painter = QPainter(self._frame)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            for op in ops:
                kind, x, y = op[0], op[1], op[2]
                if kind == "img":
                    img = op[3]
                    w, h = min(img.width(), fw - x), min(img.height(), fh - y)
                    if x >= 0 and y >= 0 and w > 0 and h > 0:
                        painter.drawImage(x, y, img, 0, 0, w, h)
                elif kind == "fill":
                    w, h = min(op[3], fw - x), min(op[4], fh - y)
                    if x >= 0 and y >= 0 and w > 0 and h > 0:
                        painter.fillRect(x, y, w, h, QColor.fromRgb(op[5]))
                elif kind == "copy":
                    w, h, sx, sy = op[3], op[4], op[5], op[6]
                    w, h = min(w, fw - x, fw - sx), min(h, fh - y, fh - sy)
                    if min(x, y, sx, sy) >= 0 and w > 0 and h > 0:
                        painter.drawImage(x, y, self._frame.copy(sx, sy, w, h))
            painter.end()
            self._schedule_update()
        if isinstance(thread, RfbClientThread):
            thread.ack()  # ya se puede pedir la siguiente actualización

    def _on_error(self, msg: str) -> None:
        self._status_text = f"Error: {msg}"
        self.status_changed.emit(self._status_text)
        self._placeholder = f"Error en la pantalla de {self._current_vm or 'la VM'}:\n{msg}"
        self.update()

    def _on_disconnected(self, reason: str) -> None:
        if self._current_vm:
            self._status_text = reason
            self.status_changed.emit(self._status_text)

    def set_hide_host_cursor(self, hide: bool) -> None:
        self.hide_host_cursor = hide
        self._apply_cursor()

    def _apply_cursor(self) -> None:
        """Cursor del anfitrión visible; oculto sobre la pantalla solo si el usuario lo pidió y hay captura."""
        if self._captured and self.hide_host_cursor:
            self.setCursor(self._blank_cursor)
        else:
            self.unsetCursor()

    def _clamp_to_image(self, pos: QPoint) -> QPoint:
        rect = self._image_rect
        if rect.isEmpty():
            return pos
        return QPoint(max(rect.left(), min(pos.x(), rect.right())),
                      max(rect.top(), min(pos.y(), rect.bottom())))

    def _map_to_fb(self, pos: QPoint) -> Optional[tuple[int, int]]:
        if self._frame is None or self._image_rect.isEmpty():
            return None
        pos = self._clamp_to_image(pos)
        rx = (pos.x() - self._image_rect.x()) * self._frame.width() / self._image_rect.width()
        ry = (pos.y() - self._image_rect.y()) * self._frame.height() / self._image_rect.height()
        return int(max(0, min(rx, self._frame.width() - 1))), int(
            max(0, min(ry, self._frame.height() - 1))
        )

    def set_paused(self, paused: bool) -> None:
        if paused != self._paused:
            self._paused = paused
            self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#0b1f15") if self._frame is None else QColor("#000000"))

        if self._frame is not None and not self._frame.isNull():
            fw, fh = self._frame.width(), self._frame.height()
            if self._mode == "stretch":
                target = self.rect()
            elif self._mode == "fit":
                scale = min(self.width() / fw, self.height() / fh)
                tw = max(1, int(fw * scale))
                th = max(1, int(fh * scale))
                tx = (self.width() - tw) // 2
                ty = (self.height() - th) // 2
                target = QRect(tx, ty, tw, th)
            else:
                tw, th = fw, fh
                tx = max(0, (self.width() - tw) // 2)
                ty = max(0, (self.height() - th) // 2)
                target = QRect(tx, ty, tw, th)

            self._image_rect = target
            scaled = (target.width(), target.height()) != (fw, fh)
            painter.setRenderHint(
                QPainter.RenderHint.SmoothPixmapTransform, self._smooth_scaling and scaled
            )
            if scaled:
                painter.drawImage(target, self._frame)
            else:
                painter.drawImage(target.topLeft(), self._frame)
        else:
            self._image_rect = QRect()
            # pantalla de espera con la marca de KEMU
            area = self.rect()
            if not self._logo.isNull() and area.height() > 300:
                lw, lh = self._logo.width() // self._logo.devicePixelRatio(), \
                    self._logo.height() // self._logo.devicePixelRatio()
                painter.drawPixmap(int((area.width() - lw) / 2), area.height() // 2 - int(lh) - 10,
                                   self._logo)
                area = area.adjusted(0, area.height() // 2 + 10, 0, 0)
            painter.setPen(QColor("#9fd6b3"))
            painter.drawText(
                area,
                (Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop
                 if area != self.rect() else Qt.AlignmentFlag.AlignCenter) | Qt.TextFlag.TextWordWrap,
                self._placeholder,
            )

        if self._boot_screen:
            from rc.core.bootsplash import paint
            paint(painter, QRectF(self.rect()), uefi=self._boot_uefi)

        if self._paused:
            painter.fillRect(self.rect(), QColor(110, 110, 110, 215))
            painter.setPen(QColor("#ffffff"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Pausada")

        painter.end()

    def _send_mouse_mask(self, pos: QPoint) -> None:
        if not self._thread or not self._connected:
            return
        fb = self._map_to_fb(pos)
        if fb:
            self._thread.send_pointer(self._mouse_mask, fb[0], fb[1])

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self._hide_boot_screen()
        self.setFocus()
        self._last_pos = event.position().toPoint()
        if not self._captured:
            if event.button() == Qt.MouseButton.LeftButton:
                self.capture()  # el clic que captura no llega al invitado
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._mouse_mask |= 1
        elif event.button() == Qt.MouseButton.MiddleButton:
            self._mouse_mask |= 2
        elif event.button() == Qt.MouseButton.RightButton:
            self._mouse_mask |= 4
        self._send_mouse_mask(event.position().toPoint())

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if not self._captured:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._mouse_mask &= ~1
        elif event.button() == Qt.MouseButton.MiddleButton:
            self._mouse_mask &= ~2
        elif event.button() == Qt.MouseButton.RightButton:
            self._mouse_mask &= ~4
        self._send_mouse_mask(event.position().toPoint())

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        self._last_pos = pos
        if pos.y() <= 2:
            self.top_edge.emit()
        if not self._captured:
            return
        # El ratón del anfitrión queda libre; durante un arrastre fuera de la ventana se limita la posición enviada
        inside = QPoint(max(0, min(pos.x(), self.width() - 1)), max(0, min(pos.y(), self.height() - 1)))
        self._last_pos = inside
        self._send_mouse_mask(inside)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self._captured or not self._thread or not self._connected:
            return
        fb = self._map_to_fb(event.position().toPoint())
        if not fb:
            return
        dy = event.angleDelta().y()
        if dy > 0:
            self._thread.send_pointer(self._mouse_mask | 8, fb[0], fb[1])
            self._thread.send_pointer(self._mouse_mask, fb[0], fb[1])
        elif dy < 0:
            self._thread.send_pointer(self._mouse_mask | 16, fb[0], fb[1])
            self._thread.send_pointer(self._mouse_mask, fb[0], fb[1])

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.isAutoRepeat():
            return
        self._hide_boot_screen()
        # Tecla host: sola libera la captura; con otra tecla es un atajo del anfitrión
        if self._is_host_key(event):
            self._host_down, self._host_combo = True, False
            return
        if self._host_down:
            self._host_combo = True
            if event.key() == Qt.Key.Key_F:
                self.release_keys()
                self.fullscreen_requested.emit()
            elif event.key() == Qt.Key.Key_Delete:
                self.send_ctrl_alt_del()
            return
        ctrl_alt = (event.modifiers() & Qt.KeyboardModifier.ControlModifier
                    and event.modifiers() & Qt.KeyboardModifier.AltModifier)
        if ctrl_alt and event.key() == Qt.Key.Key_G:
            self.release_capture()
            return
        if ctrl_alt and event.key() == Qt.Key.Key_F:
            self.release_keys()
            self.fullscreen_requested.emit()
            return

        if (self._captured or self._boot_keys) and self._thread and self._connected:
            ks = qt_key_to_keysym(event)
            if ks:
                self._pressed.add(ks)
                self._thread.send_key(True, ks)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        if event.isAutoRepeat():
            return
        if self._is_host_key(event):
            if self._host_down and not self._host_combo:
                self.release_capture()
            self._host_down = False
            return
        if (self._captured or self._boot_keys) and self._thread and self._connected:
            ks = qt_key_to_keysym(event)
            if ks:
                self._pressed.discard(ks)
                self._thread.send_key(False, ks)
