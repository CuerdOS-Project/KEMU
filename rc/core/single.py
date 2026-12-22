"""Una sola instancia de KEMU por usuario (con tantas máquinas virtuales como se quiera).

La primera instancia toma un bloqueo (`QLockFile`, que detecta solo los bloqueos que dejó un proceso muerto) y
escucha en un socket local. Las siguientes no abren nada: avisan a la primera, que muestra su ventana, y terminan."""

import os
import time
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from rc.core.settings import CONFIG_DIR

_NOTIFY_SECONDS = 3.0


class SingleInstance(QObject):
    activated = Signal()  # otra copia de KEMU se intentó abrir: hay que traer la ventana al frente

    def __init__(self) -> None:
        super().__init__()
        uid = os.getuid() if hasattr(os, "getuid") else "user"
        self._name = f"kemu-{uid}"
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        self._lock = QLockFile(str(CONFIG_DIR / "kemu.lock"))
        self._lock.setStaleLockTime(0)  # solo es obsoleto si su proceso ya no existe
        self._server: QLocalServer | None = None

    def acquire(self) -> bool:
        """True si esta es la instancia principal. False si ya había otra (y se le avisó)."""
        if self._lock.tryLock(100):
            QLocalServer.removeServer(self._name)  # resto de un cierre brusco
            server = QLocalServer(self)
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            if server.listen(self._name):
                server.newConnection.connect(self._on_connection)
                self._server = server
            return True
        self._notify_primary()
        return False

    def release(self) -> None:
        if self._server:
            self._server.close()
        self._lock.unlock()

    def _notify_primary(self) -> None:
        # La principal puede estar arrancando y aún no escuchar: se reintenta unos segundos
        deadline = time.monotonic() + _NOTIFY_SECONDS
        while time.monotonic() < deadline:
            socket = QLocalSocket()
            socket.connectToServer(self._name)
            if socket.waitForConnected(300):
                socket.write(b"show\n")
                socket.waitForBytesWritten(1000)
                socket.disconnectFromServer()
                return
            time.sleep(0.1)

    def _on_connection(self) -> None:
        while self._server and self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            socket.readyRead.connect(lambda s=socket: (s.readAll(), self.activated.emit()))
            socket.disconnected.connect(socket.deleteLater)
