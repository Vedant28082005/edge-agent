# vision-node (pi-vision, port 8300)

Implements `contracts/openapi/vision-node-internal.yaml` (v2.2.0) **exactly**: `GET /health` (open; `?disk=1` adds the disk use for the gateway) and, behind
`X-Service-Secret`, `POST /v1/vlm/yesno`, `/v1/vlm/short`, `/v1/vlm/json`, `/v1/vlm/snapshot`, `/v1/stt`. The agent is the only
caller. The node reaches **llama-server (Qwen3-VL-2B + mmproj)** and **whisper.cpp (base.en)** over loopback; clients never do.

## Run (dev PC, no models)

```powershell
tools\vision-node-test.ps1            # venv, 140 tests, real-socket smoke   (-Image: also arm64 image + mock health, needs Docker)
.venv\Scripts\python.exe -m vision_node --mock --insecure-no-auth --port 8300   # from services\vision-node, PYTHONPATH=.
```

`--insecure-no-auth` is accepted only with `--mock` and logs a warning on every start. Without it the node refuses to start
unless `/etc/edge-agent/secrets/verifiers/agent.sha256` (hex SHA-256 of the agent's `vision-node-api.secret`) exists.
Production refuses a wildcard bind: `--host` / `http.host` must be the Tailscale address.

## Layout

| Module | Role |
|---|---|
| `app.py` | routes, request pipeline, response closing + conformance backstop (every response re-validated against the contract) |
| `contract.py` | loads the contract YAML; params and results are validated with ITS schemas (`$` patterns made strict: `\Z`) |
| `multipart.py`, `media.py` | in-RAM multipart parser (no temp files), magic-byte sniffing, header-only size/pixel checks, audio to 16 kHz WAV (ffmpeg via memfd/pipe) |
| `scheduler.py` | one heavy job at a time, 4 waiting, STT first, deadlines include queue wait; admission before the body is read |
| `schema.py` | BoundedSchema -> JSON schema for grammar-constrained decoding; strict output validation |
| `sanitize.py` | ASCII allowlist, question cleaning, STT junk filter |
| `backends.py` | `VlmBackend` / `SttBackend` protocols + mocks. `real.py`: llama-server, whisper.cpp |
| `cache.py` | 30 s cache keyed by a hash, stores the answer only |

## Decisions worth knowing

* **No persistence/logging of content.** The body is parsed from RAM (Starlette's form parser would spool to temp files).
  Logs carry operation, status, latency, queue depth; an unexpected exception logs its **class name only**. `cache_prompt:false`
  to llama-server; the systemd units discard stdout (and whisper's stderr).
* **Queue.** `admit()` rejects with 429 *before* reading a body when 4 jobs already wait (or 7 requests are in flight), so uploads cannot pile up in RAM.
  A slow uploader is cut off after 20 s (504 `timeout`).
* **yes/no** is grammar-constrained (`yes|no|unsure`); anything else (after one retry) is 502 `schema_violation`.
  **JSON** is decoded with `response_format: json_schema` (all declared fields required by the grammar), then validated again against the *request* schema
  (exact field set, types, bounds, enums, lengths, strings reduced to `SafeValue`); one retry at temperature 0.3, then 502.
* **Question as data.** Control/format characters removed, `<` `>` replaced (a chat-template token can not be formed), placed only in the user turn behind a fixed label; the system prompt is constant.
* Unknown routes answer 404 `{"error":"bad_request"}` only after authentication (outside the contract's operations; chosen because the error enum has no `not_found`).
* `truncated` on `/v1/vlm/short` is also set when the node cut the text to 240 characters.

## Deploy (pi-vision)

`deploy/compose.vision.yml` (host network, binds `VISION_BIND` only), `deploy/systemd/vision-llama-server.service`,
`vision-whisper-server.service` (+ `*.env.template`), `deploy/config/vision-node.json`, `deploy/docker/Dockerfile.vision-node`.
See `deploy/README.md` ("pi-vision"). Build: `tools\build-images.ps1 -Platform arm64 -Tag v1 -Save`, ship: `tools\deploy.ps1 -Target vision -Images -Tag v1 -Up`.

## Not verified here (needs the real Pi 4GB, real models, Docker)

See the report in the session summary; in short: RAM with VLM + whisper + node loaded together, real llama-server/whisper.cpp
request shapes and flags, ffmpeg decoding of real webm/m4a/aac, arm64 image build, all latencies `[est]`.


## Frame sources and `POST /v1/vlm/snapshot` (contract 1.1.0, additive)

`sources` in the config (`{"livingroom": {"kind": "folder", "path": "/abs/dir"}}`, at most 8) declares node-owned frame sources
(`frames.py`; a camera is another class with `grab()`/`online()`). A caller sends JSON `{source_id, mode: yesno|short, question,
max_tokens?, timeout_ms?}`: a source NAME only (`[A-Za-z0-9_-]{1,32}`, never a path or URL), no image. The node reads the next frame
(folder: images in name order, cycling; symlinks leaving the folder and files over 5 MiB are skipped), analyses it and drops it. The
response has the analysis (`answer` or `text`+`truncated`, `frame_age_ms`, timings) and never the frame; snapshot answers are not
cached. 404 `unknown_source`, 409 `source_offline` (no readable frame), 429 `queue_full` for a second snapshot of a source inside one
second. The agent MUST check role and room scope before calling. Tests: `tests/test_snapshot.py`.

**Second caller (1.2.0).** `auth.snapshot_verifier_file` (optional) is the SHA-256 verifier of the presence node's own secret. It may
only call `POST /v1/vlm/snapshot` with mode `yesno`; everything else is 401. It must differ from the agent's. Missing file: no such
caller (a warning); malformed file: the node refuses to start. Tests: `tests/test_presence_caller.py`.

**Third caller (2.1.0).** `auth.stt_verifier_file` (optional) is the verifier of the gateway's own secret; it may only call
`POST /v1/stt`. All verifiers must differ. Tests: `tests/test_gateway_caller.py`.
