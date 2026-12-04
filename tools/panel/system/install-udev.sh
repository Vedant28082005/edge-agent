#!/bin/sh
# sudo sh ~/edge-agent/panel/install-udev.sh VENDOR PRODUCT      (the 4-digit hex ID_VENDOR_ID and ID_MODEL_ID)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
[ $# = 2 ] || { echo "usage: install-udev.sh VENDOR PRODUCT" >&2; exit 2; }
vendor=$(printf '%s' "$1" | tr 'A-F' 'a-f')
product=$(printf '%s' "$2" | tr 'A-F' 'a-f')
for id in "$vendor" "$product"; do
  printf '%s' "$id" | grep -Eq '^[0-9a-f]{4}$' || { echo "not a 4-digit hex id: $id" >&2; exit 2; }
done
sed -e "s/__VENDOR__/$vendor/" -e "s/__PRODUCT__/$product/" "$here/99-edge-panel.rules" > /etc/udev/rules.d/99-edge-panel.rules
chmod 644 /etc/udev/rules.d/99-edge-panel.rules
udevadm control --reload-rules
udevadm trigger --subsystem-match=tty
udevadm settle
ls -l /dev/edge-panel || echo "no /dev/edge-panel yet: unplug the Uno, plug it back, and check again"
