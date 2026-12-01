#!/usr/bin/env bash
# Run ON the vlmpi as the vlmpi user. NO sudo. Installs the vision-node natively (venv + systemd USER units).
# Starts nothing. Safe to re-run, also after a partial run: every step checks before it acts, and an existing
# verifier/secret or config is never overwritten.
#   bash ~/edge-vision/stage/deploy/vlmpi/install.sh <tailscale-ip>
# Keep apostrophes out of ${VAR:?message} words: bash reads them as an opening quote (that was the first version's bug).
set -euo pipefail

BIND="${1:?usage: install.sh TAILSCALE_IP (the address this node listens on, e.g. 100.x.y.z)}"
case "$BIND" in
  0.0.0.0|::|"") echo "refusing a wildcard bind"; exit 2 ;;
esac
case "$BIND" in
  *[!0-9a-fA-F.:]*) echo "bad address: $BIND"; exit 2 ;;
esac

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STAGE="$(cd "$HERE/../.." && pwd)"
BASE="$HOME/edge-vision"
UNITS="$HOME/.config/systemd/user"

python3 -c 'import sys; assert sys.version_info >= (3, 11), sys.version' || { echo "need Python >= 3.11"; exit 1; }

umask 077
mkdir -p "$BASE/app" "$BASE/config" "$BASE/secrets/verifiers" "$BASE/frames/livingroom"   # frames/<source id>: demo images, never written by the node
mkdir -p "$BASE/creds/presence"                                                            # ca.pem + <node_id>.cred, copied by hand
chmod 700 "$BASE/secrets" "$BASE/secrets/verifiers" "$BASE/creds" "$BASE/creds/presence"

# code: the packages and the contract files they validate against (replaced as a whole, so a partial copy heals).
# simesp32 is the node protocol engine the presence node reuses.
rm -rf "$BASE/app/vision_node" "$BASE/app/presence" "$BASE/app/simesp32" "$BASE/app/contracts"
cp -r "$STAGE/services/vision-node/vision_node" "$BASE/app/vision_node"
cp -r "$STAGE/services/presence-node/presence" "$BASE/app/presence"
cp -r "$STAGE/tools/sim-esp32/simesp32" "$BASE/app/simesp32"
mkdir -p "$BASE/app/contracts/openapi"
cp "$STAGE/contracts/openapi/vision-node-internal.yaml" "$BASE/app/contracts/openapi/"
for f in announce state ack; do cp "$STAGE/contracts/$f.schema.json" "$BASE/app/contracts/"; done
find "$BASE/app" -name __pycache__ -prune -exec rm -rf {} +

# venv, wheels only (fails loudly if a pinned wheel does not exist for aarch64 / this Python). Re-creates a half-made venv.
if [ ! -x "$BASE/venv/bin/python" ] || ! "$BASE/venv/bin/python" -c 'import sys' 2>/dev/null; then
  rm -rf "$BASE/venv"
  python3 -m venv "$BASE/venv"
fi
"$BASE/venv/bin/python" -m pip install --quiet --disable-pip-version-check --only-binary=:all: -r "$HERE/requirements-vlmpi.txt"

# config (non-secret). An existing file is KEPT; the new rendering goes next to it when it differs, for you to diff.
render() { sed -e "s|__HOME__|$HOME|g" -e "s|__BIND__|$BIND|g" "$1"; }
render "$HERE/vision-node.json.template" > "$BASE/config/vision-node.json.new"
if [ -f "$BASE/config/vision-node.json" ]; then
  if cmp -s "$BASE/config/vision-node.json" "$BASE/config/vision-node.json.new"; then
    rm -f "$BASE/config/vision-node.json.new"
  else
    echo "kept existing config/vision-node.json (new rendering: config/vision-node.json.new)"
  fi
else
  mv "$BASE/config/vision-node.json.new" "$BASE/config/vision-node.json"
fi
if [ ! -f "$BASE/config/presence.json" ]; then
  render "$HERE/presence.json.template" > "$BASE/config/presence.json"
fi

# The presence node's own secret for vision-node: both ends are on this host, so it is made here and never leaves it.
# Created only when missing (never rotated behind your back); the verifier is re-derived from the secret that exists.
if [ ! -s "$BASE/secrets/presence.secret" ]; then
  head -c 32 /dev/urandom | base64 | tr -d '\n' > "$BASE/secrets/presence.secret"
  rm -f "$BASE/secrets/verifiers/presence.sha256"
fi
if [ ! -s "$BASE/secrets/verifiers/presence.sha256" ]; then
  tr -d '\n' < "$BASE/secrets/presence.secret" | sha256sum | cut -d' ' -f1 | tr -d '\n' > "$BASE/secrets/verifiers/presence.sha256"
fi
chmod 600 "$BASE/secrets/presence.secret" "$BASE/secrets/verifiers/presence.sha256"

if [ ! -f "$BASE/config/whisper.env" ]; then
  render "$HERE/whisper.env.template" > "$BASE/config/whisper.env"
fi
command -v ffmpeg >/dev/null 2>&1 || echo "note: ffmpeg is not installed: speech accepts 16 kHz mono WAV only (webm/m4a/aac need it)"

if [ ! -f "$BASE/config/llama.env" ]; then
  render "$HERE/llama.env.template" > "$BASE/config/llama.env"
fi

# units (code, not configuration: refreshed on every run); nothing is enabled or started.
# systemd does not expand ${VAR} in the first word of ExecStart, so the llama-server path is rendered in from llama.env.
env_binary() {  # $1 = env file, $2 = variable naming an executable; prints it or stops the install
  local v
  v="$(sed -n -e "s/^$2=//p" "$1" | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/')"
  case "$v" in
    /*) ;;
    *) echo "$(basename "$1"): $2 must be an absolute path" >&2; return 1 ;;
  esac
  case "$v" in
    *[!A-Za-z0-9_./+-]*) echo "$(basename "$1"): $2 has characters that are not allowed in a unit path" >&2; return 1 ;;
  esac
  [ -x "$v" ] || { echo "$(basename "$1"): $2 is not an executable file: $v" >&2; return 1; }
  printf '%s' "$v"
}
VLM_BIN="$(env_binary "$BASE/config/llama.env" VLM_BIN 2>&1)" || { echo "$VLM_BIN"; exit 1; }
WHISPER_BIN="$(env_binary "$BASE/config/whisper.env" WHISPER_BIN 2>&1)" || { echo "$WHISPER_BIN"; exit 1; }
mkdir -p "$UNITS"
sed -e "s|__VLM_BIN__|$VLM_BIN|" "$HERE/llama-vision.service.template" > "$UNITS/llama-vision.service"
sed -e "s|__WHISPER_BIN__|$WHISPER_BIN|" -e "s|__WHISPER_LIB_DIR__|$(dirname "$WHISPER_BIN")|" \
  "$HERE/whisper-vision.service.template" > "$UNITS/whisper-vision.service"
cp "$HERE/vision-node.service" "$HERE/vision-presence.service" "$UNITS/"
systemctl --user daemon-reload || echo "note: systemctl --user is not available in this shell; run daemon-reload in a login session"

# offline self-check: the node must load its config and contract. An upgrade can remove a config key, so the kept config may
# no longer load: then the new rendering is checked instead and you are told to adopt it before (re)starting the node.
check_config() {  # $1 = config file
  ( cd "$BASE/app" && PYTHONPATH="$BASE/app" "$BASE/venv/bin/python" - "$1" <<'PY'
import sys
from vision_node.config import load_config
from vision_node.contract import Contract
c = load_config(sys.argv[1]).validate(mock=False)
Contract(c.contracts_dir)
print("config + contract OK:", c.host, c.port, "whisper", c.whisper_enabled, "vlm_max_side", c.vlm_max_side)
PY
  )
}
if ! check_config "$BASE/config/vision-node.json"; then
  [ -f "$BASE/config/vision-node.json.new" ] || { echo "config/vision-node.json does not load"; exit 1; }
  check_config "$BASE/config/vision-node.json.new" || { echo "the new rendering does not load either"; exit 1; }
  echo "ACTION REQUIRED: the existing config/vision-node.json is not valid for this version."
  echo "     Adopt config/vision-node.json.new before (re)starting vision-node."
fi

echo
if [ -s "$BASE/secrets/verifiers/agent.sha256" ]; then
  echo "verifier present (not touched)"
else
  echo "TODO verifier: write the 64 hex characters (sha256 of the agent secret, no trailing newline) to"
  echo "     $BASE/secrets/verifiers/agent.sha256 and chmod 600 it"
fi
[ -s "$BASE/secrets/verifiers/gateway.sha256" ] \
  || echo "TODO gateway speech verifier: $BASE/secrets/verifiers/gateway.sha256 (deploy/runbooks/v24.md)"
echo "TODO once, by hand with sudo:  sudo loginctl enable-linger $(id -un)"
echo "Then:  systemctl --user enable --now llama-vision whisper-vision vision-node      (nothing has been started)"
echo "Presence node (optional): set broker_host in config/presence.json, copy creds into creds/presence/, then"
echo "       systemctl --user enable --now vision-presence"
