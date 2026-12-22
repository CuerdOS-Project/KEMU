"""Cabecera al estilo Boxes: botones a los lados y título centrado."""

from typing import Callable

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPropertyAnimation, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QSizePolicy, QToolBar, QToolButton, QWidget,
)

from rc.ui.icons import icon


class CenteredRow(QWidget):
    """Fila con botones a los lados y un título en el centro geométrico de la barra.

    El título no entra en el layout: se coloca sobre todo el ancho, con el mismo margen a ambos lados (el del
    grupo de botones más ancho), así queda en el centro exacto aunque a un lado haya más botones que al otro."""

    GAP = 12

    def __init__(self, title: QLabel, margins: tuple[int, int, int, int]) -> None:
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.title = title
        title.setParent(self)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)  # los botones siguen recibiendo clics
        self.left = QHBoxLayout()
        self.right = QHBoxLayout()
        row = QHBoxLayout(self)
        row.setContentsMargins(*margins)
        row.addLayout(self.left)
        row.addStretch()
        row.addLayout(self.right)

    def _place(self) -> None:
        side = max(self.left.sizeHint().width(), self.right.sizeHint().width())
        margin = side + self.layout().contentsMargins().left() + self.GAP
        self.title.setGeometry(margin, 0, max(0, self.width() - 2 * margin), self.height())
        self.title.lower()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place()

    def event(self, event) -> bool:
        result = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:  # se añadieron o quitaron botones
            self._place()
        return result


class HeaderBar(QToolBar):
    def __init__(self, title: str, parent=None) -> None:
        super().__init__(parent)
        self.setMovable(False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.title = QLabel(title)
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        body = CenteredRow(self.title, (6, 4, 6, 4))
        self.left, self.right = body.left, body.right
        self.addWidget(body)


class FullscreenBar(QFrame):
    """Barra flotante: aparece al llevar el ratón arriba y se oculta sola."""

    def __init__(self, title: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAutoFillBackground(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.title = QLabel(title)
        body = CenteredRow(self.title, (8, 4, 8, 4))
        self.left, self.right = body.left, body.right
        column = QHBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(body)
        self.fade = QPropertyAnimation(self, b"pos", self)  # baja desde arriba al revelarse
        self.fade.setDuration(160)
        self.fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.timer = QTimer(self)
        self.timer.setInterval(2500)
        self.timer.timeout.connect(self._maybe_hide)
        self.hide()

    def reveal(self) -> None:
        height = self.sizeHint().height()
        was_hidden = not self.isVisible()
        self.setGeometry(0, 0, self.parentWidget().width(), height)
        self.show()
        self.raise_()
        if was_hidden:
            self.fade.stop()
            self.fade.setStartValue(QPoint(0, -height))
            self.fade.setEndValue(QPoint(0, 0))
            self.fade.start()
        self.timer.start()

    def dismiss(self) -> None:
        self.timer.stop()
        self.hide()

    def _maybe_hide(self) -> None:
        if not self.underMouse() and not QApplication.activePopupWidget():
            self.dismiss()


def button(name: str, tip: str, slot: Callable | None = None,
           menu: QMenu | None = None) -> QToolButton:
    b = QToolButton()
    b.setIcon(icon(name))
    b.setToolTip(tip)
    b.setAccessibleName(tip)
    b.setAutoRaise(True)
    b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    if slot:
        b.clicked.connect(lambda _checked=False: slot())
    if menu:
        b.setMenu(menu)
        b.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        b.setStyleSheet("QToolButton::menu-indicator { image: none; }")
    return b
