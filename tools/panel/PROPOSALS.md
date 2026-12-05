# Proposals (not implemented unless marked)

## 1. `/system/health` extension (declined for now)

Add optional fields to `SystemHealth` (gateway.yaml minor bump, no field removed):

- on a `nodes[]` row: `ready: boolean` (the service says it can do its job). Agent: `llm` is `up` and `hub` is `up`
  (the gateway already holds the credential for `/v1/health`). vision-node: `ok`.
- on the `vision-node` row: `models: [{name, loaded}]`, so speech and vision can be told apart.
- top level: `pending_nodes: integer` (from device-hub `/health`, which already counts it).

Names and a count only: no versions, addresses or error text. Decide whether guests may see `pending_nodes`.

## 2. Panel protocol: "unknown" pending count

`Y llm vlm stt pending` has no way to say "unknown", so the bridge sends 0. Proposed for a later sketch version:
`pending = -` means unknown, shown as `?`. Not made: the v1 sketch must keep working.

## 3. System screen labels (sketch change, not made)

In `tft_panel.ino`:

- `V_OK` "OK" -> "UP" on the three service rows (keep "OK" for the Pi link).
- `L_LLM` "Brain (LLM)" -> "Agent service"; `L_VLM` and `L_STT` -> one row "Vision node".
- `Pending nodes`: drop the row and the badge until the Pi can know the count, or accept `-` as in proposal 2.
  Today `sysRow(118, L_PEND, sPend ? 3 : 1, ...)` paints a green `0`.
- A `risk: confirm` tile: label `APP` instead of `HOLD` and send nothing, since the panel can never confirm.

## 4. Dashboard Scenes page

Recommended, as its own change. The API already has everything (`GET/POST /scenes`, `PUT/DELETE /scenes/{id}`,
`/admin/scenes/{id}/assignments`), so it is dashboard-only with no contract change.

- List scenes with their actions and a "broken" mark; run from the same page.
- Create and edit: name, then actions as device pickers or "all lights in room X"; value input from the capability.
- Delete with a confirmation. Members see edit and delete only on their own scenes and only their rooms; guests see none.
- Show before saving that a scene touching a `risk: confirm` device will ask for approval on every run, and that
  the panel cannot give it.

Until then: `tools\scenes\make-scene.ps1`.

## 5. Read serial between tile redraws (in sketch v2.0; not yet tried on hardware)

`loop()` does not read the 64-byte receive buffer while `redraw()` draws. The bridge works around it by pacing; this
would remove the dependence on guessed redraw times. In `tft_panel.ino`, in `redraw()`, replace

```cpp
  if (dBody) { drawBody(); dBody = false; dTiles = 0; }
  else if (dTiles) {
    for (uint8_t s = 0; s < 6; s++) if (dTiles & (1 << s)) drawTile(s, false);
    dTiles = 0;
  }
```

with (each flag is cleared before drawing, so a line read meanwhile can set it again)

```cpp
  if (dBody) { dBody = false; dTiles = 0; drawBody(); }
  else if (dTiles) {
    for (uint8_t s = 0; s < 6; s++)
      if (dTiles & (1 << s)) { dTiles &= ~(1 << s); drawTile(s, false); drain(); }
  }
```

in `drawBody()`, replace

```cpp
      for (uint8_t s = 0; s < 6; s++) drawTile(s, false);
```

with

```cpp
      for (uint8_t s = 0; s < 6; s++) { drawTile(s, false); drain(); }
```

and add above `redraw()` (with `void feed(uint8_t c);` declared before it):

```cpp
void drain() { while (Serial.available()) feed(Serial.read()); }
```

`drain()` must also be declared before `drawBody()`. A single `fillScreen` or `fillRect` of the body can still take
longer than 64 bytes last, so the bridge should keep its pacing.
