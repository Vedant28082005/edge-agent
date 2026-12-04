# Touch panel bridge

Arduino Uno + 2.4" TFT on USB serial, driven by `panel_bridge.py`, which talks to the gateway as the `member` account
`panel` (rooms Bedroom and Living room). On the brain it runs as `edge-panel.service`: see `deploy/runbooks/panel.md`.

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

The first two need `pyserial` for a real port (`--probe` does not). The tests need only `pytest`: they use a mock
gateway on 127.0.0.1 and a fake serial port.

## What it does

- Never confirms a `risk: confirm` action: the panel shows "Use the app".
- A tap sets the opposite of what the screen shows: one write, then one read. A tap on an outdated list does nothing.
- Devices are read every 20 s; scenes and service health every 60 s.
- Gateway unreachable or not logged in: devices show as unknown, System shows unknown, and it retries.
- Login refused: it waits (429: `Retry-After`; wrong password: 5 minutes, doubling) and never hammers.
- Serial unplug or write error: it reopens the port, waiting 1 s up to 30 s.
- The screen holds at most 12 devices and 6 scenes; names are cut to 11 ASCII characters.

## What the System screen means

`/system/health` "up" only means a service **answered**. "LLM" is the agent service answering, not the model working.
"Vision" and "speech" are both the vision-node answering, not its models being loaded. The pending-node count is
admin-only, so it is always sent as 0: it does **not** mean that nothing is pending. See `PROPOSALS.md`.

## Serial protocol

Listed at the top of `panel_bridge.py`. It was taken from the bridge code, not from the sketch. The sketch goes in
`firmware/tft_panel/`.
