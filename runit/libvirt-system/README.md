# Servicio libvirt para runit

Instala este directorio como `/etc/sv/libvirt-system` y enlázalo en `/var/service`.
El servicio inicia únicamente `libvirtd`, que administra la activación de QEMU y su
socket. No se debe habilitar además `virtqemud` ni un servicio separado para
`libvirtd.socket`: hacerlo produce carreras y estados de dominio incoherentes.

Si la distribución solo proporciona la arquitectura modular de libvirt, el
administrador debe instalar el paquete que provea `libvirtd`; este servicio falla
de forma visible en vez de arrancar un daemon parcial.
