#!/bin/sh
# Journal limits and the disk guard on pi-brain. Re-runnable.
#   sh ~/edge-agent/ops/brain/install.sh --dry-run      shows what would change (no sudo needed)
#   sudo sh ~/edge-agent/ops/brain/install.sh           does it
# It restarts journald only when the limits changed. It touches no container: Docker's log limits are in compose.yml.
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
changed=0
put() {   # put SOURCE TARGET MODE: only when the content differs; sets changed=1 when it does
    changed=0
    if [ -f "$2" ] && cmp -s "$1" "$2"; then echo "unchanged: $2"; return 0; fi
    echo "install: $2"
    changed=1
    run install -D -o root -g root -m "$3" "$1" "$2"
}

[ "$dry" = 1 ] || command -v python3 >/dev/null || { echo "python3 is missing" >&2; exit 1; }
put "$here/50-edge-journald.conf" /etc/systemd/journald.conf.d/50-edge.conf 644
journal_changed=$changed
put "$here/disk_guard.py" /usr/local/lib/edge-ops/disk_guard.py 644
put "$here/edge-disk-guard.service" /etc/systemd/system/edge-disk-guard.service 644
put "$here/edge-disk-guard.timer" /etc/systemd/system/edge-disk-guard.timer 644
run systemctl daemon-reload
if [ "$journal_changed" = 1 ]; then run systemctl restart systemd-journald; fi
run systemctl enable --now edge-disk-guard.timer
if [ "$dry" = 1 ]; then echo "dry run: nothing changed"; else echo installed; fi
