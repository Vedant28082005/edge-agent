# Touch panel v2 on pi-brain

Faster updates over the gateway WebSocket, lighter touch, swipe scrolling, a PIN-locked Admin tab. No gateway change,
no contract change, no new package on the brain. **None of these steps has been run on a Pi or on the Uno yet.**

Order: **bridge first** (the v1.3 sketch keeps working with it), **then the sketch**, **then the two secrets**.

Needs `panel.md` done (service user, udev rule, `panel` password). If the panel was never installed: do `panel.md`
steps 0, 1, 2, 5 and 6 first, then continue here.

Run every block in PowerShell 5.1, from a checkout that has these files. One command per block, in order.

## 0. Variables, test packages, backup of what runs now

```powershell
$n = (Import-PowerShellDataFile tools\nodes.psd1).brain; $brain = "$($n.User)@$($n.Host)"; $brain
```

```powershell
.\.venv\Scripts\python.exe -m pip install -r tools\panel\requirements-dev.txt
```

No `.venv` in this checkout yet: `python -m venv .venv` first. These packages are for the tests on the PC only.

```powershell
ssh -t $brain 'sudo sh -c ''mkdir -p /root/panel-v1 && cp -p /usr/local/lib/edge-panel/panel_bridge.py /etc/systemd/system/edge-panel.service /root/panel-v1/ && ls /root/panel-v1'''
```

Expected `edge-panel.service  panel_bridge.py`. Run it **once**: running it again after step 2 would back up v2.

## 1. Copy the files

```powershell
.\tools\deploy-panel.ps1
```

Expected: the panel tests pass (about 2 minutes), then `OK: 8 files staged.`

## 2. Install and restart the bridge

```powershell
ssh -t $brain 'sudo sh ~/edge-agent/panel/install.sh'
```

Expected `installed`.

```powershell
ssh -t $brain 'sudo systemctl restart edge-panel'
```

```powershell
ssh -t $brain 'sleep 15; sudo journalctl -u edge-panel -n 20 --no-pager'
```

Expected `serial port open`, `logged in`, `websocket open: live updates`. `websocket closed (...)` followed by another
`open` is fine; the same line over and over is not (the panel then polls every 2 s).

```powershell
.\tools\deploy-panel.ps1 -VerifyOnly
```

Expected `OK: installed bridge and unit match this checkout, edge-panel is active.`

The panel still runs v1.3: check that tiles and scenes work before going on. A change made in the dashboard now shows
on the panel in about a second `[est]`.

## 3. Upload the sketch (Arduino IDE, on the PC)

Unplug the Uno from the brain, plug it into the PC. Open `tools\panel\firmware\tft_panel\tft_panel.ino`, choose board
**Arduino Uno** and its port, close any Serial Monitor, press **Upload**.

Expected: `Done uploading`, about 31080 bytes (96%) of flash and 1059 bytes (51%) of SRAM `[measured]` with arduino-cli
1.5.1, arduino:avr 1.8.8, MCUFRIEND_kbv 3.0.0, Adafruit GFX 1.13.0. Other versions give other sizes; with only about
1 KB of flash free, a larger library version could stop it fitting.

Plug the Uno back into the brain.

```powershell
ssh -t $brain 'sudo journalctl -u edge-panel -n 10 --no-pager'
```

Expected `<- 'HELLO panel1 v2'`. The calibration stored by v1 is kept.

## 4. At the panel: touch and scrolling (not yet verified on hardware)

The panel is **resistive**: it needs a real press or a fingernail, never just a brush. The v2 thresholds are estimates.

1. Open **System**, press **Test**. Touch lightly in all four corners and the middle: a dot follows, the screen shows
   `RAW x y p`. `p` is the pressure (higher = harder). Note the smallest `p` of a comfortable light touch, left side and
   right side. A touch starts above 150 / 80 / 45 (Low / Normal / High) and is kept above 85 / 45 / 25.
2. Set **Touch** on the System screen to Low, Normal or High (it is kept after power off). Dots with no finger: go lower.
   Light touches ignored: go higher.
3. With more than 6 devices or scenes: swipe up and down. The list moves by 3 (a long swipe by 6), a thin bar shows
   where you are, and no tile switches.
4. Switch a light from the dashboard: the tile follows at once. System, **Updates** says `LIVE`.

If the touch values do not fit the thresholds above, send the `p` numbers back: the two tables are at the top of the
sketch.

## 5. Latency on the real hardware

Leave the panel on **Home**, with a lamp that may be switched 40 times visible in the first six tiles:

```powershell
.\tools\panel\probe_set.ps1 -BaseUrl https://homebench.YOURTAILNET.ts.net -User YOUR_USER -Device 'Test light' -Toggles 40
```

```powershell
ssh -t $brain 'sudo journalctl -u edge-panel --since "-5 min" --no-pager | grep latency | tail -n 1'
```

Expected `latency event->redraw, last 40: p50 .. ms, p95 .. ms, max .. ms` (the count includes earlier samples since
the last restart). This is from the bridge receiving the event to the Uno saying the tile is drawn; it does not include
the node switching. Target: under 500 ms. In fake mode: p50 124 ms, p95 144 ms `[est]`.

## 6. The panel-admin account

```powershell
ssh -t $brain 'sudo python3 -I -B /usr/local/lib/edge-panel/panel_bridge.py --setup-admin'
```

Asks for an existing admin's username and password, then twice for a **new** password for `panel-admin` (at least 8
characters; not the PIN). All typed at the prompts, passwords hidden. Expected
`account panel-admin is ready; its password is stored (600).` Run again to set a new password.

## 7. The PIN

```powershell
ssh -t $brain 'sudo python3 -I -B /usr/local/lib/edge-panel/panel_bridge.py --set-pin'
```

4 to 8 digits, twice, hidden; below 6 it warns. Only a salted scrypt hash is stored. Expected
`stored a salted hash in /etc/edge-agent/secrets/panel-admin.pin (600).`

```powershell
ssh -t $brain 'sudo systemctl daemon-reload && sudo systemctl restart edge-panel'
```

```powershell
ssh -t $brain 'sudo stat -c ''%a %U:%G %n'' /etc/edge-agent/secrets/panel-admin.pin /etc/edge-agent/secrets/panel-admin.password; systemctl show edge-panel -p DropInPaths'
```

Expected two lines starting `600 root:root`, and `.../edge-panel.service.d/50-admin.conf`.

## 8. At the panel: Admin

1. **Admin** tab: keypad. Enter the PIN, `OK`. The padlock opens.
2. A wrong PIN says how many tries are left. Five wrong: locked 5 minutes, then 10, 20 and so on (at most 24 h).
3. Everything that changes something needs a **1 s hold**. Try the automations switch off and on again, and **Find**.
4. Leave the tab, or wait 60 s: it is locked again.
5. In the dashboard, Admin, activity: your actions appear under `panel-admin`.

```powershell
ssh -t $brain 'sudo journalctl -u edge-panel --since "-10 min" --no-pager | grep admin'
```

Expected `admin: unlocked` and `admin: locked`. No digit of the PIN appears anywhere.

Forgotten PIN: run step 7 again (this also ends a lockout), then the restart.

Not on the panel, on purpose ("Use the dashboard"): creating or deleting users, passwords, roles, rename, move, remove a
device, provisioning, Wi-Fi. Locks are approved in the dashboard too.

## Rollback

### Sketch: re-upload v1.3

Only if you want v1.3 back (the v2 bridge also serves it). Do this **before** rolling the bridge back, so the journal
check below works.

The v1.3 sketch is `tools/panel/firmware/tft_panel/tft_panel.ino` at commit
`5c40882567520b0caebde47fe2bb544b07bc7c31`, the only version of the file before v2. The file calls itself `v1`, not
`v1.3`; that it is exactly what was flashed has not been checked against the Uno.

```powershell
git archive --format=zip -o "$env:TEMP\panel-v13.zip" 5c40882567520b0caebde47fe2bb544b07bc7c31 tools/panel/firmware/tft_panel
```

```powershell
Expand-Archive -Force "$env:TEMP\panel-v13.zip" "$env:TEMP\panel-v13"; explorer "$env:TEMP\panel-v13\tools\panel\firmware\tft_panel"
```

Move the Uno to the PC and upload that `.ino` as in step 3. It also needs the **Adafruit TouchScreen** library.
Expected `Done uploading`. Plug the Uno back into the brain.

Check, in this order:

1. The start screen says `panel v1`.
2. The journal shows the old sketch talking:

```powershell
ssh -t $brain 'sudo journalctl -u edge-panel --since "-3 min" --no-pager | grep HELLO | tail -n 1'
```

Expected `<- 'HELLO panel1 v1'`.

3. **Tiles show:** the link dot is green and the Bedroom and Living room devices appear within about 30 s `[est]`, with
   their real states, not all `OFFLINE`. Scenes lists the scenes. There is no Admin tab.
4. **Touch registers:** on System, press **Touch test** and touch the four corners and the middle: a dot appears under
   the finger each time. Leave with **EXIT**. If the dots are off, press **Calibrate** (the stored calibration should
   still fit).
5. Tap a light on Home: it switches, the tile follows and the panel shows `Done`. Tap again to put it back.

If touch does nothing, check that the upload really finished and that the TouchScreen library was found, then repeat
the upload.

### Bridge and secrets

Then the bridge, from the backup of step 0:

```powershell
ssh -t $brain 'sudo sh -c ''cp -p /root/panel-v1/panel_bridge.py /usr/local/lib/edge-panel/ && cp -p /root/panel-v1/edge-panel.service /etc/systemd/system/ && rm -rf /etc/systemd/system/edge-panel.service.d /usr/local/lib/edge-panel/panel_ws.py /usr/local/lib/edge-panel/panel_admin.py'''
```

The two new secrets and the lockout counter:

```powershell
ssh -t $brain 'sudo rm -rf /etc/edge-agent/secrets/panel-admin.pin /etc/edge-agent/secrets/panel-admin.password /var/lib/edge-panel'
```

```powershell
ssh -t $brain 'sudo systemctl daemon-reload && sudo systemctl restart edge-panel && sleep 10 && systemctl is-active edge-panel'
```

Expected `active`. Then pause or delete the `panel-admin` account in the dashboard (Admin, users).
