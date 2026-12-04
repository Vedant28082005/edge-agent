# Touch panel on pi-brain (`edge-panel.service`)

Uno touch panel on a USB port of the brain, talking to the gateway on `http://127.0.0.1:8000` as the `member` account
`panel`. Independent of the v23/v24 rollout: nothing here changes, restarts or rebuilds another service, and no eval
is run. **None of these steps has been run on a Pi yet.**

Run every block in PowerShell 5.1, from a checkout that has these files, with the Uno sketch already flashed. Close any
bridge or Serial Monitor on the PC. Each block is one command; do them in order.

The gateway needs no `Host` or forwarded-proto header: it is plain HTTP on loopback (`tailscale serve` adds HTTPS for
other devices only). The unit cannot be ordered after the gateway (a container, not a unit); the bridge retries.

## 0. Variables and starting point

```powershell
$n = (Import-PowerShellDataFile tools\nodes.psd1).brain; $brain = "$($n.User)@$($n.Host)"; $brain
```

```powershell
ssh $brain 'curl -s -o /dev/null -w %{http_code} http://127.0.0.1:8000/devices'
```

Expected `401` (the gateway answers). Anything else: stop, check `GATEWAY_PUBLISH` in `~/edge-agent/deploy/.env`.

```powershell
ssh $brain 'systemctl --version | head -n 1; test -d /etc/edge-agent/secrets && echo secrets-dir-ok'
```

Expected `secrets-dir-ok`. With systemd older than 254 the restart delay stays 5 s (harmless warning in the log).

## 1. Serial library

```powershell
ssh -t $brain 'sudo apt-get install -y --no-install-recommends python3-serial'
```

## 2. Service user

```powershell
ssh -t $brain 'id edge-panel >/dev/null 2>&1 || sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin edge-panel; id edge-panel'
```

The user is **not** added to `dialout`: the unit grants that group to the service only.

## 3. Copy the files

```powershell
.\tools\deploy-panel.ps1
```

## 4. Install the bridge and the unit

```powershell
ssh -t $brain 'sudo sh ~/edge-agent/panel/install.sh'
```

## 5. Password file

```powershell
ssh -t $brain 'sudo sh ~/edge-agent/panel/set-password.sh'
```

Type the `panel` account's password at the hidden prompt. Expected `600 root:root /etc/edge-agent/secrets/panel.password`.

## 6. Stable device name

Plug the Uno into the brain, then:

```powershell
ssh $brain 'ls /dev/ttyACM* /dev/ttyUSB* 2>/dev/null'
```

Use the path it prints (clones with a CH340 are usually `/dev/ttyUSB0`) instead of `/dev/ttyACM0` here:

```powershell
ssh $brain 'udevadm info -q property -n /dev/ttyACM0 | grep -E ''^ID_(VENDOR_ID|MODEL_ID|SERIAL)='''
```

Put the two 4-digit values into the next command (`ID_VENDOR_ID` first, then `ID_MODEL_ID`):

```powershell
$vendorId = 'XXXX'; $productId = 'XXXX'
```

```powershell
ssh -t $brain "sudo sh ~/edge-agent/panel/install-udev.sh $vendorId $productId"
```

Unplug the Uno, plug it back, then:

```powershell
ssh $brain 'ls -l /dev/edge-panel'
```

Expected a link to `ttyACM0` or `ttyUSB0`.

## 7. Start

```powershell
ssh -t $brain 'sudo systemctl enable --now edge-panel'
```

```powershell
ssh $brain 'sleep 15; systemctl is-active edge-panel'
```

Expected `active`.

```powershell
ssh -t $brain 'sudo journalctl -u edge-panel -n 30 --no-pager'
```

Expected `serial port open`, `logged in`, and no `gateway link down` after it.

```powershell
.\tools\deploy-panel.ps1 -VerifyOnly
```

## 8. At the panel

1. The link dot goes green and the Bedroom and Living room devices appear, within about 30 s `[est]`. A sketch that
   has never been calibrated asks for the two crosses first.
2. Tap a light: it switches, the tile follows within about a second `[est]`, the panel shows `Done`. Tap again to
   switch it back. Repeat a few times with the fan, and switch it once from the dashboard: the tile follows within 20 s.
   Run a scene that changes several devices: every tile ends up right. No tile shows `OFFLINE` unless the node really
   is offline.
3. Hold a `risk: confirm` device (marked `HOLD`) for 1 s if the panel has one: `Use the app`, and nothing happens.
4. Run a scene (create one first with `tools\scenes\make-scene.ps1`).
5. Unplug the Uno, wait 10 s, plug it back: it recovers by itself within about a minute `[est]`.
6. Gateway restart: do not restart it just for this. At the next planned restart the tiles show unknown, then recover.

The System screen only means a service **answered**. It does not show that a model is loaded or that no node is pending.

## Updating the bridge later

```powershell
.\tools\deploy-panel.ps1
```

```powershell
ssh -t $brain 'sudo sh ~/edge-agent/panel/install.sh'
```

```powershell
ssh -t $brain 'sudo systemctl restart edge-panel'
```

`deploy-panel.ps1` only copies to `~/edge-agent/panel`: without `install.sh` the service keeps running the old file.
After a password change, run step 5 and then the restart above.

If a tile still shows `OFFLINE` after a tap, see whether the node itself dropped:

```powershell
ssh $brain 'cd ~/edge-agent/deploy && docker compose logs --since 10m device-hub | grep -E ''is (online|offline)'''
```

and, from the PC, watch what the gateway says after a set (it really switches the device):

```powershell
.\tools\panel\probe_set.ps1 -BaseUrl https://homebench.YOURTAILNET.ts.net
```

## If the serial port is busy or missing

```powershell
ssh -t $brain 'sudo fuser -v /dev/edge-panel'
```

Shows who holds it (install `psmisc` if `fuser` is missing). Close that program; stop it only if you know what it is.
Usual causes: a bridge started by hand, a serial monitor, `ModemManager` (the udev rule tells it to ignore the Uno), or
`serial-getty` on that port.

```powershell
ssh $brain 'systemctl is-active ModemManager serial-getty@ttyACM0 serial-getty@ttyUSB0'
```

```powershell
ssh -t $brain 'sudo journalctl -u edge-panel -n 50 --no-pager'
```

| Log line | Meaning |
|---|---|
| `serial: ... No such file or directory` | Uno unplugged, or the udev rule does not match (step 6) |
| `serial: ... Resource temporarily unavailable` / `busy` | another program holds the port |
| `login refused (HTTP 401)` | wrong password or disabled account: step 5, then restart |
| `login refused (HTTP 429)` | lockout; it waits by itself. Do not keep restarting the service |
| `gateway link down` | gateway not answering; it retries every 20 s |

On the PC, a busy `COM` port means the Serial Monitor or another bridge has it open.

The gateway sees the panel and every `tailscale serve` user as the same address, so repeated wrong passwords here also
count against the shared per-address login limit (20 in 15 minutes).

## Rollback

```powershell
ssh -t $brain 'sudo systemctl disable --now edge-panel'
```

```powershell
ssh -t $brain 'sudo rm -rf /etc/systemd/system/edge-panel.service /etc/udev/rules.d/99-edge-panel.rules /usr/local/lib/edge-panel /etc/edge-agent/secrets/panel.password'
```

```powershell
ssh -t $brain 'sudo systemctl daemon-reload && sudo udevadm control --reload-rules'
```

```powershell
ssh -t $brain 'sudo userdel edge-panel; rm -rf ~/edge-agent/panel'
```

`python3-serial` can stay. If the panel is gone for good, disable the `panel` account in the dashboard (Admin, users).
