#!/bin/sh
# Installs the staged bridge and unit. Run on pi-brain: sudo sh ~/edge-agent/panel/install.sh
# Does not start, stop or enable anything, and touches no other service.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
install -d -o root -g root -m 755 /usr/local/lib/edge-panel
install -o root -g root -m 644 "$here/panel_bridge.py" /usr/local/lib/edge-panel/panel_bridge.py
install -o root -g root -m 644 "$here/edge-panel.service" /etc/systemd/system/edge-panel.service
systemctl daemon-reload
echo installed
