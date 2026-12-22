"""Helpers for private per-user KEMU state and runtime files.

Todas las operaciones validan el objeto que realmente se abrió (fstat sobre el descriptor), no la
ruta: así un intercambio por un enlace simbólico entre la comprobación y el uso no tiene efecto.
"""

import errno
import fcntl
import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path

MAX_TEXT_BYTES = 8 * 1024 * 1024
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC


class UnsafeStorageError(PermissionError):
    """Raised when KEMU state is not owned by the current user or is a symlink."""


def _open(path: Path, flags: int, mode: int = 0o600, dir_fd: int | None = None) -> int:
    try:
        return os.open(path, flags, mode, dir_fd=dir_fd)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.ENXIO):
            raise UnsafeStorageError(f"Ruta privada no segura (enlace simbólico o tipo inesperado): {path}") from error
        raise


def _check(info: os.stat_result, path: Path, directory: bool = False) -> None:
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not kind_ok:
        raise UnsafeStorageError(f"La ruta privada no es un {'directorio' if directory else 'archivo regular'}: {path}")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise UnsafeStorageError(f"La ruta no pertenece al usuario actual: {path}")


def ensure_private_dir(path: str | Path) -> Path:
    """Create a directory owned by this user with no group/other permissions."""
    target = Path(path).expanduser()
    try:
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
    except FileExistsError:
        pass  # no es un directorio: la apertura de abajo lo rechaza con un error claro
    fd = _open(target, _DIR_FLAGS)
    try:
        info = os.fstat(fd)
        _check(info, target, directory=True)
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return target


def read_private_text(path: str | Path, encoding: str = "utf-8", max_bytes: int = MAX_TEXT_BYTES) -> str:
    """Read an owned regular file (never through a symlink), tightening its permissions."""
    target = Path(path).expanduser()
    fd = _open(target, _READ_FLAGS)
    try:
        info = os.fstat(fd)
        _check(info, target)  # antes de fdopen: un directorio o FIFO se rechaza con un error propio
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as stream:
        if info.st_size > max_bytes:
            raise UnsafeStorageError(f"El archivo supera el tamaño permitido ({max_bytes} bytes): {target}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(stream.fileno(), 0o600)
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise UnsafeStorageError(f"El archivo supera el tamaño permitido ({max_bytes} bytes): {target}")
    return data.decode(encoding)


def write_private_bytes(path: str | Path, data: bytes) -> None:
    """Atomically replace a file with mode 0600. Temporary file lives in the same directory."""
    target = Path(path).expanduser()
    parent = ensure_private_dir(target.parent)
    dir_fd = _open(parent, _DIR_FLAGS)
    try:
        _check(os.fstat(dir_fd), parent, directory=True)
        temporary = f".{target.name}.{secrets.token_hex(8)}.tmp"
        fd = _open(Path(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
                   0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def write_private_text(path: str | Path, text: str, encoding: str = "utf-8") -> None:
    write_private_bytes(path, text.encode(encoding))


@contextmanager
def file_lock(path: str | Path):
    """Exclusive advisory lock for read-modify-write cycles shared between processes."""
    target = Path(path).expanduser()
    ensure_private_dir(target.parent)
    fd = _open(target, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | _CLOEXEC, 0o600)
    try:
        _check(os.fstat(fd), target)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # al cerrar se libera el bloqueo


def open_private_log(path: str | Path) -> int:
    """Descriptor de escritura para un log 0600, sin seguir enlaces simbólicos."""
    target = Path(path).expanduser()
    fd = _open(target, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | _CLOEXEC, 0o600)
    try:
        _check(os.fstat(fd), target)
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def runtime_dir() -> Path:
    """Return a private location for QMP sockets, preferring XDG_RUNTIME_DIR."""
    candidates = []
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        base = Path(xdg).expanduser()
        try:
            info = base.lstat()
            if (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                    and (not hasattr(os, "getuid") or info.st_uid == os.getuid())
                    and (stat.S_IMODE(info.st_mode) & 0o077) == 0):
                candidates.append(base / "kemu")
        except OSError:
            pass
    candidates.append(Path.home() / ".cache" / "kemu" / "run")
    for candidate in candidates:
        try:
            return ensure_private_dir(candidate)
        except (OSError, UnsafeStorageError):
            continue
    raise UnsafeStorageError("No se pudo crear un directorio privado para los sockets de KEMU.")


def make_private_file(path: str | Path) -> None:
    """Tighten permissions on an existing regular file owned by the current user."""
    target = Path(path)
    fd = _open(target, _READ_FLAGS)
    try:
        _check(os.fstat(fd), target)
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
