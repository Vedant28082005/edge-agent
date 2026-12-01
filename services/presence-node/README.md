# presence-node: a hub motion sensor from the vision node

A small daemon that joins the Edge Home hub like any node (MQTT over TLS, its own user and ACL) and asks vision-node, every
`poll_s` seconds (default 45), "is a person visible?" about one frame source (`POST /v1/vlm/snapshot`, mode `yesno`).
It runs on the vlmpi next to vision-node. Not deployed by anything in this repo until you do it (`deploy/vlmpi/README.md`).

## What the hub sees

* node id `esp32-<12 hex of sha256(label)>`, `hw=vision-node`, `fw=presence-<version>` (never mistaken for a board);
* one endpoint `presence`, type `sensor`, one capability `motion` (bool, `interval_s` = poll period). **No actuator**: nothing
  an automation or the assistant could set; `set` commands are refused (`unsupported`).

| The daemon | Node status | `motion` state |
|---|---|---|
| got "yes" / "no" for the current frame | `online` | `true` / `false` |
| cannot reach vision-node, timeout, refused key, no frame, bad or unexpected answer | `offline` at once | nothing published |
| node busy, rate limited or answered "unsure" | unchanged until `max_age_s` (default 2 x poll + 15 = 105 s), then `offline` | nothing published |
| has no answer yet, or the process / broker link is gone (LWT) | `offline` | nothing published |

**"Unknown" is the offline status.** A bool sensor has no third value, so the daemon never makes one up: `false` is published only
for a real "no". The hub keeps the last value while the node is offline; the readers treat it as unknown: rule conditions on it
are not met and `duration_in_state` ignores offline time (`contracts/automations.md` invariant 10), and the assistant says
"unknown".

**One departure from `contracts/mqtt.md`:** its connect lifecycle publishes status `online` first. A connected presence node with
nothing to say publishes `offline` instead (the payloads themselves are contract-exact). State is published before `online`, so
an old value is never shown as current.

## Key

vision-node accepts a second caller with its own secret (contract 1.2.0), limited to yes/no snapshots. `install.sh` creates
`~/edge-vision/secrets/presence.secret` on the vlmpi (both ends are there; it never leaves the host) and its verifier. Both
files belong to the same Linux user as vision-node, so this separates scopes on the wire, not users on the box.

## Code

The node protocol is not re-implemented: `presence/node.py` subclasses the sim-esp32 engine (`tools/sim-esp32/simesp32`), which
validates every announce, state and ack against `contracts/`. `vision.py` is the one HTTP call; `config.py` the closed config
(`deploy/vlmpi/presence.json.template`). Logs carry fixed reason codes only.

```powershell
.venv\Scripts\python.exe -m pytest services/presence-node            # in-memory broker, fake vision node
.venv\Scripts\python.exe -m pytest tools/e2e/test_presence_vision.py # against a real vision-node process (mock model)
```
