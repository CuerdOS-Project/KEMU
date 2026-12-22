"""Custodia externa y estados de integridad de manifiestos KEMU."""

import hashlib
import json
import os
import re
import time
from pathlib import Path

from rc.core.secure_storage import ensure_private_dir, file_lock, read_private_text, write_private_text

UNADOPTED = "UNADOPTED"
CORRUPT_MANIFEST = "CORRUPT_MANIFEST"
HASH_MISMATCH = "HASH_MISMATCH"
BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"
ADOPTED = "ADOPTED"
_VOLATILE = re.compile(r"^(created|updated|saved|last[_-]|timestamp|history)", re.I)


def canonical_data(data: dict) -> dict:
    """Normaliza claves/espacios y omite campos de estado que no son identidad."""
    def clean(value):
        if isinstance(value, dict):
            return {str(k).strip(): clean(v) for k, v in sorted(value.items())
                    if not _VOLATILE.match(str(k).strip())}
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, str):
            # No compactar espacios internos: pueden ser parte de una ruta válida.
            # JSON canónico ya elimina diferencias de saltos/indentación estructural.
            return value.strip()
        return value
    return clean(dict(data))


def digest(data: dict) -> str:
    payload = json.dumps(canonical_data(data), ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    if not base.is_absolute():  # la especificación XDG exige rutas absolutas
        base = Path.home() / ".local" / "state"
    return base / "kemu" / "manifests"


_SAFE_UID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def record_path(uid: str) -> Path:
    base = state_dir().resolve()
    if not isinstance(uid, str) or not _SAFE_UID_RE.fullmatch(uid):
        raise ValueError("UID invalido para manifiesto: " + repr(uid))
    resolved = (base / f"{uid}.json").resolve()
    if resolved.parent != base:
        raise ValueError("Ruta de manifiesto fuera de state_dir: " + str(resolved))
    return resolved

def adopt(uid: str, data: dict) -> None:
    ensure_private_dir(state_dir())
    write_private_text(record_path(uid), json.dumps({"version": 1, "uid": uid,
                                                     "digest": digest(data)}, indent=2))


def validate(uid: str, data: dict) -> str:
    try:
        path = record_path(uid)
    except ValueError:
        return CORRUPT_MANIFEST
    if not os.path.lexists(path):
        return UNADOPTED
    try:
        record = json.loads(read_private_text(path))
        if record.get("uid") != uid or not isinstance(record.get("digest"), str):
            return CORRUPT_MANIFEST
    except (OSError, ValueError, TypeError, RecursionError):
        return CORRUPT_MANIFEST
    return ADOPTED if record["digest"] == digest(data) else HASH_MISMATCH


def record_event(uid: str, event: str, backend: str) -> None:
    """Registra solo UUID, evento, backend y hora; conserva las últimas 32 entradas."""
    directory = ensure_private_dir(state_dir())
    path = directory / "lifecycle.json"
    with file_lock(directory / "lifecycle.lock"):  # lectura-modificación-escritura entre procesos
        try:
            entries = json.loads(read_private_text(path)) if os.path.lexists(path) else []
            if not isinstance(entries, list):
                entries = []
        except (OSError, ValueError, TypeError, RecursionError):
            entries = []
        entries.append({"uid": str(uid)[:64], "event": str(event)[:32], "backend": str(backend)[:64],
                        "at": int(time.time())})
        write_private_text(path, json.dumps(entries[-32:], indent=2))
