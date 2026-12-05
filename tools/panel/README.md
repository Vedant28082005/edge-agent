# Touch panel bridge

Arduino Uno + 2.4" TFT on USB serial, driven by `panel_bridge.py`, which talks to the gateway as the `member` account
`panel` (rooms Bedroom and Living room). On the brain it runs as `edge-panel.service`: see `deploy/runbooks/panel.md`, then
`deploy/runbooks/panel-v2.md` (v2: live updates, scrolling, Admin tab).

## Run and test on the PC

```powershell
python tools\panel\panel_bridge.py --port COM8 --fake
```

```powershell
python tools\panel\panel_bridge.py --gateway https://homebench.YOURTAILNET.ts.net --probe
```

```powershell
.\.venv\Scripts\python.exe -m pytest tools\panel\tests -q
```

```powershell
.\.venv\Scripts\python.exe tools\panel\tests\measure_latency.py
```

The first two need `pyserial` for a real port (`--probe` does not). The tests need
`tools/panel/requirements-dev.txt`: they use a mock gateway and WebSocket server on 127.0.0.1 and a fake Uno. The
sketch's touch rules are tested through a Python model (no C++ compiler on the PC), not by running the sketch.

## What it does

- Never confirms a `risk: confirm` action: the panel shows "Use the app".
- A tap sets the opposite of what the screen shows: one write, then one read. A tap on an outdated list does nothing.
  The list is outdated when devices or scenes are added, removed, renamed or reordered, not when a state changes.
- State changes arrive on the gateway WebSocket (single-use ticket) and are pushed at once, bursts gathered for
  50 ms. Devices are re-read every 60 s as a safety net, every 2 s while the socket is down (System shows `POLL 2s`),
  every 20 s with `--no-ws`. Scenes and service health every 60 s, scenes also when they change.
- Only lines that changed are sent. Everything is sent on `SYNC`, after a tap on an outdated list, and when a count or
  the list changes. Each changed line, and the tapped device's lines, go out once more about 1 s later.
- Lines are paced: 20 ms apart, 60 ms after one that repaints a tile, 300 ms after a count change. The Uno has a
  64-byte receive buffer that it does not read while drawing. A full push takes about 0.5 to 1.5 s `[est]`.
- After an accepted set the new state is shown at once and kept until the gateway reports it, or 10 s. If the set
  answered `verified: false`, the old value does not end that window. A refused or failed set shows the real state.
- Online but no `power` (or position): the last value is kept for up to 10 s, then unknown. `online: false` and a lost
  gateway show at once. While either 10 s window is open, devices are read every 2 s.
- A line lost anyway (for example during touch calibration) is only repaired when that value changes again or on a
  full push. `probe_set.ps1` prints what the gateway says about a device after a set.
- The Uno turns the link dot red after 15 s without a line. A gateway request is cut off after 6 s in total, and a `PING`
  is sent before a request when the line has been quiet for 1 s, so the longest silence is about 7 s.
- Gateway unreachable or not logged in: devices show as unknown, System shows unknown, and it retries.
- Login refused: it waits (429: `Retry-After`; wrong password: 5 minutes, doubling) and never hammers.
- Serial unplug or write error: it reopens the port, waiting 1 s up to 30 s.
- v2 sketch: up to 48 devices and 24 scenes, 6 shown, swipe to scroll; the Uno keeps only the visible 6. A v1.3
  sketch holds at most 12 devices and 6 scenes. The bridge sends 11 ASCII characters of a name; the tiles show 8.
- A `risk: confirm` tile says `HOLD` and must be held for 1 s (the sketch's rule); the answer is still `Use the app`.

## Admin tab

- The PIN is checked only here, against a salted scrypt hash (`panel-admin.pin`, root 0600, handed to the service
  by systemd). The Uno sends key presses; they are never logged. Five wrong tries lock it for 5 minutes, doubling up
  to 24 h, kept across restarts. A short PIN is protected by the file permissions more than by the hash.
- While unlocked the bridge is also logged in as `panel-admin` (role admin). The tokens are held in memory and
  discarded on lock (the gateway has no logout, so they are not revoked and expire by themselves).
- It locks after 60 s without a press, on leaving the tab, on a Uno restart or a serial reconnect.
- Changes need a 1 s hold. Resume of a paused rule is an approval by `panel-admin`; proposed or broken rules are
  approved in the dashboard. A new device gets its type as name (`Fan`, `Fan 2`) and an existing room you pick; locks
  are for the dashboard. Only member and guest accounts can be paused.
- Set up: `panel_bridge.py --setup-admin` and `--set-pin` (runbook steps 6 and 7).

## What the System screen means

v2 adds **Updates** (`LIVE` = WebSocket, `POLL 2s` = fallback).

The sketch's labels claim more than the data says (see `PROPOSALS.md` for the change, not made):

| Screen row | `OK` / `DOWN` really means |
|---|---|
| Brain (LLM) | the agent service answered or not; the model may still be broken |
| Vision (VLM) | the vision-node answered or not; its model may not be loaded |
| Speech (STT) | the same vision-node answer, not a separate check |
| Pending nodes | always a green `0`: the count is admin-only. It does **not** mean nothing is pending |
| Pi link | a line arrived from the bridge in the last 15 s; says nothing about the gateway |

## Serial protocol

Defined at the top of `firmware/tft_panel/tft_panel.ino` (lines of at most 47 characters).
