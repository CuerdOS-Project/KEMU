"""Entorno mínimo para los procesos hijos (QEMU, qemu-img).

Lista blanca: las credenciales del entorno de la sesión (tokens, agentes de claves, LD_PRELOAD…) no se
heredan. Se conserva lo que QEMU necesita para pantalla, audio y GPU.
"""

import os

_EXACT = {"PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "DISPLAY", "WAYLAND_DISPLAY",
          "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "DRI_PRIME", "PIPEWIRE_RUNTIME_DIR", "PULSE_SERVER",
          "PULSE_RUNTIME_PATH", "ALSA_CONFIG_PATH", "SDL_AUDIODRIVER"}
_PREFIXES = ("LC_", "XDG_", "MESA_", "LIBGL_", "EGL_", "VK_", "__GLX_", "__NV_", "QEMU_AUDIO_", "PIPEWIRE_", "PULSE_")
_BLOCKED = ("XDG_SESSION_ID",)


def clean_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items()
            if key not in _BLOCKED and (key in _EXACT or key.startswith(_PREFIXES))}
