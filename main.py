#!/usr/bin/env python3
"""Punto de entrada de KEMU. Ejecutar: python3 main.py"""

import os
import sys

from rc.core import platform

# Debe ir antes de crear QApplication: elige Wayland/X11 y ajusta Qt si estamos dentro de una VM
platform.configure_qt_environment()

from PySide6.QtGui import QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from rc.core.manager import VMManager  # noqa: E402
from rc.core.single import SingleInstance  # noqa: E402
from rc.core.settings import Settings  # noqa: E402
from rc.ui.icons import SVG_DIR  # noqa: E402
from rc.windows.main_window import MainWindow  # noqa: E402


def main() -> None:
    if os.name == "posix":
        os.umask(0o077)
    app = QApplication(sys.argv)
    app.setApplicationName("KEMU")
    app.setApplicationDisplayName("KEMU")
    # En Wayland el icono y el agrupado de ventanas salen de data/kemu.desktop (app_id = "kemu")
    app.setDesktopFileName("kemu")
    app.setWindowIcon(QIcon(str(SVG_DIR / "kemu.svg")))

    # Solo una instancia de KEMU (con varias máquinas dentro): si ya hay una abierta, se le avisa y esta termina
    single = SingleInstance()
    if not single.acquire():
        print("KEMU ya está abierto: se ha traído su ventana al frente.")
        return

    settings = Settings()
    window = MainWindow(VMManager(settings), settings)
    single.activated.connect(window.bring_to_front)
    window.show()
    code = app.exec()
    single.release()
    sys.exit(code)


if __name__ == "__main__":
    main()
