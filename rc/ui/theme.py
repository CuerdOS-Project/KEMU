"""Colores del tema: el color de énfasis nativo de Qt 6 y utilidades para que se vea bien en claro y oscuro."""

from PySide6.QtGui import QColor, QGuiApplication, QPalette


def accent() -> QColor:
    """Color de énfasis nativo de Qt 6 (QPalette.Accent); si el estilo no lo define, el de selección."""
    palette = QGuiApplication.palette()
    color = palette.color(QPalette.ColorRole.Accent)
    if not color.isValid() or color.alpha() == 0:
        color = palette.color(QPalette.ColorRole.Highlight)
    return QColor(color)


def _luminance(color: QColor) -> float:
    def channel(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * channel(color.redF()) + 0.7152 * channel(color.greenF()) + 0.0722 * channel(color.blueF())


def contrast(a: QColor, b: QColor) -> float:
    la, lb = _luminance(a), _luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def visible_on(color: QColor, background: QColor, ratio: float = 3.0) -> QColor:
    """`color` aclarado u oscurecido lo justo para que se distinga sobre `background` (WCAG 3:1 para gráficos)."""
    result = QColor(color)
    lighten = _luminance(background) < 0.5
    for _ in range(12):
        if contrast(result, background) >= ratio:
            break
        result = result.lighter(115) if lighten else result.darker(115)
    if contrast(result, background) < ratio:  # color sin margen (p. ej. negro puro): se usa el del texto
        return QGuiApplication.palette().color(QPalette.ColorRole.WindowText)
    return result
