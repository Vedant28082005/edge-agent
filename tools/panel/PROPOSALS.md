# Proposals (nothing here is implemented)

## 1. `/system/health` extension (declined for now)

Add optional fields to `SystemHealth` (gateway.yaml minor bump, no field removed):

- on a `nodes[]` row: `ready: boolean` (the service says it can do its job). Agent: `llm` is `up` and `hub` is `up`
  (the gateway already holds the credential for `/v1/health`). vision-node: `ok`.
- on the `vision-node` row: `models: [{name, loaded}]`, so speech and vision can be told apart.
- top level: `pending_nodes: integer` (from device-hub `/health`, which already counts it).

Names and a count only: no versions, addresses or error text. Decide whether guests may see `pending_nodes`.

## 2. Panel protocol: "unknown" pending count

`Y llm vlm stt pending` has no way to say "unknown", so the bridge sends 0. Proposed for a later sketch version:
`pending = -` means unknown, shown as `?`. Not made: the v1.3 sketch must keep working.

## 3. Dashboard Scenes page

Recommended, as its own change. The API already has everything (`GET/POST /scenes`, `PUT/DELETE /scenes/{id}`,
`/admin/scenes/{id}/assignments`), so it is dashboard-only with no contract change.

- List scenes with their actions and a "broken" mark; run from the same page.
- Create and edit: name, then actions as device pickers or "all lights in room X"; value input from the capability.
- Delete with a confirmation. Members see edit and delete only on their own scenes and only their rooms; guests see none.
- Show before saving that a scene touching a `risk: confirm` device will ask for approval on every run, and that
  the panel cannot give it.

Until then: `tools\scenes\make-scene.ps1`.
