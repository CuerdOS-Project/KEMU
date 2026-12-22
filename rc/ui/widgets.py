"""Controles pequeños compartidos."""

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QSlider, QSpinBox, QVBoxLayout, QWidget,
)

from rc.ui.icons import icon, pixmap


def combo(options: dict, current: str) -> QComboBox:
    box = QComboBox()
    for value, label in options.items():
        box.addItem(label, value)
    box.setCurrentIndex(max(0, box.findData(current)))
    return box


def os_combo(options: dict, current: str) -> QComboBox:
    """Selector de sistema operativo con el logo de cada uno."""
    box = combo(options, current)
    box.setIconSize(QSize(20, 20))
    for index in range(box.count()):
        box.setItemIcon(index, icon(f"os-{box.itemData(index)}"))
    return box


def spin(value: int, low: int, high: int, suffix: str = "") -> QSpinBox:
    box = QSpinBox()
    box.setRange(low, high)
    box.setValue(value)
    box.setSuffix(suffix)
    return box


class SliderSpin(QWidget):
    """Control deslizante y cuadro numérico sincronizados."""

    valueChanged = Signal(int)

    def __init__(self, value: int, low: int, high: int, suffix: str = "", slider_high: int | None = None,
                 step: int = 1) -> None:
        super().__init__()
        self.slider_high = min(high, slider_high or high)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(low, self.slider_high)
        self.slider.setSingleStep(step)
        self.slider.setPageStep(step * 4)
        self.box = spin(value, low, high, suffix)
        self.box.setSingleStep(step)
        self.slider.setValue(min(value, self.slider_high))
        self.slider.valueChanged.connect(self._from_slider)
        self.box.valueChanged.connect(self._from_box)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.slider, 1)
        layout.addWidget(self.box)

    def _from_slider(self, value: int) -> None:
        self.box.setValue(value)

    def _from_box(self, value: int) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(min(value, self.slider_high))
        self.slider.blockSignals(False)
        self.valueChanged.emit(value)

    def value(self) -> int:
        return self.box.value()

    def setValue(self, value: int) -> None:
        self.box.setValue(value)


class ZoneSlider(QSlider):
    """Deslizador con zonas sobre el groove: verde hasta la mitad del anfitrión, ámbar hasta tres cuartos, rojo después."""

    MARGIN = 9

    def __init__(self, low: int, high: int, host: int) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.setRange(low, high)
        self.host = max(1, host)
        self.setMinimumHeight(30)
        self.setStyleSheet(
            "QSlider::groove:horizontal{height:10px;background:transparent;}"
            "QSlider::handle:horizontal{width:16px;height:16px;margin:-4px 0;border-radius:9px;"
            "background:palette(base);border:2px solid palette(text);}"
            "QSlider::handle:horizontal:disabled{border-color:palette(mid);}")

    def _x(self, value: float, groove: QRectF) -> float:
        span = max(1, self.maximum() - self.minimum())
        return groove.left() + groove.width() * (min(max(value, self.minimum()), self.maximum()) - self.minimum()) / span

    def paintEvent(self, event) -> None:
        groove = QRectF(self.MARGIN, self.height() / 2 - 5, self.width() - 2 * self.MARGIN, 10)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(groove, 5, 5)
        painter.setClipPath(clip)
        bounds = (self.minimum(), self.host * 0.5, self.host * 0.75, self.maximum())
        colors = ("#2e9e5b", "#d99a1e", "#cc3b3b")
        if not self.isEnabled():
            painter.setOpacity(0.4)
        for start, end, color in zip(bounds, bounds[1:], colors):
            if end > start:
                left, right = self._x(start, groove), self._x(end, groove)
                painter.fillRect(QRectF(left, groove.top(), right - left, groove.height()), QColor(color))
        painter.end()
        super().paintEvent(event)


class ResourcePicker(QWidget):
    """Deslizador por zonas, cuadro numérico, límites y un aviso que explica la zona actual."""

    valueChanged = Signal(int)

    def __init__(self, value: int, low: int, high: int, host: int, suffix: str, step: int = 1) -> None:
        super().__init__()
        self.slider = ZoneSlider(low, high, host)
        self.slider.setSingleStep(step)
        self.slider.setPageStep(step * 4)
        self.box = spin(value, low, high, suffix)
        self.box.setSingleStep(step)
        self.slider.setValue(value)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.slider.valueChanged.connect(self.box.setValue)
        self.box.valueChanged.connect(self._from_box)
        bounds = QHBoxLayout()
        bounds.setContentsMargins(ZoneSlider.MARGIN, 0, ZoneSlider.MARGIN, 0)
        for text, align in ((f"{low}{suffix}", Qt.AlignmentFlag.AlignLeft), (f"{high}{suffix}", Qt.AlignmentFlag.AlignRight)):
            label = QLabel(text)
            label.setEnabled(False)
            bounds.addWidget(label, 1, align)
        track = QVBoxLayout()
        track.setSpacing(0)
        track.addWidget(self.slider)
        track.addLayout(bounds)
        row = QHBoxLayout()
        row.addLayout(track, 1)
        row.addWidget(self.box, 0, Qt.AlignmentFlag.AlignTop)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(row)
        layout.addWidget(self.note)

    def _from_box(self, value: int) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(value)
        self.slider.blockSignals(False)
        self.valueChanged.emit(value)

    def set_note(self, text: str, level: str) -> None:
        color = {"ok": "#2e9e5b", "warn": "#b9770e", "bad": "#cc3b3b"}[level]
        self.note.setStyleSheet(f"color:{color};")
        self.note.setText(text)

    def value(self) -> int:
        return self.box.value()

    def setValue(self, value: int) -> None:
        self.box.setValue(value)

    def maximum(self) -> int:
        return self.box.maximum()


class Card(QFrame):
    """Tarjeta con icono, título, descripción y un control a la derecha; `body` admite filas extra."""

    def __init__(self, icon_name: str, title: str, text: str = "", control: QWidget | None = None) -> None:
        super().__init__()
        self.setObjectName("card")
        self.setStyleSheet("#card{border:1px solid palette(mid);border-radius:8px;}")
        picture = QLabel()
        picture.setPixmap(pixmap(icon_name, 28))
        picture.setFixedSize(32, 32)
        picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = QLabel(f"<b>{title.replace('&', '&amp;')}</b>")
        self.text = QLabel(text)
        self.text.setWordWrap(True)
        self.text.setEnabled(False)
        self.text.setVisible(bool(text))
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(self.title)
        names.addWidget(self.text)
        header = QHBoxLayout()
        header.addWidget(picture)
        header.addLayout(names, 1)
        if control is not None:
            header.addWidget(control)
        self.body = QVBoxLayout()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.addLayout(header)
        outer.addLayout(self.body)

    def set_text(self, text: str) -> None:
        self.text.setText(text)
        self.text.setVisible(bool(text))
