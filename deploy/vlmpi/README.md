# vision-node on the vlmpi, native (no Docker, VLM only)

Runs the existing `services/vision-node` (contract `vision-node-internal.yaml` 1.0.0, unchanged) as a venv + systemd **user**
units on the vlmpi (Pi 5, 4 GB, Debian 13, Python 3.13): `llama-vision` (llama-server, Qwen3-VL-2B Q4_K_M + mmproj Q8_0,
`-c 1024 -np 1 -t 4`, 127.0.0.1:8081) and `vision-node` (listens on the Tailscale address 100.122.169.70, port 8300,
`X-Service-Secret`). Speech runs on whisper.cpp (`ggml-tiny.en-q5_1`) as a third user unit, `whisper-vision` (127.0.0.1:8082, rendered by
`install.sh` from `~/edge-vision/config/whisper.env`, output discarded because whisper.cpp prints transcripts). The node runs one
heavy job at a time, speech first, so whisper and the VLM never compete for the Pi. `/health` lists both models and is `ok` only
when both are up. ffmpeg is needed for webm/m4a/aac; 16 kHz mono WAV passes without it. Images are downscaled to 224 px (`limits.vlm_max_side`) before
llama-server. `MemoryMax` values are `[est]`. Logs: llama-server runs with `--log-disable` and stdout discarded; vision-node logs
WARNING and above only (journald on the SD card stays tiny).

`llama-vision.service` is rendered by `install.sh` from `llama-vision.service.template`: systemd does not expand `${VAR}` in the
first word of `ExecStart`, so the llama-server path from `~/edge-vision/config/llama.env` (`VLM_BIN`) is written in literally.
`install.sh` refuses a `VLM_BIN` that is not an absolute, executable path.

## Steps (from the PC, one at a time; only the sudo prompts need passwords)

1. Ship the code and run the no-sudo installer (starts nothing, sends no secret; re-run it any time, it keeps your config,
   `llama.env` and verifier, and writes `vision-node.json.new` if the template changed):
   ```powershell
   tools\vlmpi-deploy.ps1
   ```
2. **The API secret, without it ever being shown.** It is created on the brain (file owned by `edge-agent`, mode 600, the same
   convention as `tools/setup-pi-brain.sh`). Only its SHA-256 (the verifier) goes to the vlmpi. A: create the secret if it does not exist
   and leave the verifier in a temporary file in your brain home (sudo password prompt):
   ```powershell
   ssh -t homebench@100.82.120.100 "sudo test -s /etc/edge-agent/secrets/vision-node-api.secret && echo 'secret exists, keeping it' || { openssl rand -base64 32 | tr -d '\n' | sudo tee /etc/edge-agent/secrets/vision-node-api.secret >/dev/null; sudo chown edge-agent:edge-agent /etc/edge-agent/secrets/vision-node-api.secret; sudo chmod 600 /etc/edge-agent/secrets/vision-node-api.secret; echo 'secret created'; }; sudo cat /etc/edge-agent/secrets/vision-node-api.secret | tr -d '\n' | openssl dgst -sha256 -r | cut -d' ' -f1 > ~/.vn-verifier; chmod 600 ~/.vn-verifier; echo verifier-chars: `$(wc -c < ~/.vn-verifier)"
   ```
   It should end with `verifier-chars: 65` (64 hex plus a newline). B: copy the verifier brain to vlmpi through this PC without writing
   it to disk here (it is a hash, not the secret, and nothing is printed):
   ```powershell
   scp -3 homebench@100.82.120.100:.vn-verifier vlmpi@100.122.169.70:edge-vision/secrets/verifiers/agent.sha256
   ```
   C: strip the newline into a private temporary file, move it into place, THEN set mode 600 (the `mv` brings the new file's own
   mode, so the `chmod` must come last), check, and delete the temporary file on the brain:
   ```powershell
   ssh vlmpi@100.122.169.70 "umask 077 && tr -d '\n' < ~/edge-vision/secrets/verifiers/agent.sha256 > ~/edge-vision/secrets/verifiers/agent.sha256.tmp && mv ~/edge-vision/secrets/verifiers/agent.sha256.tmp ~/edge-vision/secrets/verifiers/agent.sha256 && chmod 600 ~/edge-vision/secrets/verifiers/agent.sha256 && stat -c '%a %U %s bytes' ~/edge-vision/secrets/verifiers/agent.sha256"
   ssh homebench@100.82.120.100 "shred -u ~/.vn-verifier 2>/dev/null || rm -f ~/.vn-verifier"
   ```
   Expect `600 vlmpi 64 bytes`.

   **About the trailing newline.** The verifier is the SHA-256 of the secret text *without* a trailing newline, because the agent
   strips whitespace from the secret file before sending it and the node hashes exactly what it receives. So the command in A pipes
   the secret through `tr -d '\n'` before hashing (a plain `sha256sum secret-file` would be wrong if the file ever ends in a
   newline). The verifier file itself may or may not end in a newline: the node strips it when reading, step C just makes it exactly 64 bytes.
3. **sudo, once, by hand** if not done yet (user units keep running without a login):
   ```powershell
   ssh -t vlmpi@100.122.169.70 "sudo loginctl enable-linger vlmpi"
   ```
4. Re-render the units (picks up the literal llama path), then start vision-node and look at its health:
   ```powershell
   ssh vlmpi@100.122.169.70 "systemctl --user daemon-reload && systemctl --user enable --now llama-vision vision-node; sleep 8; systemctl --user --no-pager status llama-vision vision-node | head -24; curl -s http://100.122.169.70:8300/health"
   ```
   `/health` should show `"ok":true` and a single model (`qwen3-vl-2b-q4`, loaded). `ok:false` with the model loaded means
   MemAvailable is below the 400 MB guard.
5. Smoke test with a real image, from the PC (details below):
   ```powershell
   tools\vision-node-smoke.ps1 -Image C:\path\to\photo.jpg
   ```

Stop: `systemctl --user disable --now vision-node llama-vision`. Update: re-run step 1, then
`ssh vlmpi@100.122.169.70 "systemctl --user restart llama-vision vision-node"`.

## Smoke test and expected timings

`tools\vision-node-smoke.ps1` copies `tools/vision-node-smoke.py` and your image(s) to the brain, runs it there with `sudo` (the
brain sudo password; the secret is read as root from its file and never leaves the brain or appears in output), and removes the
temporary files. This also proves the exact path the agent will use: brain to `100.122.169.70:8300`. `-Via local -SecretFile F` runs it
on the PC instead if you have placed a secret file yourself. It prints health, then yes/no, short text and JSON with wall time,
the node's own `latency_ms`/`queue_ms` and the expected value, varying the question so the node's 30 s answer cache does not hide
the real time.

| Call | Expected on the vlmpi | Source |
|---|---|---|
| yes/no | about 2.3 s | benchmark `[measured]` |
| trimmed JSON (person + a short note) | about 7 s | benchmark `[measured]` |
| short sentence (40 tokens) | about 5.5 s | `[est]`, no measurement yet |

Add the network round trip (milliseconds on Tailscale) and, for the very first call after a restart, a few extra seconds while the
model pages in. A call above 3x expected is flagged SLOW. Latencies printed by the script are `[measured]` on this node, whatever
they are.

## Brain side (not done here)

`deploy/config/agent.json` needs `"sched": {"nodes": {"vision": {"enabled": true, "base_url": "http://100.122.169.70:8300"}}}`, and
`deploy/compose.yml` must mount `vision-node-api.secret` into the agent container only (it does not today); the tailnet ACL must allow
pi-brain to reach the vlmpi on 8300.


## Camera-free demo: the `livingroom` folder source (vision-node 1.1.0)

`install.sh` creates `~/edge-vision/frames/livingroom/` and the config template declares it as the node's source `livingroom`. The node serves
the images in it in name order, one per snapshot, and never writes there. Put two or three photos in (an empty livingroom, a person):

```powershell
scp C:\path\livingroom-empty.jpg vlmpi@100.122.169.70:edge-vision/frames/livingroom/1-empty.jpg
scp C:\path\livingroom-person.jpg vlmpi@100.122.169.70:edge-vision/frames/livingroom/2-person.jpg
```

An EXISTING `~/edge-vision/config/vision-node.json` is never overwritten by the installer, so after upgrading to 1.1.0 look at what
changed and adopt it, then restart:

```powershell
ssh vlmpi@100.122.169.70 "diff ~/edge-vision/config/vision-node.json ~/edge-vision/config/vision-node.json.new"
ssh vlmpi@100.122.169.70 "mv ~/edge-vision/config/vision-node.json.new ~/edge-vision/config/vision-node.json && systemctl --user restart vision-node && sleep 5 && curl -s http://100.122.169.70:8300/health"
```

`/health` then reports `"contract_version":"1.1.0"`. Test the snapshot operation itself (the smoke test also does the upload calls):

```powershell
tools\vision-node-smoke.ps1 -Image C:\path\livingroom-person.jpg -Source livingroom
```

The agent reaches the same source through `sched.nodes.vision.snapshot_sources` (`[{"source_id": "livingroom", "room": "<the hub room name>"}]`),
so "what do you see in the living room?" and "is anyone in the living room?" work from the chat with no upload. Until the node is upgraded, an agent
with that config simply finds the node has no snapshot (a 404 is handled neutrally) and answers uploads as before.

## Presence node: a hub motion sensor, camera-free demo

`services/presence-node` (see its README) asks vision-node about the `livingroom` source every 45 s (`poll_s`) and reports
`motion` to the hub. **Unknown is shown as the node being offline, never as "empty".** It needs vision-node contract 2.1.0.
Memory: about 40 MB `[est]`; one yes/no costs about 3.5 s `[measured]` of the single model slot per poll.

Run the steps in order. Steps 3 to 6 should take under 10 minutes (the provisioning session expires).

1. Ship and install (starts nothing; creates the presence key on the vlmpi):
   ```powershell
   tools\vlmpi-deploy.ps1
   ```
2. Adopt the new node config (adds the presence verifier) and restart vision-node:
   ```powershell
   ssh vlmpi@100.122.169.70 "mv ~/edge-vision/config/vision-node.json.new ~/edge-vision/config/vision-node.json && systemctl --user restart vision-node && sleep 5 && curl -s http://100.122.169.70:8300/health"
   ```
   `/health` shows `"contract_version":"2.2.0"` (2.1.0 before the v27 update).
3. Provision the node from the PC (asks for the admin password; writes git-ignored credentials, prints node id and broker):
   ```powershell
   tools\sim-node\provision-sim.ps1 -NodeId presence-livingroom -GatewayUrl https://<pi-brain gateway url>
   ```
4. Copy the two credential files to the vlmpi (`<node id>` is the `esp32-...` the script printed):
   ```powershell
   scp tools\sim-node\.sim\<node id>\ca.pem tools\sim-node\.sim\<node id>\<node id>.cred vlmpi@100.122.169.70:edge-vision/creds/presence/
   ssh vlmpi@100.122.169.70 "chmod 600 ~/edge-vision/creds/presence/*"
   ```
5. Put the broker address (the host the script printed) into the config and check it:
   ```powershell
   ssh vlmpi@100.122.169.70 "sed -i 's/REPLACE_WITH_BROKER_ADDRESS/<broker address>/' ~/edge-vision/config/presence.json && cd ~/edge-vision/app && ~/edge-vision/venv/bin/python -m presence --config ~/edge-vision/config/presence.json --check"
   ```
6. Put ONE photo in the source and start the node (no sudo):
   ```powershell
   ssh vlmpi@100.122.169.70 "rm -f ~/edge-vision/frames/livingroom/*"
   scp C:\path\livingroom-empty.jpg vlmpi@100.122.169.70:edge-vision/frames/livingroom/frame.jpg
   ssh vlmpi@100.122.169.70 "systemctl --user enable --now vision-presence && sleep 10 && systemctl --user --no-pager status vision-presence | head -8"
   ```
7. In the dashboard (Admin, pending nodes) approve it: name `Living room presence`, room `Living room`.

### Demo: flip presence by swapping the photo

Keep exactly one file in the folder (with several, the source cycles through them). Each change shows within 45 s.

```powershell
scp C:\path\livingroom-person.jpg vlmpi@100.122.169.70:edge-vision/frames/livingroom/frame.jpg
```
Presence turns **on**. Copy the empty-room photo back and it turns **off**.

```powershell
ssh vlmpi@100.122.169.70 "rm ~/edge-vision/frames/livingroom/frame.jpg"
```
No frame means **unknown**: the sensor shows offline (not "no motion"). Stopping vision-node does the same
(`ssh vlmpi@100.122.169.70 "systemctl --user stop vision-node"`, then `start`). Chat: "is there motion in the living room?"
reads this sensor; "is anyone in the living room?" still takes a live snapshot.

### Example automation: lamp on when someone appears

`docs/examples/automation-presence-lamp.json`: when `motion` of Living room presence changes from `false` to `true`, turn the lamp
on (cooldown 60 s). Create it in the dashboard's Automations tab with the same fields, or `POST /automations` with that JSON after
replacing `ep_aaaaaaaa` (presence) and `ep_bbbbbbbb` (lamp) with your endpoint ids. `from: false` means it fires only after a real
"empty", so it does not fire on the node's very first reading. For "turn it off when empty", use `duration_in_state` `motion` =
`false` for 120 s: offline time never counts.

Stop: `systemctl --user disable --now vision-presence`. The deploy also needs the S16 gateway and agent changes on pi-brain
(offline sensor = unknown in conditions and chat).

Speech smoke test (uses the sample clip on the vlmpi):

```powershell
toolsision-node-smoke.ps1 -Transcribe
```

**Speech from the dashboard.** The gateway calls `POST /v1/stt` with its own key (`gateway-vision.secret` on the brain, only its hash
at `~/edge-vision/secrets/verifiers/gateway.sha256`). The dashboard records, converts to 16 kHz mono WAV in the browser and shows the
transcript for you to send, so ffmpeg is not needed for it. Steps: `deploy/runbooks/v24.md`.
