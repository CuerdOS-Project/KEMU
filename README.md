# KEMU

Gestor de máquinas virtuales QEMU (PySide6) con dos ramas: clásica (QEMU) y protegida (libvirt). Ejecutar: `python3 main.py` · Instalar lanzador/icono: `./install.sh`

## Estructura
- `main.py` — punto de entrada
- `rc/core` — VM, gestor, ajustes, red, USB, QMP, `platform.py` (Wayland/VM), `bootsplash.py`,
  `disks.py` (formatos y qemu-img), `library.py` (biblioteca), `libvirt_backend.py` (rama protegida)
- `rc/display` — cliente VNC (rfb), widget de pantalla, teclas
- `rc/windows` — ventana principal y ventana de VM
- `rc/dialogs` — asistente, propiedades (+ pestaña Discos), ajustes, redes, mover, reubicar, descargas, acerca de,
  `disk_editor.py` (editor de discos virtuales), `library.py` (biblioteca de imágenes)
- `rc/ui` — cabecera, controles e iconos
- `rc/svg`, `rc/img` — recursos (logo, iconos, `bootsplash.jpg`)

## Wayland y KEMU dentro de una VM (p. ej. KDE)
- Con sesión Wayland se usa Wayland nativo y, si falla, XWayland (`QT_QPA_PLATFORM` propio tiene prioridad).
- Dentro de una VM se desactiva OpenGL en Qt y, sin KVM anidado, las máquinas usan TCG multihilo (`-cpu max`).
- Pantalla de arranque propia (fondo negro, marca «KEMU» en blanco y la pista de Esc):
  - BIOS: `rc/img/bootsplash.jpg`, que muestra SeaBIOS (JPEG 4:2:0; `~/.kemu/bootsplash.jpg` lo sustituye).
  - UEFI: el logo de TianoCore se cambia dentro de una copia de OVMF_CODE (`~/.kemu/firmware/`) con
    `rc/core/uefilogo.py` a partir de `rc/img/uefi-logo.pgm`. No hace falta `boot-logo` ni nada externo;
    el firmware del sistema no se toca. Si el parche falla, se dibuja el bootscreen sobre la ventana.
  - Regenerar las dos imágenes: `python3 -m rc.core.bootsplash` (necesita Pillow para el JPEG).

## Dos ramas de máquinas
- **Clásica (QEMU)**: KEMU lanza `qemu-system-x86_64` con tu usuario (todo lo de siempre: sonido, portapapeles,
  3D, red interna, redirección de puertos, NVMe).
- **Protegida (libvirt)**: la máquina se define en `qemu:///system` y la ejecuta libvirt con su usuario y su
  aislamiento. Iniciar, editar la definición, apagar, cambiar CD/USB, cambiar de tipo o eliminar requiere
  autorización de **polkit**; se usa el agente activo de la sesión (GNOME/KDE/MATE/LXQt/Xfce u otro agente
  estándar). El agente de sesión solo muestra el diálogo: no concede permisos por sí mismo. KEMU no
  solicita ni guarda contraseñas de sistema. El estado se consulta con una conexión de solo lectura. Necesita
  `python3-libvirt` y `libvirtd`. Ajustes: «Protegidas y biblioteca».
  - Sonido/micrófono (`<sound>` ich9 + `<audio type="pulseaudio">` hacia `/run/user/<uid>/pulse/native`), portapapeles
    (canal `qemu-vdagent`, libvirt reciente), 3D (virtio-gpu + `egl-headless` sobre `/dev/dri/renderD*`) y carpeta
    compartida (`virtiofs`, hace falta `virtiofsd`) funcionan también aquí. Si QEMU no alcanza tu socket de sonido, KEMU le da acceso con ACL (`setfacl` vía pkexec, pide la contraseña de
    administrador; hace falta el paquete acl) y reintenta; si aun así falla, arranca sin sonido. El usuario de QEMU
    sale de `user` en `/etc/libvirt/qemu.conf`; además debe poder abrir el nodo de render para el 3D. virtiofs exporta la carpeta con los privilegios de libvirt: no se admiten carpetas del sistema.
  - No admite o restringe: SMB, red interna, redirección de puertos, NVMe/passthrough, VHDX/VPC y rutas de descarga bajo `$HOME`.
- Los discos y las ISOs de una máquina protegida deben estar dentro del pool de libvirt (por defecto
  `/var/lib/libvirt/images`); una ruta en `$HOME` o `~/Descargas` se rechaza con el código `storage-path`.
  Usa «Mover» para copiarla al pool. El ciclo esperado es: durante el arranque libvirt aplica el usuario/ACL
  de QEMU; tras un apagado limpio o un corte brusco la propiedad final depende de `dynamic_ownership` y
  `remember_owner` en `qemu.conf`. KEMU no exige `leo:leo`, no ejecuta `chown` y no marca el disco como
  dañado solo porque conserve `libvirt:libvirt`.
- Para diagnosticar el host sin modificarlo: `grep -E '^\s*#?\s*(user|group|dynamic_ownership|remember_owner)\b'
  /etc/libvirt/qemu.conf`. Las operaciones sobre volúmenes del pool deben pasar por la API de libvirt/`virsh`
  (`vol-info`, `vol-download`, `vol-delete`, `vol-refresh`), nunca por `sudo chown` o `rm` desde la GUI.
  `tools/libvirt-pool-audit.sh` lista de forma no destructiva los volúmenes `kemu`/`trisquel` para confirmar
  cuál es residuo antes de ejecutar un `vol-delete`.
- Antes de abrir la conexión de gestión con libvirt, KEMU ejecuta `pkexec /usr/bin/true` para que el agente de polkit
  pida la contraseña de administrador (una vez por sesión de KEMU). Se puede quitar con `require_polkit: false` en
  `~/.kemu/settings.json`. Hace falta `pkexec` (paquete polkit).
- Los errores se distinguen así: `libvirt-unavailable`/`libvirt-connection` (servicio o URI), `polkit-denied`
  (política/autorización), `storage-path` (disco o ISO fuera del pool), y `graphics-fd` (fallo de
  `virDomainOpenGraphicsFD`). Ninguno activa la rama clásica ni se presenta como «VM dañada».
- La huella del manifiesto `.kmu` se guarda fuera de la carpeta de la VM, en
  `$XDG_STATE_HOME/kemu/manifests/<uuid>.json` (o `~/.local/state/kemu/manifests/`). Se calcula sobre una
  representación JSON canónica: claves ordenadas, espacios normalizados y campos volátiles excluidos.
  Los estados son `UNADOPTED`, `CORRUPT_MANIFEST`, `HASH_MISMATCH`, `ADOPTED` y
  `BACKEND_UNAVAILABLE`; una VM no adoptada no se confunde con una VM dañada ni arranca en modo protegido.
- El historial breve de adopción, backend, arranque, `shutdown` y `destroy` se guarda en el mismo estado local,
  limitado a 32 eventos y sin nombres ni rutas de usuario.
- La pantalla protegida no usa VNC TCP ni puertos `5900+`: se obtiene exclusivamente por
  `virDomainOpenGraphicsFD`. Las máquinas clásicas tampoco: su VNC es un socket Unix 0700 en el directorio
  privado de ejecución, no `127.0.0.1:59xx` (un puerto local lo abre cualquier usuario del equipo).
- Bootscreen: en clásicas va dentro del firmware (`splash=` de SeaBIOS / OVMF parcheado). Las protegidas (libvirt)
  no llevan bootscreen: se ve el firmware tal cual.
- Endurecimiento: toda lectura/escritura de estado valida el descriptor abierto (`O_NOFOLLOW`, `fstat`, temporal
  en el mismo directorio, `fsync` del archivo y del directorio); el XML de libvirt solo admite valores de listas
  cerradas; `start`/`set_disc` exigen que discos, ISO y cadena de backing files estén dentro del pool; QEMU y
  qemu-img arrancan con un entorno de lista blanca y el log en 0600.

## Privacidad de la sesión del usuario
- Preferencias, catálogo, configuraciones y carpetas propias de máquinas se escriben con permisos privados
  (`0700` para directorios y `0600` para ficheros); KEMU usa escritura atómica para los JSON.
- El socket de control QMP (que permite controlar completamente una VM) ya no se guarda en `/tmp` con un nombre
  derivado del nombre visible: vive dentro de un directorio de ejecución privado y usa un identificador opaco.
- KEMU no se ejecuta como root ni guarda credenciales de Polkit. La protección de las máquinas protegidas la
  proporciona libvirt del sistema más la política Polkit instalada por la distribución.

## Discos
- Buses por disco: VirtIO, SATA (AHCI), IDE, SCSI (virtio-scsi), NVMe y USB; discos adicionales con solo lectura
  (Propiedades → Discos). Formatos detectados por cabecera: qcow2, qcow, raw, vmdk, vdi, vhdx, vhd, qed.
- **Editor de discos virtuales** (menú → «Editor de discos virtuales…» o «Editar disco…»): información,
  convertir, redimensionar (ampliar o reducir), compactar, comprobar/reparar, disco diferencial y consolidar.
  No toca discos que usa una máquina encendida. No edita los archivos *dentro* del invitado.
- **Biblioteca de imágenes** (menú → «Biblioteca de imágenes…»): catálogo de discos e ISOs (enlazados,
  copiados o movidos a `~/.kemu/library/imagenes/`). Se usa desde el asistente, Propiedades y el menú de CD/DVD.
  Un disco de la biblioteca se añade como copia independiente, disco diferencial o referencia directa.

## Cursor
Mientras la máquina tiene la captura, el cursor del sistema se oculta; el del invitado se dibuja en la propia
pantalla (opción «Dibujar el cursor del invitado»). Se vuelve a mostrar al liberar con la tecla host.

## USB y rendimiento
- **USB en máquinas clásicas**: QEMU corre con tu usuario y solo necesita leer y escribir en
  `/dev/bus/usb/BUS/DEV`. Si no puede, KEMU pregunta: «Permitir siempre» (regla udev para ese VID:PID) o
  «Solo esta vez» (ACL con `setfacl`, hasta desconectarlo). Ambas usan `pkexec` (paquete `polkit`); la segunda
  necesita además `acl-progs`. Desde la terminal: `./install.sh --usb 0951:1666`. Las reglas quedan en
  `/etc/udev/rules.d/70-kemu-usb-*.rules`; bórralas para revocar el permiso. Sin elogind hace falta estar en
  `plugdev`.
- **Arranque lento**: sin KVM, QEMU emula todo. KEMU avisa al arrancar si falta (`/dev/kvm` o grupo `kvm`) y usa
  TCG multihilo en ese caso. La pantalla de arranque dura `boot_wait_ms` (700 ms por defecto)
  en `~/.kemu/settings.json`; Esc sigue abriendo el menú de arranque.

## Pruebas
`python3 -m unittest discover -s tests` (núcleo: formatos, buses, biblioteca, XML de libvirt; no necesita Qt).
