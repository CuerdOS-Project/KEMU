#!/bin/sh
# Auditoría no destructiva del pool default de qemu:///system.
# No borra ni mueve nada: la selección del residuo requiere confirmar su uso.
set -eu
uri=${LIBVIRT_URI:-qemu:///system}
pool=${LIBVIRT_POOL:-default}

command -v virsh >/dev/null 2>&1 || {
    echo "virsh no está instalado" >&2
    exit 2
}

echo "== Volúmenes en $pool ($uri) =="
virsh -c "$uri" vol-list "$pool"
echo
echo "== Coincidencias kemu/trisquel =="
virsh -c "$uri" vol-list "$pool" | awk 'tolower($1) ~ /kemu|trisquel/ {print}'
echo
echo "Si confirmas cuál es residuo:"
echo "  virsh -c '$uri' vol-info --pool '$pool' NOMBRE"
echo "  virsh -c '$uri' vol-delete --pool '$pool' NOMBRE"
echo "No uses rm/chown sobre /var/lib/libvirt/images."
