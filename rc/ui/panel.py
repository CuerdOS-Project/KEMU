"""Panel de menú en un solo popup: inicio (energía + mosaicos) y, encima, submenús con «atrás» y transiciones."""

from typing import Callable

from PySide6.QtCore import (
    QEasingCurve, QParallelAnimationGroup, QPoint, QPointF, QPropertyAnimation, QSize, Qt, QVariantAnimation,
)
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

from rc.ui.icons import icon
from rc.ui.theme import accent, visible_on

WIDTH = 296  # COLUMNS mosaicos de 92 px + separaciones + márgenes
SLIDE_MS = 200
HEIGHT_MS = 160
FADE_MS = 120
_STYLE = """
QToolButton, QPushButton { border: none; border-radius: 8px; background: transparent; }
QToolButton:hover, QPushButton:hover { background: rgba(128, 128, 128, 55); }
QToolButton:pressed, QPushButton:pressed { background: rgba(128, 128, 128, 90); }
QToolButton:disabled, QPushButton:disabled { background: transparent; }
QToolButton[power="true"] { border-radius: 18px; }
QPushButton { text-align: center; padding: 6px 30px; }
"""


def _plain(text: str) -> str:
    """Los botones leen «&» como atajo de teclado; se escapa para mostrar el texto tal cual."""
    return text.replace("&", "&&")


class _Row(QPushButton):
    """Fila de submenú con el texto siempre centrado. Si es marcable y está marcada, se tiñe con el color de énfasis
    y se pinta una marca a la izquierda (fuera del texto, para no desplazarlo). Los colores se ajustan al fondo
    para que se vean igual de bien en tema claro y oscuro."""

    def paintEvent(self, event) -> None:
        checked = self.isCheckable() and self.isChecked()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if checked:
            tint = QColor(accent())
            tint.setAlpha(55)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(tint)
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 8, 8)
        painter.end()
        super().paintEvent(event)
        if checked:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            mark = visible_on(accent(), self.palette().color(QPalette.ColorRole.Window), 3.0)
            painter.setPen(QPen(mark, 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                                Qt.PenJoinStyle.RoundJoin))
            if not self.isEnabled():
                painter.setOpacity(0.4)
            y = self.height() / 2
            painter.drawPolyline([QPointF(10, y), QPointF(14.5, y + 4.5), QPointF(22, y - 5)])
            painter.end()


class SubPage(QWidget):
    """Submenú: cabecera con «atrás» y el título centrado, y una lista de filas que el llamador rellena."""

    def __init__(self, panel: "IconPanel", title: str, fill: Callable[["SubPage"], None]) -> None:
        super().__init__()
        self.panel = panel
        self.title = title
        self._fill = fill
        back = QToolButton()
        back.setIcon(icon("go-previous"))
        back.setIconSize(QSize(18, 18))
        back.setFixedSize(32, 32)
        back.setToolTip("Atrás")
        back.setCursor(Qt.CursorShape.PointingHandCursor)
        back.clicked.connect(panel.back)
        caption = QLabel(f"<b>{title.replace('&', '&amp;')}</b>")
        caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        balance = QWidget()  # mismo ancho que «atrás»: el título queda en el centro exacto
        balance.setFixedSize(32, 32)
        head = QHBoxLayout()
        head.setSpacing(0)
        head.addWidget(back)
        head.addWidget(caption, 1)
        head.addWidget(balance)
        self._rows = QVBoxLayout()
        self._rows.setSpacing(2)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.addLayout(head)
        layout.addSpacing(4)
        layout.addLayout(self._rows)
        layout.addStretch()

    # --- contenido ---------------------------------------------------------------------------------------------

    def refresh(self) -> None:
        self.clear()
        self._fill(self)
        for i in range(self._rows.count()):  # si no, el layout ignora los widgets nuevos al medir la página
            self._rows.itemAt(i).widget().show()

    def clear(self) -> None:
        while self._rows.count():
            item = self._rows.takeAt(0)
            widget = item.widget()
            if widget:
                widget.hide()
                widget.deleteLater()

    def _elide(self, widget: QWidget, text: str) -> str:
        return widget.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, WIDTH - 90)

    def add_label(self, text: str) -> QLabel:
        """Línea informativa, no pulsable."""
        label = QLabel()
        label.setEnabled(False)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setContentsMargins(8, 4, 8, 4)
        label.setText(self._elide(label, text))
        label.setToolTip(text)
        self._rows.addWidget(label)
        return label

    def add_separator(self) -> None:
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        self._rows.addWidget(line)

    def _row(self, text: str, enabled: bool) -> _Row:
        row = _Row()
        row.setFlat(True)
        row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        row.setText(_plain(self._elide(row, text)))
        row.setToolTip(text)
        row.setEnabled(enabled)
        row.setCursor(Qt.CursorShape.PointingHandCursor)
        self._rows.addWidget(row)
        return row

    def add_item(self, text: str, callback: Callable[[], None], enabled: bool = True,
                 close: bool = True) -> QPushButton:
        """Fila de acción. Por defecto cierra el panel y luego ejecuta (los diálogos no deben quedar debajo).
        Con close=False el panel sigue abierto y la página se redibuja con el nuevo estado."""
        row = self._row(text, enabled)
        if close:
            row.clicked.connect(lambda: (self.panel.close(), callback()))
        else:
            row.clicked.connect(lambda: (callback(), self.panel.refresh_current()))
        return row

    def add_check(self, text: str, checked: bool, callback: Callable[[bool], None]) -> QPushButton:
        """Fila marcable: el panel sigue abierto y la página se redibuja con el estado real."""
        row = self._row(text, True)
        row.setCheckable(True)
        row.setChecked(checked)
        row.clicked.connect(lambda on: (callback(on), self.panel.refresh_current()))
        return row


class IconPanel(QFrame):
    """Un único popup. Inicio: botones de energía y mosaicos. Los mosaicos de submenú lo cambian de página,
    deslizando el contenido y ajustando el alto con una animación."""

    COLUMNS = 3

    def __init__(self, parent=None) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setAutoFillBackground(True)
        self.setStyleSheet(_STYLE)
        self.setFixedWidth(WIDTH)
        self._power = QHBoxLayout()
        self._power.setSpacing(4)
        self._power.addStretch()
        self._grid = QGridLayout()
        self._grid.setSpacing(4)
        home = QWidget()
        layout = QVBoxLayout(home)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.addLayout(self._power)
        layout.addSpacing(6)
        layout.addLayout(self._grid)
        layout.addStretch()

        self._viewport = QWidget()  # recorta las páginas mientras se deslizan
        self._pages: list[QWidget] = []
        self._current = 0
        self._history: list[int] = []
        self._group: QParallelAnimationGroup | None = None
        self._leaving: QWidget | None = None
        self._height = QVariantAnimation(self)
        self._height.setDuration(HEIGHT_MS)
        self._height.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._height.valueChanged.connect(lambda v: self._set_height(int(v)))
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(FADE_MS)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._count = 0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._viewport)
        self._add_page(home)
        self._show_instantly(0)

    # --- construcción ------------------------------------------------------------------------------------------

    def _add_page(self, page: QWidget) -> int:
        page.setParent(self._viewport)
        page.hide()
        self._pages.append(page)
        return len(self._pages) - 1

    def _bind(self, button: QToolButton, callback: Callable[[], None]) -> None:
        # Se cierra el panel antes de ejecutar: los diálogos de confirmación no deben quedar debajo
        button.clicked.connect(lambda: (self.close(), callback()))

    def add_power(self, icon_name: str, tip: str, callback: Callable[[], None]) -> QToolButton:
        """Botón redondo solo con icono (energía)."""
        button = QToolButton()
        button.setProperty("power", True)
        button.setIcon(icon(icon_name))
        button.setIconSize(QSize(20, 20))
        button.setFixedSize(36, 36)
        button.setToolTip(tip)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._bind(button, callback)
        self._power.addWidget(button)
        return button

    def _tile(self, icon_name: str, text: str) -> QToolButton:
        button = QToolButton()
        button.setIcon(icon(icon_name))
        button.setIconSize(QSize(32, 32))
        button.setText(text)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        button.setFixedSize(92, 72)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._grid.addWidget(button, self._count // self.COLUMNS, self._count % self.COLUMNS)
        self._count += 1
        return button

    def add_tile(self, icon_name: str, text: str, callback: Callable[[], None]) -> QToolButton:
        """Mosaico de acción directa (cierra el panel)."""
        button = self._tile(icon_name, text)
        self._bind(button, callback)
        return button

    def add_submenu(self, icon_name: str, text: str, fill: Callable[[SubPage], None]) -> SubPage:
        """Mosaico que abre una página dentro del mismo popup. `fill` se llama cada vez que se abre."""
        page = SubPage(self, text, fill)
        index = self._add_page(page)
        self._tile(icon_name, text).clicked.connect(lambda: self._open(index))
        return page

    # --- tamaño ------------------------------------------------------------------------------------------------

    def _inner_width(self) -> int:
        return WIDTH - 2 * self.frameWidth()

    def _page_height(self, page: QWidget) -> int:
        layout = page.layout()
        layout.activate()
        return layout.sizeHint().height()

    def _set_height(self, content: int) -> None:
        self.setFixedHeight(content + 2 * self.frameWidth())
        self._keep_on_screen()

    def _show_instantly(self, index: int) -> None:
        self._end_transition()
        for i, page in enumerate(self._pages):
            page.setVisible(i == index)
        page = self._pages[index]
        height = self._page_height(page)
        page.setGeometry(0, 0, self._inner_width(), height)
        self._current = index
        self._height.stop()
        self._set_height(height)

    # --- navegación --------------------------------------------------------------------------------------------

    def _open(self, index: int) -> None:
        page = self._pages[index]
        page.refresh()
        self._history.append(self._current)
        self._transition(index, +1)

    def back(self) -> None:
        """Una página atrás; desde el inicio no hace nada."""
        if self._history:
            self._transition(self._history.pop(), -1)

    def go_home(self) -> None:
        self._history.clear()
        self._show_instantly(0)

    def refresh_current(self) -> None:
        """Redibuja la página abierta (por ejemplo tras marcar una casilla) y anima el cambio de alto."""
        self._end_transition()
        page = self._pages[self._current]
        if not isinstance(page, SubPage):
            return
        page.refresh()
        height = self._page_height(page)
        page.resize(self._inner_width(), height)
        self._animate_height(height)

    def _animate_height(self, target: int) -> None:
        current = self.height() - 2 * self.frameWidth()
        if not self.isVisible() or current == target:
            self._set_height(target)
            return
        self._height.stop()
        self._height.setStartValue(current)
        self._height.setEndValue(target)
        self._height.start()

    def _transition(self, index: int, direction: int) -> None:
        """Desliza de la página actual a `index`: +1 entra por la derecha, -1 por la izquierda."""
        self._end_transition()
        old, new = self._pages[self._current], self._pages[index]
        width, height = self._inner_width(), self._page_height(new)
        self._current = index
        if not self.isVisible():
            self._show_instantly(index)
            return
        new.setGeometry(direction * width, 0, width, height)
        new.show()
        self._leaving = old
        group = QParallelAnimationGroup(self)
        for page, start, end in ((old, 0, -direction * width), (new, direction * width, 0)):
            slide = QPropertyAnimation(page, b"pos")
            slide.setDuration(SLIDE_MS)
            slide.setEasingCurve(QEasingCurve.Type.OutCubic)
            slide.setStartValue(QPoint(start, 0))
            slide.setEndValue(QPoint(end, 0))
            group.addAnimation(slide)
        group.finished.connect(self._end_transition)
        self._group = group
        self._animate_height(height)
        group.start()

    def _end_transition(self) -> None:
        """Termina (o salta al final de) la transición en curso: cada página queda en su sitio definitivo."""
        group, self._group = self._group, None
        if group is not None:
            group.finished.disconnect(self._end_transition)
            group.stop()
            group.deleteLater()
        old, self._leaving = self._leaving, None
        if old is not None:
            old.hide()
        if group is not None:
            current = self._pages[self._current]
            current.move(0, 0)
            current.show()

    def _keep_on_screen(self) -> None:
        screen = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        pos = self.pos()
        pos.setY(max(area.top(), min(pos.y(), area.bottom() - self.height() + 1)))
        pos.setX(max(area.left(), min(pos.x(), area.right() - self.width() + 1)))
        if pos != self.pos():
            self.move(pos)

    def popup_below(self, anchor: QWidget) -> None:
        """Se abre bajo el botón, alineado a su borde derecho, siempre en la página de inicio, con un fundido."""
        self.go_home()
        corner = anchor.mapToGlobal(QPoint(anchor.width(), anchor.height()))
        self.move(corner.x() - self.width(), corner.y())
        self.setWindowOpacity(0.0)
        self.show()
        self._keep_on_screen()
        self._fade.stop()
        self._fade.start()

    def closeEvent(self, event) -> None:
        self._fade.stop()
        self._end_transition()
        self._height.stop()
        self.setWindowOpacity(1.0)
        super().closeEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        # Esc o Retroceso vuelven una página; en el inicio, Esc cierra
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Backspace) and self._history:
            self.back()
            return
        super().keyPressEvent(event)
