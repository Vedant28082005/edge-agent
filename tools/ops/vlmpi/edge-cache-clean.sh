#!/bin/sh
# Weekly (edge-cache-clean.timer): clears the apt package cache and the pip cache of one user. Nothing else: no venv, no
# model, no config. Usage: edge-cache-clean.sh USER [--dry-run]
set -eu
user=${1:?usage: edge-cache-clean.sh USER [--dry-run]}
dry=0
[ "${2:-}" = "--dry-run" ] && dry=1
home=$(getent passwd "$user" | cut -d: -f6)
[ -n "$home" ] && [ "$home" != "/" ] || { echo "no home directory for $user" >&2; exit 1; }

size() { du -sm "$1" 2>/dev/null | cut -f1 || true; }
echo "before: apt $(size /var/cache/apt/archives) MB, pip $(size "$home/.cache/pip") MB"
if [ "$dry" = 1 ]; then
    echo "would run: apt-get clean; remove $home/.cache/pip (as $user)"
    exit 0
fi
apt-get clean
# as the user, so that a link planted in the home directory cannot make root delete something else
[ ! -d "$home/.cache/pip" ] || runuser -u "$user" -- rm -rf -- "$home/.cache/pip"
echo "after: apt $(size /var/cache/apt/archives) MB, pip $(size "$home/.cache/pip") MB"
