"""Biblioteca de imágenes de disco: un catálogo de discos virtuales e ISOs para reutilizar.

El catálogo (library.json) vive en la carpeta de la biblioteca. Una imagen puede estar
*enlazada* (el archivo sigue donde estaba), *copiada* o *movida* a `<biblioteca>/imagenes/`.
"""

import json
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rc.core import disks
from rc.core.secure_storage import ensure_private_dir, make_private_file, read_private_text, write_private_text
from rc.core.settings import ISO_DIR, Settings
from rc.core.vm import safe_name

KINDS = {"disk": "Disco", "iso": "ISO"}
ADD_MODES = {"link": "Enlazar (dejar donde está)", "copy": "Copiar a la biblioteca",
             "move": "Mover a la biblioteca"}
USE_MODES = {"copy": "Copia independiente (recomendado)",
             "overlay": "Disco diferencial (el original no se modifica)",
             "direct": "Usar el original (los cambios se guardan en él)"}


@dataclass
class LibraryEntry:
    name: str
    path: str
    kind: str = "disk"
    note: str = ""
    fmt: str = ""  # caché de la última lectura
    virtual: int = 0  # tamaño virtual en bytes (caché)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    added: float = field(default_factory=time.time)

    @property
    def exists(self) -> bool:
        return Path(self.path).is_file()

    @property
    def actual(self) -> int:
        try:
            return Path(self.path).stat().st_size
        except OSError:
            return 0


class ImageLibrary:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.entries: list[LibraryEntry] = []
        self.load()

    # --- Persistencia --------------------------------------------------------

    @property
    def root(self) -> Path:
        return Path(self.settings.library_dir).expanduser()

    @property
    def images(self) -> Path:
        return self.root / "imagenes"

    @property
    def catalog(self) -> Path:
        return self.root / "library.json"

    def load(self) -> None:
        self.entries = []
        try:
            ensure_private_dir(self.root)
            data = json.loads(read_private_text(self.catalog))
        except (OSError, ValueError):
            return
        known = set(LibraryEntry.__dataclass_fields__)
        for item in data.get("images", []):
            try:
                self.entries.append(LibraryEntry(**{k: v for k, v in item.items() if k in known}))
            except TypeError:
                continue

    def save(self) -> None:
        ensure_private_dir(self.root)
        write_private_text(self.catalog, json.dumps({"version": 1, "images": [asdict(e) for e in self.entries]},
                                                    indent=2, ensure_ascii=False))

    # --- Consulta ------------------------------------------------------------

    def get(self, entry_id: str) -> LibraryEntry | None:
        return next((e for e in self.entries if e.id == entry_id), None)

    def find_path(self, path: str) -> LibraryEntry | None:
        try:
            real = Path(path).resolve()
        except OSError:
            return None
        for entry in self.entries:
            try:
                if Path(entry.path).resolve() == real:
                    return entry
            except OSError:
                continue
        return None

    def of_kind(self, kind: str | None) -> list[LibraryEntry]:
        return [e for e in self.entries if kind is None or e.kind == kind]

    # --- Altas y bajas -------------------------------------------------------

    def _unique_name(self, name: str) -> str:
        names = {e.name.lower() for e in self.entries}
        candidate, number = name, 2
        while candidate.lower() in names:
            candidate, number = f"{name} ({number})", number + 1
        return candidate

    def add(self, path: str, name: str = "", kind: str = "", mode: str = "link", note: str = "") -> LibraryEntry:
        source = Path(path)
        if not source.is_file():
            raise FileNotFoundError(f"No existe el archivo:\n{path}")
        existing = self.find_path(path)
        if existing:
            return existing
        kind = kind or ("iso" if disks.is_iso(path) else "disk")
        target = source
        if mode in ("copy", "move"):
            ensure_private_dir(self.images)
            target = self.images / source.name
            number = 2
            while target.exists():
                target = self.images / f"{source.stem}-{number}{source.suffix}"
                number += 1
            if shutil.disk_usage(self.images).free < source.stat().st_size and mode == "copy":
                raise OSError("No hay espacio suficiente en la carpeta de la biblioteca.")
            if mode == "copy":
                shutil.copy2(source, target)
            else:
                shutil.move(str(source), str(target))
            make_private_file(target)
        entry = LibraryEntry(self._unique_name(name or source.stem), str(target), kind, note)
        entry.fmt = "iso" if kind == "iso" else disks.disk_format(str(target))
        self.entries.append(entry)
        self.save()
        return entry

    def create_disk(self, qemu_img: str, name: str, fmt: str, gib: int, prealloc: bool = False) -> LibraryEntry:
        ensure_private_dir(self.images)
        target = self.images / f"{safe_name(name)}.{disks.default_extension(fmt)}"
        number = 2
        while target.exists():
            target = self.images / f"{safe_name(name)}-{number}.{disks.default_extension(fmt)}"
            number += 1
        disks.create_disk(qemu_img, str(target), fmt, gib, prealloc)
        make_private_file(target)
        entry = LibraryEntry(self._unique_name(name), str(target), "disk", fmt=fmt, virtual=gib * 1024 ** 3)
        self.entries.append(entry)
        self.save()
        return entry

    def remove(self, entry_id: str, delete_file: bool = False) -> None:
        entry = self.get(entry_id)
        if not entry:
            return
        self.entries.remove(entry)
        if delete_file:
            try:
                path = Path(entry.path)
                # solo se borran los archivos que la propia biblioteca guarda
                if path.resolve().is_relative_to(self.images.resolve()):
                    path.unlink(missing_ok=True)
            except OSError:
                pass
        self.save()

    def update(self, entry: LibraryEntry, **changes) -> None:
        for key, value in changes.items():
            if key == "name":
                value = value.strip() or entry.name
            setattr(entry, key, value)
        self.save()

    def scan(self, folder: Path | str) -> int:
        """Añade a la biblioteca los discos e ISOs de una carpeta que aún no estén. Devuelve cuántos."""
        added = 0
        try:
            files = sorted(Path(folder).iterdir())
        except OSError:
            return 0
        for file in files:
            if file.is_file() and (file.suffix.lower() in disks.SUFFIXES or disks.is_iso(str(file))) \
                    and not self.find_path(str(file)):
                try:
                    self.add(str(file), mode="link")
                    added += 1
                except OSError:
                    continue
        return added

    def scan_downloads(self) -> int:
        return self.scan(ISO_DIR) if ISO_DIR.is_dir() else 0

    # --- Datos del disco -----------------------------------------------------

    def refresh_info(self, entry: LibraryEntry, qemu_img: str) -> None:
        """Lee formato y tamaño virtual con qemu-img (los ISO no hacen falta)."""
        if not entry.exists:
            return
        if entry.kind == "iso":
            entry.fmt, entry.virtual = "iso", entry.actual
            return
        try:
            data = disks.info(qemu_img, entry.path)
            entry.fmt, entry.virtual = data.get("format", entry.fmt), int(data.get("virtual-size", 0))
        except (disks.QemuImgError, ValueError, KeyError):
            entry.fmt = disks.disk_format(entry.path)

    # --- Uso en una máquina ---------------------------------------------------

    def materialize(self, entry: LibraryEntry, folder: Path, qemu_img: str, mode: str = "copy",
                    on_progress=None, cancelled=lambda: False) -> str:
        """Prepara el disco de la biblioteca para una máquina y devuelve la ruta que debe usar."""
        if not entry.exists:
            raise FileNotFoundError(f"El archivo de la biblioteca no existe:\n{entry.path}")
        if mode == "direct" or entry.kind == "iso":
            return entry.path
        ensure_private_dir(folder)
        source_fmt = disks.disk_format(entry.path)
        if mode == "overlay":
            target = folder / f"{safe_name(entry.name)}-diff.qcow2"
            number = 2
            while target.exists():
                target = folder / f"{safe_name(entry.name)}-diff{number}.qcow2"
                number += 1
            disks.create_disk(qemu_img, str(target), "qcow2", 0, backing=entry.path, backing_fmt=source_fmt)
            make_private_file(target)
            return str(target)
        ext = disks.default_extension(source_fmt)
        target = folder / f"{safe_name(entry.name)}.{ext}"
        number = 2
        while target.exists():
            target = folder / f"{safe_name(entry.name)}-{number}.{ext}"
            number += 1
        result = disks.copy_disk(qemu_img, entry.path, str(target), on_progress, cancelled)
        make_private_file(result)
        return result
