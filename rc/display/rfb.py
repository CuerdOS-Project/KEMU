"""Cliente RFB/VNC mínimo para mostrar la pantalla de QEMU."""

import socket
import struct
import threading
import time
import zlib
from typing import Optional

from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QImage


def raw_to_qimage(
    data: bytes,
    width: int,
    height: int,
    bpp: int,
    big_endian: int,
    rshift: int,
    gshift: int,
    bshift: int,
) -> QImage:
    bytes_per_pixel = bpp // 8
    stride = width * bytes_per_pixel

    if (
        bpp == 32
        and big_endian == 0
        and rshift == 16
        and gshift == 8
        and bshift == 0
    ):
        return QImage(data, width, height, stride, QImage.Format.Format_RGB32).copy()

    if bpp == 32 and big_endian == 0 and rshift == 0 and gshift == 8 and bshift == 16:
        return QImage(data, width, height, stride, QImage.Format.Format_RGBA8888).copy()

    out = bytearray(width * height * 4)
    order = "big" if big_endian else "little"
    idx = 0
    pos = 0
    for _ in range(width * height):
        if bpp == 16:
            val = int.from_bytes(data[pos:pos + 2], order)
            pos += 2
        elif bpp == 24:
            val = int.from_bytes(data[pos:pos + 3], order)
            pos += 3
        elif bpp == 32:
            val = int.from_bytes(data[pos:pos + 4], order)
            pos += 4
        else:
            val = 0

        r = (val >> rshift) & 0xFF
        g = (val >> gshift) & 0xFF
        b = (val >> bshift) & 0xFF

        out[idx] = b
        out[idx + 1] = g
        out[idx + 2] = r
        out[idx + 3] = 0xFF
        idx += 4

    return QImage(bytes(out), width, height, width * 4, QImage.Format.Format_RGB32).copy()


ENC_RAW, ENC_COPYRECT, ENC_TIGHT = 0, 1, 7
ENC_DESKTOP_SIZE = -223
ENC_RICH_CURSOR = -239
ENC_COMPRESS_LEVEL_1 = -255  # nivel de compresión 1: de sobra en un socket local
ENC_EXT_SIZE = -308
ENC_EXT_CLIPBOARD = -1063131698  # 0xC0A1E5CE
CLIP_TEXT = 1
CLIP_CAPS, CLIP_REQUEST, CLIP_NOTIFY, CLIP_PROVIDE = 1 << 24, 1 << 25, 1 << 27, 1 << 28
CLIP_LIMIT = 4 * 1024 * 1024


def _padded(data: bytes, row_bytes: int, height: int) -> tuple[bytes, int]:
    """Qt quiere cada fila alineada a 32 bits."""
    stride = (row_bytes + 3) & ~3
    if stride == row_bytes:
        return data, stride
    out = bytearray(stride * height)
    for y in range(height):
        out[y * stride:y * stride + row_bytes] = data[y * row_bytes:(y + 1) * row_bytes]
    return bytes(out), stride


def _mono_image(data: bytes, width: int, height: int, colors: list[int]) -> QImage:
    buf, stride = _padded(data, (width + 7) // 8, height)
    img = QImage(buf, width, height, stride, QImage.Format.Format_Mono)
    img.setColorTable(colors)
    return img


class TightDecoder:
    """Descompresor de la codificación Tight (sin JPEG: QEMU no lo usa si no se pide calidad).

    Cada rectángulo devuelve una operación: ("fill", rgb) o ("img", QImage).
    """

    def __init__(self) -> None:
        self._streams: list = [None] * 4

    @staticmethod
    def _length(recv) -> int:
        b = recv(1)[0]
        n = b & 0x7F
        if b & 0x80:
            b = recv(1)[0]
            n |= (b & 0x7F) << 7
            if b & 0x80:
                n |= recv(1)[0] << 14
        return n

    def decode(self, recv, width: int, height: int) -> tuple:
        ctl = recv(1)[0]
        for i in range(4):
            if ctl & (1 << i):
                self._streams[i] = None
        kind = ctl >> 4
        if kind == 8:  # relleno de color liso
            r, g, b = recv(3)
            return "fill", (r << 16) | (g << 8) | b
        if kind in (9, 10):  # JPEG / PNG
            data = bytes(recv(self._length(recv)))
            img = QImage.fromData(data, "JPEG" if kind == 9 else "PNG")
            return "img", img.convertToFormat(QImage.Format.Format_RGB32)
        if kind > 7:
            raise ConnectionError(f"Control Tight desconocido: {ctl:#x}")

        stream, filt = kind & 3, 0
        if kind & 4:
            filt = recv(1)[0]
        palette: list[int] = []
        if filt == 0:
            size = width * height * 3
        elif filt == 1:
            count = recv(1)[0] + 1
            raw = recv(3 * count)
            palette = [0xFF000000 | (raw[i] << 16) | (raw[i + 1] << 8) | raw[i + 2]
                       for i in range(0, 3 * count, 3)]
            size = ((width + 7) // 8) * height if count == 2 else width * height
        else:
            raise ConnectionError("Filtro Tight no soportado")

        if size < 12:  # los datos pequeños van sin comprimir
            data = bytes(recv(size))
        else:
            packed = bytes(recv(self._length(recv)))
            if self._streams[stream] is None:
                self._streams[stream] = zlib.decompressobj()
            data = self._streams[stream].decompress(packed)
            if len(data) != size:
                raise ConnectionError("Rectángulo Tight corrupto")

        if filt == 0:
            buf, stride = _padded(data, width * 3, height)
            img = QImage(buf, width, height, stride, QImage.Format.Format_RGB888)
        elif len(palette) == 2:
            img = _mono_image(data, width, height, palette)
        else:
            buf, stride = _padded(data, width, height)
            img = QImage(buf, width, height, stride, QImage.Format.Format_Indexed8)
            img.setColorTable(palette)
        return "img", img.convertToFormat(QImage.Format.Format_RGB32)  # copia: libera el búfer


def rich_cursor(pixels: bytes, mask: bytes, width: int, height: int) -> QImage:
    """Cursor del invitado: píxeles (32 bpp) + máscara de 1 bit."""
    img = QImage(pixels, width, height, width * 4, QImage.Format.Format_RGB32)
    img = img.convertToFormat(QImage.Format.Format_ARGB32)
    alpha = _mono_image(mask, width, height, [0xFF000000, 0xFFFFFFFF])
    img.setAlphaChannel(alpha.convertToFormat(QImage.Format.Format_Grayscale8))
    return img


class RfbClientThread(QThread):
    connected_signal = Signal(int, int)
    batch_ready = Signal(object)  # lista de operaciones de una actualización de pantalla
    cursor_changed = Signal(QImage, int, int)  # forma del cursor del invitado y su punto activo
    size_changed = Signal(int, int)
    disconnected_signal = Signal(str)
    error_signal = Signal(str)
    clipboard_received = Signal(str)
    resize_supported = Signal()

    def __init__(self, host: str, port: int, parent=None, sock: Optional[socket.socket] = None,
                 unix_path: str = "") -> None:
        super().__init__(parent)
        self.host = host
        self.port = port
        self._stop = False
        self.unix_path = unix_path  # VNC de las máquinas clásicas: socket Unix privado, sin puerto TCP
        self._sock: Optional[socket.socket] = sock  # ya conectado (máquinas protegidas: descriptor de libvirt)
        self._send_lock = threading.Lock()
        self._width = 0
        self._height = 0
        self._bpp = 32
        self._big_endian = 0
        self._rshift = 16
        self._gshift = 8
        self._bshift = 0
        self._clip_ready = False  # QEMU confirmó la extensión de portapapeles
        self._clip_text = ""
        self._screen = None  # (id, flags) si el servidor admite cambiar el tamaño
        self._tight = TightDecoder()
        self._ack = threading.Event()  # la interfaz ya pintó lo último
        self._ack.set()

    def set_desktop_size(self, width: int, height: int) -> None:
        if self._screen:
            screen, flags = self._screen
            self._send_all(struct.pack(">BxHHBxIHHHHI", 251, width, height, 1,
                                       screen, 0, 0, width, height, flags))

    def set_clipboard(self, text: str) -> None:
        """Anuncia texto del anfitrión; QEMU lo pedirá cuando el invitado lo necesite."""
        self._clip_text = text
        if self._clip_ready and text:
            self._send_clip(CLIP_NOTIFY | CLIP_TEXT)

    def _send_clip(self, flags: int, data: bytes = b"") -> None:
        payload = struct.pack(">I", flags) + data
        self._send_all(struct.pack(">BxxxI", 6, -len(payload) & 0xFFFFFFFF) + payload)

    def _handle_clipboard(self, payload: bytes) -> None:
        flags = struct.unpack(">I", payload[:4])[0]
        if flags & CLIP_CAPS:
            self._clip_ready = True
            if self._clip_text:
                self._send_clip(CLIP_NOTIFY | CLIP_TEXT)
        elif flags & CLIP_NOTIFY and flags & CLIP_TEXT:
            self._send_clip(CLIP_REQUEST | CLIP_TEXT)
        elif flags & CLIP_REQUEST and flags & CLIP_TEXT:
            raw = self._clip_text.replace("\n", "\r\n").encode() + b"\0"
            self._send_clip(CLIP_PROVIDE | CLIP_TEXT,
                            zlib.compress(struct.pack(">I", len(raw)) + raw))
        elif flags & CLIP_PROVIDE and flags & CLIP_TEXT:
            data = zlib.decompressobj().decompress(payload[4:], CLIP_LIMIT)
            if len(data) >= 4:
                size = struct.unpack(">I", data[:4])[0]
                text = data[4:4 + size].rstrip(b"\0").decode("utf-8", "replace")
                self.clipboard_received.emit(text.replace("\r\n", "\n"))

    def ack(self) -> None:
        self._ack.set()

    def stop(self) -> None:
        self._stop = True
        self._ack.set()
        with self._send_lock:
            if self._sock:
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            if self._stop:
                raise ConnectionError("Detenido")
            count = self._sock.recv_into(view[got:], n - got)
            if not count:
                raise ConnectionError("Conexión VNC cerrada")
            got += count
        return buf

    def _send_all(self, data: bytes) -> None:
        with self._send_lock:
            if self._sock and not self._stop:
                try:
                    self._sock.sendall(data)
                except OSError:
                    pass

    def send_pointer(self, mask: int, x: int, y: int) -> None:
        x = max(0, min(x, 65535))
        y = max(0, min(y, 65535))
        self._send_all(struct.pack(">BBHH", 5, mask & 0xFF, x, y))

    def send_key(self, down: bool, keysym: int) -> None:
        if keysym <= 0:
            return
        self._send_all(struct.pack(">BBxxI", 4, 1 if down else 0, keysym))

    def _request_update(self, incremental: bool) -> None:
        if self._width > 0 and self._height > 0:
            self._send_all(
                struct.pack(
                    ">BBHHHH",
                    3,
                    1 if incremental else 0,
                    0,
                    0,
                    self._width,
                    self._height,
                )
            )

    def run(self) -> None:
        deadline = time.time() + 12.0
        while not self._sock and not self._stop and time.time() < deadline:
            try:
                if self.unix_path:
                    candidate = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    candidate.settimeout(0.4)
                    try:
                        candidate.connect(self.unix_path)
                    except OSError:
                        candidate.close()
                        raise
                    self._sock = candidate
                else:
                    self._sock = socket.create_connection((self.host, self.port), timeout=0.4)
                break
            except OSError:
                time.sleep(0.15)

        if not self._sock:
            if not self._stop:
                self.error_signal.emit("No se pudo conectar al servidor VNC de QEMU")
                self.disconnected_signal.emit("Sin conexión VNC")
            return

        try:
            self._sock.settimeout(None)
            if self._sock.family in (socket.AF_INET, socket.AF_INET6):
                self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)

            # Handshake RFB 3.8
            server_ver = self._recv_exact(12)
            if not server_ver.startswith(b"RFB "):
                raise ConnectionError("Respuesta VNC inválida")
            self._send_all(b"RFB 003.008\n")

            n_sec = self._recv_exact(1)[0]
            if n_sec == 0:
                reason_len = struct.unpack(">I", self._recv_exact(4))[0]
                reason = self._recv_exact(reason_len).decode("utf-8", "replace")
                raise ConnectionError(f"VNC rechazó la conexión: {reason}")

            sec_types = self._recv_exact(n_sec)
            if 1 not in sec_types:
                raise ConnectionError("El servidor VNC requiere autenticación no soportada")

            self._send_all(b"\x01")  # Security type None
            sec_result = struct.unpack(">I", self._recv_exact(4))[0]
            if sec_result != 0:
                raise ConnectionError("Fallo de seguridad VNC")

            # ClientInit: shared = 1
            self._send_all(b"\x01")

            # ServerInit
            self._width, self._height = struct.unpack(">HH", self._recv_exact(4))
            pf = self._recv_exact(16)
            (
                self._bpp,
                _depth,
                self._big_endian,
                _true_colour,
                _rmax,
                _gmax,
                _bmax,
                self._rshift,
                self._gshift,
                self._bshift,
            ) = struct.unpack(">BBBBHHHBBB", pf[:13])

            name_len = struct.unpack(">I", self._recv_exact(4))[0]
            if name_len > 0:
                self._recv_exact(name_len)

            self.connected_signal.emit(self._width, self._height)
            self.size_changed.emit(self._width, self._height)

            # Forzar SetPixelFormat: 32bpp RGB888 little-endian
            self._send_all(
                b"\x00\x00\x00\x00"
                + struct.pack(
                    ">BBBBHHHBBBxxx",
                    32, 24, 0, 1, 255, 255, 255, 16, 8, 0
                )
            )
            self._bpp = 32
            self._big_endian = 0
            self._rshift = 16
            self._gshift = 8
            self._bshift = 0

            # SetEncodings: Tight y CopyRect (rápidas), Raw de respaldo, tamaño, portapapeles y cursor
            encodings = (ENC_TIGHT, ENC_COPYRECT, ENC_RAW, ENC_DESKTOP_SIZE, ENC_EXT_SIZE,
                         ENC_EXT_CLIPBOARD, ENC_RICH_CURSOR, ENC_COMPRESS_LEVEL_1)
            self._send_all(struct.pack(">BxH" + "i" * len(encodings), 2, len(encodings), *encodings))

            # Petición inicial completa
            self._request_update(incremental=False)

            while not self._stop:
                msg_type = self._recv_exact(1)[0]

                if msg_type == 0:  # FramebufferUpdate
                    num_rects = struct.unpack(">xH", self._recv_exact(3))[0]
                    size_changed_now = False
                    first_ext = False
                    ops: list = []

                    def flush() -> None:
                        if ops:
                            self.batch_ready.emit(list(ops))
                            ops.clear()

                    for _ in range(num_rects):
                        rx, ry, rw, rh, enc = struct.unpack(">HHHHi", self._recv_exact(12))

                        if enc == ENC_TIGHT:
                            if rw > 0 and rh > 0:
                                kind, value = self._tight.decode(self._recv_exact, rw, rh)
                                ops.append(("fill", rx, ry, rw, rh, value) if kind == "fill"
                                           else ("img", rx, ry, value))

                        elif enc == ENC_COPYRECT:
                            sx, sy = struct.unpack(">HH", self._recv_exact(4))
                            ops.append(("copy", rx, ry, rw, rh, sx, sy))

                        elif enc == ENC_RAW:
                            if rw <= 0 or rh <= 0:
                                continue
                            row_bytes = rw * (self._bpp // 8)
                            data = self._recv_exact(row_bytes * rh)
                            img = raw_to_qimage(
                                data,
                                rw,
                                rh,
                                self._bpp,
                                self._big_endian,
                                self._rshift,
                                self._gshift,
                                self._bshift,
                            )
                            ops.append(("img", rx, ry, img))

                        elif enc == ENC_RICH_CURSOR:
                            pixels = self._recv_exact(rw * rh * 4)
                            mask = self._recv_exact(((rw + 7) // 8) * rh)
                            flush()
                            if rw > 0 and rh > 0:
                                self.cursor_changed.emit(rich_cursor(bytes(pixels), bytes(mask), rw, rh), rx, ry)
                            else:
                                self.cursor_changed.emit(QImage(), 0, 0)

                        elif enc == ENC_EXT_SIZE:
                            flush()
                            count = struct.unpack(">Bxxx", self._recv_exact(4))[0]
                            screens = self._recv_exact(16 * count)
                            if count:
                                values = struct.unpack(">IHHHHI", screens[:16])
                                first_ext = self._screen is None
                                self._screen = (values[0], values[5])
                            # rx: quién lo pidió; ry: error (0 = correcto)
                            if (rx != 1 or ry == 0) and rw > 0 and rh > 0 and (rw, rh) != (self._width, self._height):
                                self._width, self._height = rw, rh
                                size_changed_now = True
                                self.size_changed.emit(rw, rh)
                            if first_ext:
                                self.resize_supported.emit()

                        elif enc == ENC_DESKTOP_SIZE:  # QEMU usa rw/rh; la especificación usa rx/ry
                            flush()
                            new_w = rx if rx > 0 else rw
                            new_h = ry if ry > 0 else rh
                            if new_w > 0 and new_h > 0:
                                self._width, self._height = new_w, new_h
                                size_changed_now = True
                                self.size_changed.emit(new_w, new_h)

                        else:
                            raise ConnectionError(f"Codificación VNC no soportada: {enc}")

                    if self._stop:
                        break

                    if ops:
                        # No pedir más hasta que la interfaz haya pintado esto: evita acumular fotogramas
                        self._ack.clear()
                        flush()
                        self._ack.wait(0.25)
                    self._request_update(incremental=not size_changed_now)

                elif msg_type == 1:  # SetColourMapEntries
                    _first = struct.unpack(">xH", self._recv_exact(3))[0]
                    num_colours = struct.unpack(">H", self._recv_exact(2))[0]
                    self._recv_exact(num_colours * 6)

                elif msg_type == 2:  # Bell
                    pass

                elif msg_type == 3:  # ServerCutText
                    self._recv_exact(3)
                    length = struct.unpack(">i", self._recv_exact(4))[0]
                    if abs(length) > CLIP_LIMIT:
                        raise ConnectionError("Portapapeles demasiado grande")
                    payload = self._recv_exact(abs(length))
                    if length <= -4:  # formato extendido
                        self._handle_clipboard(payload)
                else:
                    raise ConnectionError(f"Mensaje RFB desconocido: {msg_type}")

        except Exception as e:
            if not self._stop:
                self.error_signal.emit(str(e))
        finally:
            was_stopped = self._stop
            self.stop()
            if not was_stopped:
                self.disconnected_signal.emit("Desconectado")
