#!/bin/sh
# Stores the `panel` account's password for the service (root:root 0600). Hidden prompt; never in argv or history.
# Run on pi-brain: sudo sh ~/edge-agent/panel/set-password.sh     Then restart edge-panel.
set -eu
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
[ -t 0 ] || { echo "needs a terminal (ssh -t)" >&2; exit 1; }
dir=/etc/edge-agent/secrets
[ -d "$dir" ] || { echo "$dir is missing (tools/setup-pi-brain.sh creates it)" >&2; exit 1; }
trap 'stty echo; rm -f "$dir/panel.password.tmp"' EXIT
trap 'exit 1' INT TERM
stty -echo
printf 'Password of the panel account: '
IFS= read -r first
printf '\nRepeat: '
IFS= read -r second
printf '\n'
stty echo
[ -n "$first" ] || { echo "empty password, nothing written" >&2; exit 1; }
[ "$first" = "$second" ] || { echo "they differ, nothing written" >&2; exit 1; }
umask 077
printf '%s' "$first" > "$dir/panel.password.tmp"          # printf is a shell builtin: not in the process list
chown root:root "$dir/panel.password.tmp"
chmod 600 "$dir/panel.password.tmp"
mv "$dir/panel.password.tmp" "$dir/panel.password"
stat -c '%a %U:%G %n' "$dir/panel.password"
