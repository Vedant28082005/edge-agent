import { fireEvent, screen, within, waitFor } from "@testing-library/react";
import { server } from "../test/server";
import { route } from "../test/contract";
import { baseRoutes, blind, lamp } from "../test/fixtures";
import { openApp, push } from "./helpers";

// jsdom does not step range inputs from the keyboard: change the value, then release (the control commits on release).
function moveSlider(name: string, value: number) {
  const el = screen.getByRole("slider", { name });
  fireEvent.change(el, { target: { value: String(value) } });
  fireEvent.keyUp(el);
}

describe("devices", () => {
  it("groups endpoints by room (room-at-a-time) and renders controls from capability types", async () => {
    server.use(...baseRoutes());
    const { user } = await openApp();
    // bedroom sorts first alphabetically and is shown by default.
    const bedroom = screen.getByRole("heading", { name: "Bedroom" }).parentElement!;
    expect(within(bedroom).getByRole("article", { name: "Ceiling light" })).toBeInTheDocument();
    expect(within(bedroom).getByRole("switch", { name: "Ceiling light" })).not.toBeChecked(); // bool -> switch
    expect(within(bedroom).getByRole("slider", { name: "Brightness" })).toHaveValue("30"); // ranged int -> slider
    expect(screen.queryByRole("heading", { name: "Hall" })).not.toBeInTheDocument(); // only one room shown at a time

    await user.click(screen.getByRole("button", { name: "Hall" }));
    const hall = screen.getByRole("heading", { name: "Hall" }).parentElement!;
    expect(within(hall).getByRole("button", { name: "Unlock…" })).toBeInTheDocument(); // lock -> LockCard, never a switch/select
    expect(within(hall).getByText("Secured device")).toBeInTheDocument();
    expect(within(hall).getAllByText("22°").length).toBeGreaterThan(0); // whole degrees, on the card and in the strip
    expect(document.body.textContent).not.toContain("21.5");
    expect(screen.queryByRole("heading", { name: "Bedroom" })).not.toBeInTheDocument();
  });

  it("applies live state from the WebSocket", async () => {
    server.use(...baseRoutes());
    const { ws } = await openApp();
    push(ws, { type: "state", endpoint_id: "ep_00000001", values: { power: true } });
    await waitFor(() => expect(screen.getByRole("switch", { name: "Ceiling light" })).toBeChecked());
  });

  it("says Moving while a motion capability settles, and nothing once it has", async () => {
    let sent: unknown;
    server.use(
            route("post", "/devices/{endpoint_id}/set", async ({ request }) => {
        sent = await request.json();
        return { json: { ok: true, status: "moving", verified: false } };
      }),
      ...baseRoutes(),
    );
    const { ws } = await openApp();
    moveSlider("Position", 1);
    await waitFor(() => expect(sent).toEqual({ capability: "position", value: 1 }));
    await waitFor(() => expect(screen.getByRole("status", { name: "motion progress" })).toHaveTextContent("Moving…"));
    push(ws, { type: "action_settled", call_id: "c1", endpoint_id: "ep_00000002", capability: "position", value: 1, observed: 1, elapsed_ms: 4200 });
    await waitFor(() => expect(screen.queryByRole("status", { name: "motion progress" })).not.toBeInTheDocument());
    expect(document.body.textContent).not.toMatch(/settled|accepted|done/i);
  });

  it("says when a motion did not get there", async () => {
    server.use(route("post", "/devices/{endpoint_id}/set", () => ({ json: { ok: true, status: "moving" } })), ...baseRoutes());
    const { ws } = await openApp();
    moveSlider("Position", 1);
    await screen.findByText("Moving…");
    push(ws, { type: "action_settle_timeout", call_id: "c1", endpoint_id: "ep_00000002", capability: "position", value: 1, observed: null, settle_s: 30 });
    expect(await screen.findByText("Didn't get there")).toBeInTheDocument();
  });

  it("stops claiming motion once the capability's settle_s has passed without a result", async () => {
    const quick = { ...blind, capabilities: [{ ...blind.capabilities[0], settle_s: 1 }] };
    server.use(route("post", "/devices/{endpoint_id}/set", () => ({ json: { ok: true, status: "moving" } })), ...baseRoutes("admin", [quick]));
    await openApp();
    moveSlider("Position", 1);
    expect(await screen.findByText("Moving…")).toBeInTheDocument();
    expect(await screen.findByText("No result yet", undefined, { timeout: 2500 })).toBeInTheDocument();
  });

  it("a confirmation_required body without the server summary is an error, not a client-written prompt", async () => {
    server.use(route("post", "/devices/{endpoint_id}/set", () => ({ status: 409, json: { error: "confirmation_required" } })), ...baseRoutes());
    const { user } = await openApp();
    await user.click(screen.getByRole("button", { name: "Hall" }));
    await user.click(screen.getByRole("button", { name: "Unlock…" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("needs your confirmation");
    expect(screen.queryByRole("group", { name: "Confirmation required" })).not.toBeInTheDocument();
  });

  it("direct confirm flow: 409 confirmation_required, gateway mints token, the retried set carries it", async () => {
    const action = { type: "set_state", endpoint_id: "ep_00000003", capability: "lock", value: "unlocked" };
    const hash = "a".repeat(64);
    const sets: Array<Record<string, unknown>> = [];
    let minted: unknown;
    server.use(
            route("post", "/devices/{endpoint_id}/set", async ({ request }) => {
        const b = (await request.json()) as Record<string, unknown>;
        sets.push(b);
        return b.confirmation_token ? { json: { ok: true, status: "done" } } : { status: 409, json: { error: "confirmation_required", summary: "Unlock Front door?", action, action_hash: hash, expires_in_s: 60 } };
      }),
      route("post", "/confirmations", async ({ request }) => {
        minted = await request.json();
        return { json: { status: "minted", confirmation_token: "tok-from-gateway", action_hash: "h", expires_at: 1 } };
      }),
      ...baseRoutes(),
    );
    const { user } = await openApp();
    await user.click(screen.getByRole("button", { name: "Hall" }));
    await user.click(screen.getByRole("button", { name: "Unlock…" }));
    const card = await screen.findByRole("group", { name: "Confirmation required" });
    expect(card.querySelector("p")?.textContent).toBe("Unlock Front door?"); // the server summary, no client wording around it
    expect(document.body.textContent).not.toContain(hash);
    await user.click(within(card).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(sets).toHaveLength(2));
    expect(sets[1]).toEqual({ capability: "lock", value: "unlocked", confirmation_token: "tok-from-gateway" });
    expect(minted).toEqual({ action }); // exactly as the server sent it
    expect(document.body.textContent).not.toContain(hash);
    expect(document.body.textContent).not.toContain("tok-from-gateway");
  });

  it("power is a switch; rapid toggles are debounced into one command with the last value", async () => {
    const sent: unknown[] = [];
    server.use(
      route("post", "/devices/{endpoint_id}/set", async ({ request }) => { sent.push(await request.json()); return { json: { ok: true, status: "done" } }; }),
      ...baseRoutes(),
    );
    const { user } = await openApp();
    const sw = screen.getByRole("switch", { name: "Ceiling light" });
    expect(sw).not.toBeChecked();
    await user.click(sw);
    await user.click(sw);
    await user.click(sw); // on, off, on within the debounce window
    expect(sw).toBeChecked(); // pending value shown
    expect(sw).toHaveAttribute("aria-busy", "true");
    expect(screen.getByText("Turning on…")).toBeInTheDocument();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ capability: "power", value: true });
  });

  it("slider sends only on release, shows a live value label and reverts with an inline error on failure", async () => {
    const sent: unknown[] = [];
    server.use(
      route("post", "/devices/{endpoint_id}/set", async ({ request }) => { sent.push(await request.json()); return { json: { ok: false, error: "device_offline" } }; }),
      ...baseRoutes(),
    );
    await openApp();
    const el = screen.getByRole("slider", { name: "Brightness" });
    fireEvent.change(el, { target: { value: "55" } });
    fireEvent.change(el, { target: { value: "60" } }); // drag ticks
    expect(screen.getByText("60%")).toBeInTheDocument(); // live label with unit
    expect(sent).toHaveLength(0); // nothing sent while dragging
    fireEvent.keyUp(el); // release
    await waitFor(() => expect(sent).toEqual([{ capability: "brightness", value: 60 }]));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("slider", { name: "Brightness" })).toHaveValue("30"); // reverted to the last known value
    expect(screen.getByRole("alert")).toHaveTextContent("Didn't respond.");
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("a device that is not responding says so and is non-interactive", async () => {
    server.use(...baseRoutes("admin", [{ ...lamp, online: false }]));
    await openApp();
    const card = screen.getByRole("article", { name: "Ceiling light" });
    expect(card).toHaveClass("offline");
    expect(within(card).getByText("Not responding")).toBeInTheDocument();
    const sw = within(card).getByRole("switch", { name: "Ceiling light" });
    expect(sw).toBeDisabled();
    expect(sw).toHaveAttribute("tabindex", "-1");
    expect(within(card).getByRole("slider", { name: "Brightness" })).toBeDisabled();
  });

  const presence = (online: boolean) => ({
    endpoint_id: "ep_00000009", name: "Living room presence", room: "bedroom", type: "sensor" as const, online, enabled: true,
    risk: "normal" as const, capabilities: [{ id: "motion", kind: "sensor" as const, type: "bool" as const }], state: { motion: true },
  });

  it.each(["admin", "member", "guest"] as const)("a motion sensor that is not responding reads Unknown, never its last value (%s)", async (role) => {
    server.use(...baseRoutes(role, [presence(false)]));
    await openApp(role);
    const card = screen.getByRole("article", { name: "Living room presence" });
    expect(within(card).getByText("Unknown")).toBeInTheDocument();
    expect(screen.queryByText("Detected")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Room readings")).not.toBeInTheDocument(); // nothing stale in the strip either
  });

  it("goes from the live value to unknown when the node drops, as soon as the gateway says the registry changed", async () => {
    let online = true;
    server.use(route("get", "/devices", () => ({ json: [presence(online)] })), ...baseRoutes("member", [presence(true)]));
    const { ws } = await openApp("member");
    const card = () => screen.getByRole("article", { name: "Living room presence" });
    expect(within(card()).getByText("Detected")).toBeInTheDocument();
    online = false;
    push(ws, { type: "registry_changed", version: 3, endpoint_ids: ["ep_00000009"] });
    await waitFor(() => expect(within(card()).getByText("Unknown")).toBeInTheDocument());
    expect(screen.queryByText("Detected")).not.toBeInTheDocument();
  });

  it("shows an empty state when there are no devices", async () => {
    server.use(...baseRoutes("admin", []));
    await openApp();
    expect(screen.getByText("No devices yet. Add one in Admin.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Loading devices")).not.toBeInTheDocument();
  });

  it("summarises the other rooms", async () => {
    server.use(...baseRoutes());
    await openApp();
    const rail = screen.getByRole("complementary", { name: "Other rooms" });
    expect(within(rail).getByText("Hall")).toBeInTheDocument();
    expect(within(rail).getByText("2 devices")).toBeInTheDocument();
  });
});
