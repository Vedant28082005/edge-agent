#!/bin/sh
# Journal limits and the weekly cache cleanup on the vision Pi. Re-runnable.
#   sh ~/edge-vision-ops/install.sh --dry-run      shows what would change (no sudo needed)
#   sudo sh ~/edge-vision-ops/install.sh           does it
# It restarts journald only when the limits changed. It touches no edge-vision unit and runs no cleanup itself.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dry=0
case "${1:-}" in
    --dry-run) dry=1 ;;
    "") ;;
    *) echo "usage: install.sh [--dry-run]" >&2; exit 2 ;;
esac
[ "$dry" = 1 ] || [ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
user=${SUDO_USER:-$(id -un)}
[ "$user" != root ] || { echo "run through sudo from the account that owns ~/edge-vision" >&2; exit 1; }
case "$user" in *[!A-Za-z0-9_-]*) echo "unexpected user name" >&2; exit 1 ;; esac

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

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed "s/@USER@/$user/" "$here/edge-cache-clean.service" > "$tmp/edge-cache-clean.service"

put "$here/50-edge-journald.conf" /etc/systemd/journald.conf.d/50-edge.conf 644
journal_changed=$changed
put "$here/edge-cache-clean.sh" /usr/local/lib/edge-ops/edge-cache-clean.sh 755
put "$tmp/edge-cache-clean.service" /etc/systemd/system/edge-cache-clean.service 644
put "$here/edge-cache-clean.timer" /etc/systemd/system/edge-cache-clean.timer 644
run systemctl daemon-reload
if [ "$journal_changed" = 1 ]; then run systemctl restart systemd-journald; fi
run systemctl enable --now edge-cache-clean.timer
if [ "$dry" = 1 ]; then echo "dry run: nothing changed"; else echo installed; fi
