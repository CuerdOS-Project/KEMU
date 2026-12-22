#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Diálogo "Acerca de" reutilizable (PySide6), en un solo archivo.

Los iconos SVG van incrustados y se tiñen con la paleta activa de Qt, así que
funciona en tema claro y oscuro sin depender del tema de iconos. Sin QSS.

    from about_dialog import AboutDialog

    AboutDialog(
        parent=self, name="Mi App", version="1.0", logo="ruta/logo.svg",
        description="Qué hace mi aplicación.", website="https://ejemplo.org",
    ).exec()
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QByteArray, QRectF, QSize, QUrl
from PySide6.QtGui import (QColor, QDesktopServices, QIcon, QPainter, QPalette,
                           QPen, QPixmap)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout,
                               QLabel, QPushButton, QVBoxLayout)

_HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" '
         'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
         'stroke-linecap="round" stroke-linejoin="round">')

ICONS = {
    "version": '<path d="M3.5 12.5V4.5a1 1 0 0 1 1-1h8l8 8-9 9z"/><path d="M8 8h.01"/>',
    "license": '<path d="M12 4v16M7 20h10M5 7h14"/><path d="m5 7-3 6a3 3 0 0 0 6 0zM19 7l-3 6a3 3 0 0 0 6 0z"/>',
    "authors": '<circle cx="9" cy="8" r="3.3"/><path d="M3.5 20c0-3.3 2.5-5.7 5.5-5.7s5.5 2.4 5.5 5.7"/><path d="M15.5 5a3.3 3.3 0 0 1 0 6.2M17.5 14.8c1.9.8 3 2.7 3 5.2"/>',
    "web": '<circle cx="12" cy="12" r="8.5"/><path d="M3.7 12h16.6"/><path d="M12 3.5c2.6 2.4 4 5.4 4 8.5s-1.4 6.1-4 8.5c-2.6-2.4-4-5.4-4-8.5s1.4-6.1 4-8.5z"/>',
    "close": '<path d="M6 6l12 12M18 6 6 18"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 11v5.5"/><path d="M12 7.6v.01"/>',
}


def svg_pixmap(source: str | bytes, size: int) -> QPixmap:
    """Renderiza una ruta de archivo SVG o sus bytes, nítido en HiDPI."""
    renderer = QSvgRenderer(QByteArray(source) if isinstance(source, bytes) else source)
    if not renderer.isValid():
        return QPixmap()
    dpr = QApplication.instance().devicePixelRatio()
    pm = QPixmap(round(size * dpr), round(size * dpr))
    pm.fill(Qt.GlobalColor.transparent)
    renderer.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
    painter = QPainter(pm)
    renderer.render(painter)
    painter.end()
    pm.setDevicePixelRatio(dpr)
    return pm


def icon(name: str, color: QColor, size: int = 18) -> QIcon:
    """Icono de ICONS teñido con `color`. Sirve también fuera del diálogo."""
    svg = (_HEAD + ICONS[name] + "</svg>").replace("currentColor", color.name())
    return QIcon(svg_pixmap(svg.encode(), size))


class _PrimaryButton(QPushButton):
    """Botón relleno con el color de énfasis, pintado con QPainter."""

    def __init__(self, text: str):
        super().__init__(text)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def sizeHint(self) -> QSize:
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self.text()) + 56, max(fm.height() + 14, 30))

    def paintEvent(self, event):
        pal = self.palette()
        bg = pal.color(QPalette.ColorRole.Highlight)
        if self.isDown():
            bg = bg.darker(115)
        elif self.underMouse():
            bg = bg.lighter(110)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        border = pal.color(QPalette.ColorRole.HighlightedText if self.hasFocus()
                           else QPalette.ColorRole.Highlight)
        painter.setPen(QPen(border, 1))
        painter.setBrush(bg)
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 5, 5)
        fm = painter.fontMetrics()
        isz = self.iconSize().width()
        x = (self.width() - isz - 6 - fm.horizontalAdvance(self.text())) // 2
        self.icon().paint(painter, x, (self.height() - isz) // 2, isz, isz)
        painter.setPen(pal.color(QPalette.ColorRole.HighlightedText))
        painter.drawText(x + isz + 6, (self.height() + fm.ascent() - fm.descent()) // 2,
                         self.text())


def _separator() -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setFrameShadow(QFrame.Shadow.Sunken)
    return line


def _label(text: str, scale: float = 1.0, bold=False, italic=False,
           center=False, color: QColor | None = None) -> QLabel:
    lbl = QLabel(text)
    font = lbl.font()
    if font.pointSizeF() > 0:
        font.setPointSizeF(font.pointSizeF() * scale)
    font.setBold(bold)
    font.setItalic(italic)
    lbl.setFont(font)
    lbl.setWordWrap(True)
    if center:
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    if color is not None:
        pal = lbl.palette()
        pal.setColor(QPalette.ColorRole.WindowText, color)
        lbl.setPalette(pal)
    return lbl


class AboutDialog(QDialog):
    # Textos de la interfaz: pásalos en `texts` para traducirlos.
    TEXTS = {
        "title": "Acerca de {name}", "version": "Versión", "license": "Licencia",
        "authors": "Autores", "web": "Visitar página web", "close": "Cerrar",
    }

    def __init__(self, parent=None, *, name: str, version: str,
                 logo: str = "", description: str = "", website: str = "",
                 license: str = "GNU GPL v3.0", authors: str = "CuerdOS Dev. Team",
                 copyright: str = "© 2026 CuerdOS Project",
                 texts: dict | None = None):
        super().__init__(parent)
        t = {**self.TEXTS, **(texts or {})}
        pal = self.palette()
        text_color = pal.color(QPalette.ColorRole.WindowText)

        # Acento con luminosidad legible sobre el fondo, claro u oscuro.
        light = pal.color(QPalette.ColorRole.Window).lightness() >= 128
        h, s, _, a = pal.color(QPalette.ColorRole.Highlight).getHsl()
        accent = QColor.fromHsl(max(h, 0), s if h >= 0 else 0, 95 if light else 190, a)

        self.setWindowTitle(t["title"].format(name=name))
        self.setWindowIcon(icon("info", accent, 32))
        self.setFixedWidth(460)
        self.setModal(True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        head = QVBoxLayout()
        head.setContentsMargins(28, 24, 28, 16)
        head.setSpacing(2)
        if logo:
            pm = (svg_pixmap(logo, 80) if logo.lower().endswith(".svg")
                  else QIcon(logo).pixmap(80, 80))
            if not pm.isNull():
                lbl = QLabel()
                lbl.setPixmap(pm)
                lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                head.addWidget(lbl)
                head.addSpacing(6)
        head.addWidget(_label(name, 1.7, bold=True, center=True))
        head.addWidget(_label(copyright, 0.9, center=True, color=accent))
        outer.addLayout(head)
        outer.addWidget(_separator())

        body = QVBoxLayout()
        body.setContentsMargins(40, 16, 40, 16)
        body.setSpacing(10)
        label_width = self.fontMetrics().horizontalAdvance("M" * 10)
        for key, value in (("version", version), ("license", license),
                           ("authors", authors)):
            row = QHBoxLayout()
            row.setSpacing(12)
            ic = QLabel()
            ic.setPixmap(icon(key, accent).pixmap(18, 18))
            row.addWidget(ic)
            title = _label(t[key], bold=True)
            title.setMinimumWidth(label_width)
            row.addWidget(title)
            row.addWidget(_label(value), 1)
            body.addLayout(row)
        if description:
            body.addSpacing(6)
            body.addWidget(_label(
                description, 0.9, italic=True, center=True,
                color=pal.color(QPalette.ColorRole.PlaceholderText)))
        outer.addLayout(body)
        outer.addWidget(_separator())

        foot = QHBoxLayout()
        foot.setContentsMargins(24, 12, 24, 14)
        foot.addStretch(1)
        if website:
            web = _PrimaryButton(t["web"])
            web.setIcon(icon("web", pal.color(QPalette.ColorRole.HighlightedText)))
            web.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(website)))
            web.setAutoDefault(False)
            foot.addWidget(web)
        close = QPushButton(t["close"])
        close.setIcon(icon("close", text_color))
        close.clicked.connect(self.accept)
        close.setDefault(True)
        foot.addWidget(close)
        outer.addLayout(foot)


if __name__ == "__main__":
    import sys
    app = QApplication(sys.argv)
    AboutDialog(name="Mi App", version="1.0",
                description="Descripción breve de la aplicación.",
                website="https://example.org").exec()
