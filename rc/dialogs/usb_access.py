"""Pregunta cómo dar acceso a un USB del anfitrión que tu usuario todavía no puede abrir."""

from PySide6.QtWidgets import QMessageBox

from rc.core.usb import USBDevice, allow_always, grant_access


def ask_usb_access(parent, device: USBDevice) -> bool:
    """True si ya hay acceso; False si se canceló. Lanza RuntimeError si la autorización falla."""
    if device.accessible():
        return True
    box = QMessageBox(QMessageBox.Icon.Question, "USB", f"Tu usuario no puede abrir «{device.label}».", parent=parent)
    box.setInformativeText("«Permitir siempre» instala una regla udev para este modelo y no volverá a preguntar. "
                           "«Solo esta vez» vale hasta que lo desconectes.\n\n"
                           "En ambos casos se pedirá la contraseña de administrador. QEMU sigue sin ser root.")
    always = box.addButton("Permitir siempre", QMessageBox.ButtonRole.AcceptRole)
    once = box.addButton("Solo esta vez", QMessageBox.ButtonRole.ActionRole)
    box.setDefaultButton(once)
    box.setEscapeButton(box.addButton("Cancelar", QMessageBox.ButtonRole.RejectRole))
    box.exec()
    if box.clickedButton() is always:
        allow_always(device)
    elif box.clickedButton() is once:
        grant_access(device)
    else:
        return False
    return True
