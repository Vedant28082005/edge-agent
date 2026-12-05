// The switch, the pending and failed states, the humidity label bug, scenes, and the quiet status language.
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { Endpoint, Scene } from "../api/types";
import { route } from "../test/contract";
import { baseRoutes, door, lamp } from "../test/fixtures";
import { server } from "../test/server";
import { Switch } from "../ui";
import { openApp } from "./helpers";

const plug: Endpoint = {
  endpoint_id: "ep_00000011", name: "Test light", room: "Living Room", type: "light", online: true, enabled: true, risk: "normal",
  capabilities: [{ id: "power", kind: "actuator", type: "bool" }], state: { power: false },
};
// The name says temperature, the endpoint reports both: the tiles must follow the capability.
const climate: Endpoint = {
  endpoint_id: "ep_00000012", name: "Temperature", room: "Living Room", type: "sensor", online: true, enabled: true,
  capabilities: [{ id: "temperature", kind: "sensor", type: "float", unit: "C" }, { id: "humidity", kind: "sensor", type: "float", unit: "%" }],
  state: { temperature: 26.74, humidity: 58.25 },
};

describe("switch", () => {
  it("is a switch that Space and Enter work, with aria-checked", async () => {
    const seen: boolean[] = [];
    const user = userEvent.setup();
    const { rerender } = render(<Switch label="Lamp" checked={false} onChange={(v) => seen.push(v)} />);
    const sw = screen.getByRole("switch", { name: "Lamp" });
    expect(sw).toHaveAttribute("aria-checked", "false");
    await user.tab();
    expect(sw).toHaveFocus();
    await user.keyboard(" ");
    await user.keyboard("{Enter}");
    expect(seen).toEqual([true, true]);
    rerender(<Switch label="Lamp" checked disabled onChange={(v) => seen.push(v)} />);
    expect(sw).toHaveAttribute("aria-checked", "true");
    await user.click(sw);
    expect(seen).toHaveLength(2);
  });
});

describe("command states", () => {
  it("shows Turning on while waiting and settles silently on the ack", async () => {
    let release!: () => void;
    const held = new Promise<void>((r) => { release = r; });
    server.use(route("post", "/devices/{endpoint_id}/set", async () => { await held; return { json: { ok: true, status: "done" } }; }), ...baseRoutes("member", [plug]));
    const { user } = await openApp("member");
    const sw = screen.getByRole("switch", { name: "Test light" });
    await user.click(sw);
    expect(sw).toHaveAttribute("aria-checked", "true"); // optimistic
    expect(screen.getByText("Turning on…")).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 400));
    expect(screen.getByText("Turning on…")).toBeInTheDocument(); // still no ack
    release();
    await waitFor(() => expect(screen.queryByText("Turning on…")).not.toBeInTheDocument());
    expect(sw).toHaveAttribute("aria-checked", "true");
    expect(sw).not.toHaveAttribute("aria-busy");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/\bdone\b/i);
  });

  it("rolls back on failure and offers Retry, which sends the same value again", async () => {
    const sent: unknown[] = [];
    let ok = false;
    server.use(route("post", "/devices/{endpoint_id}/set", async ({ request }) => { sent.push(await request.json()); return { json: { ok } }; }), ...baseRoutes("member", [plug]));
    const { user } = await openApp("member");
    const sw = screen.getByRole("switch", { name: "Test light" });
    await user.click(sw);
    expect(await screen.findByRole("alert")).toHaveTextContent("Didn't respond.");
    expect(sw).toHaveAttribute("aria-checked", "false"); // rolled back
    ok = true;
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    expect(sent).toEqual([{ capability: "power", value: true }, { capability: "power", value: true }]);
  });

  it("tapping a plain on/off card toggles it; a card that needs confirmation does not", async () => {
    const sent: unknown[] = [];
    server.use(
      route("post", "/devices/{endpoint_id}/set", async ({ request }) => { sent.push(await request.json()); return { json: { ok: true, status: "done" } }; }),
      ...baseRoutes("member", [plug, { ...plug, endpoint_id: "ep_00000013", name: "Heater", risk: "confirm" }]),
    );
    const { user } = await openApp("member");
    await user.click(within(screen.getByRole("article", { name: "Heater" })).getByRole("heading"));
    await user.click(within(screen.getByRole("article", { name: "Test light" })).getByRole("heading"));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(screen.getByRole("switch", { name: "Test light" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("switch", { name: "Heater" })).toHaveAttribute("aria-checked", "false");
  });
});

describe("wording", () => {
  it("labels the humidity tile from the capability, not from the endpoint (it used to read Temperature 58%)", async () => {
    server.use(...baseRoutes("member", [climate, plug]));
    await openApp("member");
    const strip = screen.getByRole("group", { name: "Room readings" });
    const tiles = [...strip.querySelectorAll(".reading")].map((t) => [t.querySelector(".reading-label")!.textContent, t.querySelector(".reading-value")!.textContent]);
    expect(tiles).toEqual([["Temperature", "27°"], ["Humidity", "58%"]]);
    expect(screen.getByText("58% humidity")).toBeInTheDocument();
  });

  it("a member sees sentence case, no online wording and no raw values", async () => {
    server.use(...baseRoutes("member", [climate, plug, { ...lamp, online: true }]));
    await openApp("member");
    const text = document.body.textContent ?? "";
    expect(text).toContain("Living room");
    expect(text).not.toContain("Living Room");
    expect(text).not.toMatch(/online|offline|\blive\b/i);
    expect(text).not.toMatch(/\d\.\d\d/);
    expect(text).not.toMatch(/\d C\b|\d %/);
  });

  it("only speaks about the connection when it is lost", async () => {
    server.use(...baseRoutes("member", [plug]));
    const { ws } = await openApp("member");
    expect(screen.queryByText(/Reconnecting/)).not.toBeInTheDocument();
    act(() => ws.serverClose(1006));
    expect(await screen.findByText(/Reconnecting\.\.\./)).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Test light" })).toBeDisabled();
  });

  it("the theme button cycles system, dark, light and survives without storage", async () => {
    server.use(...baseRoutes("member", [plug]));
    const spy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("blocked"); });
    const { user } = await openApp("member");
    await user.click(screen.getByRole("button", { name: "Theme: system" }));
    expect(document.documentElement).toHaveAttribute("data-theme", "dark");
    await user.click(screen.getByRole("button", { name: "Theme: dark" }));
    expect(document.documentElement).toHaveAttribute("data-theme", "light");
    await user.click(screen.getByRole("button", { name: "Theme: light" }));
    expect(document.documentElement).not.toHaveAttribute("data-theme");
    spy.mockRestore();
  });
});

describe("scenes strip", () => {
  const scene: Scene = { scene_id: "sc_movie", name: "Movie night", actions: [{ target: { endpoint_id: lamp.endpoint_id }, capability: "power", value: false }] };

  it("lists the scenes and runs one", async () => {
    const ran: string[] = [];
    server.use(
      route("get", "/scenes", () => ({ json: [scene] })),
      route("post", "/scenes/{scene_id}/run", ({ params }) => { ran.push(String(params.scene_id)); return { json: { ok: true, executed: true, results: [] } }; }),
      ...baseRoutes("member"),
    );
    const { user } = await openApp("member");
    await user.click(await screen.findByRole("button", { name: "Run Movie night" }));
    await waitFor(() => expect(ran).toEqual(["sc_movie"]));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("asks with the server's own words before a scene that needs confirmation", async () => {
    const bodies: unknown[] = [];
    let minted: unknown;
    server.use(
      route("get", "/scenes", () => ({ json: [scene] })),
      route("post", "/scenes/{scene_id}/run", async ({ request }) => {
        const b = (await request.json()) as { confirmation_token?: string };
        bodies.push(b);
        return b.confirmation_token ? { json: { ok: true, executed: true } } : { status: 409, json: { ok: false, executed: false, status: "needs_confirmation", summary: "Unlock Front door?", needs_confirmation: [{ endpoint_id: door.endpoint_id, capability: "lock", value: "unlocked" }] } };
      }),
      route("post", "/confirmations", async ({ request }) => { minted = await request.json(); return { json: { status: "minted", confirmation_token: "tok", action_hash: "h", expires_at: 1 } }; }),
      ...baseRoutes("member"),
    );
    const { user } = await openApp("member");
    await user.click(await screen.findByRole("button", { name: "Run Movie night" }));
    const card = await screen.findByRole("group", { name: "Confirmation required" });
    expect(card.querySelector("p")?.textContent).toBe("Unlock Front door?");
    await user.click(within(card).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(bodies).toEqual([{}, { confirmation_token: "tok" }]));
    expect(minted).toEqual({ action: { type: "run_scene", scene: "sc_movie" } });
    expect(document.body.textContent).not.toContain("tok");
  });

  it("says when a scene did not fully run", async () => {
    server.use(
      route("get", "/scenes", () => ({ json: [scene] })),
      route("post", "/scenes/{scene_id}/run", () => ({ json: { ok: false, executed: true } })),
      ...baseRoutes("guest"),
    );
    const { user } = await openApp("guest");
    await user.click(await screen.findByRole("button", { name: "Run Movie night" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Some devices didn't respond.");
  });
});
