#!/bin/sh
# Installs the backup script and its timer on pi-brain. Re-runnable.
#   sh ~/edge-agent/ops/backup/install.sh --dry-run     shows what would change (no sudo needed)
#   sudo sh ~/edge-agent/ops/backup/install.sh          does it
# It enables the timer. It takes no backup itself and touches no container.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dry=0
case "${1:-}" in
    --dry-run) dry=1 ;;
    "") ;;
    *) echo "usage: install.sh [--dry-run]" >&2; exit 2 ;;
esac
[ "$dry" = 1 ] || [ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }

run() {
    if [ "$dry" = 1 ]; then echo "would run: $*"; else "$@"; fi
}
put() {   # put SOURCE TARGET MODE: only when the content differs
    if [ -f "$2" ] && cmp -s "$1" "$2"; then echo "unchanged: $2"; return 0; fi
    echo "install: $2"
    run install -D -o root -g root -m "$3" "$1" "$2"
}

[ "$dry" = 1 ] || command -v python3 >/dev/null || { echo "python3 is missing" >&2; exit 1; }
put "$here/edge_backup.py" /usr/local/lib/edge-ops/edge_backup.py 644
put "$here/edge-backup.service" /etc/systemd/system/edge-backup.service 644
put "$here/edge-backup.timer" /etc/systemd/system/edge-backup.timer 644
run install -d -o root -g root -m 700 /var/backups/edge-agent
run systemctl daemon-reload
run systemctl enable --now edge-backup.timer
if [ "$dry" = 1 ]; then echo "dry run: nothing changed"; else echo installed; fi
