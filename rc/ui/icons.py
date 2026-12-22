"""Iconos propios. Los de ~/.kemu/iconos/ (.svg o .webp) tienen prioridad."""

from pathlib import Path

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

from rc.core.settings import CONFIG_DIR

RC_DIR = Path(__file__).resolve().parents[1]  # carpeta rc/ en la raíz del proyecto
SVG_DIR = RC_DIR / "svg"
IMG_DIR = RC_DIR / "img"


def _candidates(name: str):
    for folder in (CONFIG_DIR / "iconos", IMG_DIR, SVG_DIR):
        for ext in (".svg", ".webp", ".png"):
            yield folder / f"{name}{ext}"


def pixmap(name: str, size: int = 64) -> QPixmap:
    path = next((p for p in _candidates(name) if p.exists()), None)
    result = QPixmap(size, size)
    result.fill(Qt.GlobalColor.transparent)
    if path is None:
        return result
    if path.suffix == ".svg":
        color = QApplication.palette().color(QPalette.ColorRole.WindowText).name()
        data = path.read_text(encoding="utf-8").replace("currentColor", color)
        painter = QPainter(result)
        QSvgRenderer(QByteArray(data.encode())).render(painter)
        painter.end()
        return result
    image = QPixmap(str(path))
    if image.isNull():
        return result
    return image.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)


def icon(name: str) -> QIcon:
    return QIcon(pixmap(name))
