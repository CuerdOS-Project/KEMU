"""Pantalla de arranque de KEMU: fondo negro, la marca «KEMU» (capa de texto) en blanco y la pista de Esc.

- BIOS (SeaBIOS): JPEG de 1024x768 que QEMU enseña como splash del firmware. SeaBIOS tapa con él su
  propio «Press ESC for boot menu», así que la pista va dibujada en la imagen. OJO: SeaBIOS solo
  decodifica JPEG de línea base con submuestreo 4:2:0 (el JPEG de Qt no lo es y fallaba en silencio),
  por eso `render()` lo codifica con Pillow.
- UEFI (OVMF): `rc/core/uefilogo.py` sustituye el logo de TianoCore dentro del firmware por el bitmap
  en escala de grises `rc/img/uefi-logo.pgm` generado aquí.
Máquinas protegidas (libvirt): libvirt no admite splash propio ni un OVMF parcheado sin abrir la puerta a
argumentos arbitrarios de QEMU (<qemu:commandline>) y a ficheros del usuario fuera del alcance de AppArmor/SELinux,
así que KEMU dibuja esta misma pantalla sobre la ventana (`paint`) en BIOS y en UEFI.
Si existe ~/.kemu/bootsplash.jpg, ese tiene prioridad en BIOS.
Regenerar los dos ficheros: `python3 -m rc.core.bootsplash`
"""

from pathlib import Path

from rc.core.settings import CONFIG_DIR

RC_DIR = Path(__file__).resolve().parents[1]
SPLASH_FILE = RC_DIR / "img" / "bootsplash.jpg"
UEFI_LOGO_FILE = RC_DIR / "img" / "uefi-logo.pgm"
USER_SPLASH = CONFIG_DIR / "bootsplash.jpg"
SIZE = (1024, 768)  # SeaBIOS solo muestra imágenes cuyo tamaño coincide con un modo de vídeo VBE
UEFI_SIZE = (560, 330)  # el logo de OVMF se dibuja centrado y sin escalar
BACKGROUND = "#000000"
INK = "#ffffff"
HINT_BIOS = "Press Esc to choose the boot device"
HINT_UEFI = "Press Esc for UEFI setup  -  Enter to boot now"


def needs_overlay(engine: str, firmware: str, uefi_logo_ready: bool) -> bool:
    """¿Hay que dibujar el bootscreen sobre la ventana?

    Solo en clásicas, como respaldo de UEFI si OVMF no se parcheó. Las protegidas (libvirt) no llevan bootscreen."""
    return engine != "protected" and firmware == "uefi" and not uefi_logo_ready


def splash_path() -> str:
    """Ruta del JPEG que se pasa a QEMU (cadena vacía si no existe)."""
    for path in (USER_SPLASH, SPLASH_FILE):
        if path.is_file():
            return str(path)
    return ""


def _draw(p, width: int, height: int, word_width: float, word_top: float, hint: str, hint_y: float,
          hint_pt: int) -> None:
    from PySide6.QtCore import QByteArray, QRectF, Qt
    from PySide6.QtGui import QColor, QFont
    from PySide6.QtSvg import QSvgRenderer

    p.fillRect(QRectF(0, 0, width, height), QColor(BACKGROUND))
    p.setRenderHints(p.renderHints() | p.RenderHint.Antialiasing | p.RenderHint.TextAntialiasing
                     | p.RenderHint.SmoothPixmapTransform)
    word_svg = (RC_DIR / "svg" / "kemu-boot.svg").read_text(encoding="utf-8").replace("#ffffff", INK)
    word = QSvgRenderer(QByteArray(word_svg.encode()))
    box = QRectF((width - word_width) / 2, word_top, word_width, word_width * 239.2 / 454.6)
    p.save()
    p.setClipRect(box)  # el SVG trae dibujos fuera de la página: solo se pintan las letras
    word.render(p, box)
    p.restore()
    font = QFont("DejaVu Sans Mono", hint_pt)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    p.setFont(font)
    p.setPen(QColor(INK))
    p.drawText(QRectF(0, hint_y, width, 30), Qt.AlignmentFlag.AlignCenter, hint)


def paint(p, area, uefi: bool = False) -> None:
    """Dibuja la pantalla de arranque en `area` (QRectF), escalada desde 1024x768.

    Es la que se superpone a la ventana cuando el firmware no puede llevarla dentro (máquinas
    protegidas de libvirt, y UEFI clásico si OVMF no se pudo parchear). `uefi` elige la pista de Esc."""
    from PySide6.QtGui import QColor

    width, height = SIZE
    scale = min(area.width() / width, area.height() / height)
    # Fondo en TODA el área: el bootscreen es 4:3 y la ventana casi nunca lo es; sin esto las franjas laterales
    # dejan ver el texto del firmware (SeaBIOS, iPXE) por los lados.
    p.fillRect(area, QColor(BACKGROUND))
    p.save()
    p.translate(area.x() + (area.width() - width * scale) / 2, area.y() + (area.height() - height * scale) / 2)
    p.scale(scale, scale)
    _draw(p, width, height, 520, (height - 520 * 239.2 / 454.6) / 2 - 20,
          HINT_UEFI if uefi else HINT_BIOS, height - 70, 14)
    p.restore()


def render(target: Path = SPLASH_FILE, uefi_target: Path = UEFI_LOGO_FILE) -> Path:
    """Guarda el JPEG para SeaBIOS y el bitmap en grises (PGM) para el logo de OVMF."""
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QGuiApplication, QImage, QPainter

    app = QGuiApplication.instance() or QGuiApplication([])
    target.parent.mkdir(parents=True, exist_ok=True)

    img = QImage(*SIZE, QImage.Format.Format_RGB32)
    p = QPainter(img)
    paint(p, QRectF(0, 0, *SIZE))
    p.end()
    try:
        from PIL import Image  # SeaBIOS necesita JPEG de línea base 4:2:0
        Image.frombytes("RGBA", SIZE, bytes(img.constBits()), "raw", "BGRA").convert("RGB").save(
            str(target), "JPEG", quality=92, subsampling=2, optimize=False, progressive=False)
    except ImportError:
        print("Aviso: sin Pillow el JPEG que genera Qt no lo lee SeaBIOS. Instala python3-pillow.")
        img.save(str(target), "JPEG", 92)

    w, h = UEFI_SIZE
    gray = QImage(w, h, QImage.Format.Format_Grayscale8)
    p = QPainter(gray)
    _draw(p, w, h, 420, 10, HINT_UEFI, h - 55, 12)
    p.end()
    rows = b"".join(bytes(gray.constScanLine(y))[:w] for y in range(h))
    uefi_target.write_bytes(b"P5\n%d %d\n255\n" % (w, h) + rows)
    del app
    return target


def load_uefi_logo(path: Path = UEFI_LOGO_FILE) -> tuple[int, int, bytes]:
    """(ancho, alto, píxeles en grises) del bitmap del logo UEFI."""
    data = path.read_bytes()
    parts = data.split(b"\n", 3)
    w, h = (int(v) for v in parts[1].split())
    pixels = parts[3]
    if parts[0] != b"P5" or len(pixels) != w * h:
        raise ValueError(f"{path} no es un PGM válido")
    return w, h, pixels


if __name__ == "__main__":
    print(render())
