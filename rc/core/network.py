"""Información de red del anfitrión."""

import errno
import json
import socket
import subprocess
from pathlib import Path

SYS_NET = Path("/sys/class/net")


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def host_interfaces() -> list[dict]:
    """Cada interfaz con nombre, tipo, estado, MAC y direcciones."""
    addresses: dict[str, list[str]] = {}
    try:
        out = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=5).stdout
        for item in json.loads(out or "[]"):
            addresses[item["ifname"]] = [f"{a['local']}/{a['prefixlen']}" for a in item.get("addr_info", [])]
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        pass
    result = []
    try:
        names = sorted(p.name for p in SYS_NET.iterdir())
    except OSError:
        names = []
    for name in names:
        base = SYS_NET / name
        if name == "lo":
            kind = "Loopback"
        elif (base / "bridge").is_dir():
            kind = "Puente"
        elif (base / "wireless").is_dir():
            kind = "Inalámbrica"
        elif (base / "device").exists():
            kind = "Ethernet"
        else:
            kind = "Virtual"
        result.append({"name": name, "kind": kind, "state": _read(base / "operstate") or "desconocido",
                       "mac": _read(base / "address"), "addresses": addresses.get(name, [])})
    return result


def host_bridges() -> list[str]:
    return [i["name"] for i in host_interfaces() if i["kind"] == "Puente"]


def describe(adapter: dict) -> str:
    mode = adapter["mode"]
    if mode == "bridge":
        return f"puente {adapter['bridge']}"
    if mode == "internal":
        return f"red interna «{adapter['internal']}»"
    if mode == "isolated":
        return "sin conexión"
    rules = ", ".join(f"{r['proto']} {r['host_port']}→{r['guest_port']}" for r in adapter["forwards"])
    return f"NAT ({rules})" if rules else "NAT"


def port_in_use(proto: str, ip: str, port: int) -> bool:
    """True si otro proceso ya escucha en ese puerto del anfitrión."""
    udp = proto == "udp"
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM) as sock:
            if not udp:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((ip or "0.0.0.0", port))
    except OSError as e:
        return e.errno == errno.EADDRINUSE
    return False
