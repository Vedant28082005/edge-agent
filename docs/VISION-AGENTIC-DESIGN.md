# Design: agentic use of the vlmpi vision node (proposal, no agent code yet)

Status: items 2 and 3 of section 3 (snapshot operation, agent routing) are **implemented on branch s16-vision-node, not deployed**;
item 4 (presence node, `services/presence-node`) is implemented too, not deployed;
the rest is still a proposal. Nothing else is implemented except what is marked "exists today". Latencies are labelled
`[measured]` (observed on the real vlmpi) or `[est]`.

## 0. What exists today (read from the code)

* The agent already has the vision client: `agent/sched/nodes.py` `VisionNodeClient` implements `PerceptionBackend` for the
  node's `vlm_yesno`, `vlm_short`, `vlm_json` (and `yolo_pi`). It is **not an LLM tool**: the five runtime tools stay the only
  thing the model can call (CLAUDE.md rule 11). It is a routing rung in the scheduler (`sched/scheduler.py` `_perception`).
* It runs **only when the chat turn carries an image** (inline `images`, from the gateway's `POST /images`) or, for `yolo_jetson`
  only, when a configured camera `snapshot_sources` entry matches the caller's role and room. A guest never gets a snapshot.
* Failure handling exists and is tested: node off -> `unreachable`, slow -> `timeout`, queue full (429) -> busy (next rung, no
  breaker), bad auth / invalid response -> failure and a 30 s circuit breaker; `/health` polling every 30 s lets the router skip a
  down node. When every rung fails the turn falls through to the LLM and the answer gets the suffix "(I can't analyse images yet.)".
* Automations (`contracts/automations.md`) trigger on `device_state_change`, `device_offline`, `duration_in_state` of **hub
  endpoints** only. `perception/{node}/events` is specified in `mqtt.md` but nothing publishes it and nothing consumes it.
* The dashboard has no image upload control; the gateway API (`POST /images`, `image_refs` in chat) does.

## 1. The smallest integration

Three small pieces, each independent. None adds an LLM tool, a device, or a way to change a risk level.

### A. "What do you see?" and "is the X on?" (read-only vision turns)

1. **Frames without an upload (snapshot).** Mirror what `yolo-node` already has (`/v1/detect/snapshot`, `snapshot_sources`
   room -> camera, role and scope checks in `YoloNodeClient.snapshot_source`):
   * node: one additive operation `POST /v1/vlm/snapshot` (JSON `{source_id, mode: yesno|short, question, ...}`) -> contract
     `vision-node-internal.yaml` 1.0.0 -> **1.1.0** (bump version, samples, `contract-test.ps1`); the node owns the frame sources
     (section 3) and never persists a frame. **Needs your approval: it is a contract change.**
   * agent: `sched.nodes.vision.snapshot_sources: [{"source_id": "livingroom", "room": "Living room"}]`, same fail-closed rule as yolo:
     admin/member only, the camera's room inside the caller's scope, a named room selects the camera, ambiguity means no snapshot.
2. **Routing.** Questions classified as perception ("what do you see in the living room", "is anyone in the kitchen") pick a source from
   the existing cost ladder: person/object-count questions prefer `yolo_jetson` (when it exists), then `vlm_yesno`; "what do you
   see / describe" uses `vlm_short`. No new router logic beyond giving the VLM rungs a snapshot input.
3. **"Is the <device> on?" verified by looking.** The hub state stays the source of truth (a sensor/state read, milliseconds). The
   visual check is *additional*: after the state read the agent asks `vlm_yesno` about the registry's **admin-set** device name
   and room (never device-supplied text), and the reply states both ("The hub says the lamp is on; the camera agrees.") or flags a
   mismatch. It is read-only: no `set_state`, so no confirmation or risk path is involved. A mismatch is only reported.
4. **Roles.** Same as yolo snapshots: guests get no snapshot; members only in their rooms; uploads work for everyone who can chat.

### B. Presence as a hub sensor (the automation trigger, no automation-contract change)

A tiny daemon (`vision_node`, the Phase 2 idea reduced to what the contract can carry) joins the hub through the same MQTT/TLS
protocol as `sim-node` as node `esp32-<12 hex>` with `hw=vision-node`, one endpoint `presence` (type `sensor`, capability
`motion` bool, `interval_s` 60). An admin approves and names it ("Hall presence"); from then on **existing** rules work:
`device_state_change motion -> true` -> `set_state` a light / `notify`, with cooldown, daily cap, room scope and the rule that
automations never touch `risk: confirm` endpoints. The hub already marks a sensor stale after 3 x `interval_s`.
* The daemon polls on a timer (default every 60 s) and only when the node reports `busy:false`, so chat requests are never queued
  behind it for long; it stops when `/health` is not ok. Scene text and "last event" have no capability in the fixed vocabulary
  (see the earlier gap report); they are intentionally **not** exposed through the hub.
* No actuator is exposed (no "analyze now" endpoint), so the LLM cannot trigger analyses by `set_state`.
* A later, richer trigger ("perception event of kind X") would be an automations contract change; recommended only after B proves useful.

### C. Demo without a camera

1. **Upload demo (works the moment the dashboard has a file button):** add an "Analyze image" control to the dashboard chat that
   calls the existing `POST /images` and then `POST /chat` with `image_refs`. Until then the same flow works from PowerShell with
   `Invoke-RestMethod` against the gateway. Pure UI work; no contract or agent change.
2. **Folder frame source on the vlmpi:** `~/edge-vision/frames/<source_id>/*.jpg` (the demo uses `livingroom`), one directory per "room"; the node returns the
   next frame on each snapshot (alternating empty-room / person photos makes both A and B demonstrable). `vision-hub-node`'s
   `FolderSource`/`resolve_allowed` already implement and test exactly this (path containment, symlink rejection, RAM only).
3. **Presence demo:** run B against the folder source; change the folder content and watch the rule fire.

### D. Adding a camera later (one class, nothing else changes)

The node's `FrameSource` interface (`async grab() -> bytes`) gets a second implementation: Pi camera via `rpicam-still -o -`
(apt package, no pip wheel, nothing stored) or USB via OpenCV (`opencv-python-headless`, large: check the 1.7 GB free on the SD
card first). Config maps `source_id -> kind`. Agent config and contract are untouched. The Jetson plugs in through the existing
`yolo` node config (`snapshot_sources`, `/v1/detect/snapshot`); the router already prefers `yolo_jetson` for counts.

## 2. Latency on this hardware

| Step | Time | Label |
|---|---|---|
| hub state / sensor read (fast path, no model) | tens of ms | `[est]` |
| frame grab: folder | ~10 ms; Pi camera still `[est]` 0.3-1 s | `[est]` |
| `vlm_yesno` | 3.9 s (benchmark 2.3 s) | `[measured]` |
| `vlm_short` | 5.5 s | `[measured]` |
| `vlm_json` | 5.9 s (benchmark ~7 s) | `[measured]` |
| `yolo_jetson` / `yolo_pi` detect | ~94 ms | owner brief, `[measured]` |
| full LLM turn on the brain | 15-30 s | `[est]` |
| network brain <-> vlmpi (Tailscale) | milliseconds | `[est]` |

Chat answers: "what do you see" about 6 s; "is anyone in the kitchen" about 4 s (VLM) or ~0.2 s (Jetson YOLO); "is the lamp on"
adds one yes/no (~4 s) to the instant state read. The presence sensor costs one yes/no every 60 s (~7% duty on the vlmpi CPU,
`[est]`) and shares the single inference slot, so a chat question that arrives mid-analysis waits up to ~4 s.

## 3. What is needed, in order, and what needs your approval

| # | Work | Contract change? | Agent code? |
|---|---|---|---|
| 1 | Dashboard "Analyze image" button (uses existing endpoints) | no | no |
| 2 | Node frame sources + `POST /v1/vlm/snapshot` (vision-node 1.1.0) | **yes, additive** | no |
| 3 | Agent: `snapshot_sources` for vision + route use + "verify by looking" reply | no | **yes** |
| 4 | Presence daemon (hub node, `motion` sensor) | no | no |
| 5 | Camera `FrameSource` (Pi camera or USB) | no | no |

Stop here for approval before any agent or contract change (items 2 and 3).
