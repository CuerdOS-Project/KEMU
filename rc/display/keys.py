"""Traducción de teclas de Qt a keysyms de X11."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent

QT_TO_X11_KEYSYM = {
    Qt.Key.Key_Return: 0xFF0D,
    Qt.Key.Key_Enter: 0xFF8D,
    Qt.Key.Key_Backspace: 0xFF08,
    Qt.Key.Key_Tab: 0xFF09,
    Qt.Key.Key_Backtab: 0xFF09,
    Qt.Key.Key_Escape: 0xFF1B,
    Qt.Key.Key_Delete: 0xFFFF,
    Qt.Key.Key_Insert: 0xFF63,
    Qt.Key.Key_Home: 0xFF50,
    Qt.Key.Key_End: 0xFF57,
    Qt.Key.Key_PageUp: 0xFF55,
    Qt.Key.Key_PageDown: 0xFF56,
    Qt.Key.Key_Left: 0xFF51,
    Qt.Key.Key_Up: 0xFF52,
    Qt.Key.Key_Right: 0xFF53,
    Qt.Key.Key_Down: 0xFF54,
    Qt.Key.Key_Shift: 0xFFE1,
    Qt.Key.Key_Control: 0xFFE3,
    Qt.Key.Key_Alt: 0xFFE9,
    Qt.Key.Key_Meta: 0xFFE7,
    Qt.Key.Key_Super_L: 0xFFEB,
    Qt.Key.Key_Super_R: 0xFFEC,
    Qt.Key.Key_CapsLock: 0xFFE5,
    Qt.Key.Key_NumLock: 0xFF7F,
    Qt.Key.Key_ScrollLock: 0xFF14,
    Qt.Key.Key_Pause: 0xFF13,
    Qt.Key.Key_Print: 0xFF61,
    Qt.Key.Key_Menu: 0xFF67,
    Qt.Key.Key_F1: 0xFFBE,
    Qt.Key.Key_F2: 0xFFBF,
    Qt.Key.Key_F3: 0xFFC0,
    Qt.Key.Key_F4: 0xFFC1,
    Qt.Key.Key_F5: 0xFFC2,
    Qt.Key.Key_F6: 0xFFC3,
    Qt.Key.Key_F7: 0xFFC4,
    Qt.Key.Key_F8: 0xFFC5,
    Qt.Key.Key_F9: 0xFFC6,
    Qt.Key.Key_F10: 0xFFC7,
    Qt.Key.Key_F11: 0xFFC8,
    Qt.Key.Key_F12: 0xFFC9,
}


def qt_key_to_keysym(event: QKeyEvent) -> int:
    key = event.key()
    if key in QT_TO_X11_KEYSYM:
        return QT_TO_X11_KEYSYM[key]

    if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
        return ord(chr(key).lower())

    if Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
        return ord(chr(key))

    text = event.text()
    if text and len(text) == 1:
        code = ord(text)
        if code > 0:
            return code

    if 0x20 <= key <= 0xFF:
        return int(key)
    return 0
