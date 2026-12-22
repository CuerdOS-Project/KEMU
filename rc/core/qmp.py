"""Cliente QMP (control de QEMU por socket)."""

import json
import socket
from pathlib import Path
from typing import Optional


def qmp_command(
    socket_path: str,
    execute: str,
    arguments: Optional[dict] = None,
    timeout: float = 1.5,
) -> dict:
    if not Path(socket_path).exists():
        raise ConnectionError("El socket QMP no existe")

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(socket_path)
        f = sock.makefile("rwb", buffering=0)

        greeting = f.readline()
        if not greeting:
            raise ConnectionError("QMP no envió saludo")

        f.write(b'{"execute":"qmp_capabilities"}\n')
        f.readline()

        cmd = {"execute": execute}
        if arguments:
            cmd["arguments"] = arguments
        f.write((json.dumps(cmd) + "\n").encode())

        while True:
            line = f.readline()
            if not line:
                raise ConnectionError("Conexión QMP cerrada")
            resp = json.loads(line)
            if "return" in resp or "error" in resp:
                return resp
