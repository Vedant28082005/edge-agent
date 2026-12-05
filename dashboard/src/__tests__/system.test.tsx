import { screen, waitFor, within } from "@testing-library/react";
import { server } from "../test/server";
import { route } from "../test/contract";
import { baseRoutes, healthAdmin, systemHealth } from "../test/fixtures";
import type { SystemHealthAdmin } from "../api/types";
import { openApp } from "./helpers";

const withHealth = (over: Partial<SystemHealthAdmin>) =>
  server.use(route("get", "/system/health", () => ({ json: systemHealth({ ...healthAdmin, ...over }) })), ...baseRoutes("admin"));

const card = (name: string) => screen.getByRole("listitem", { name });

describe("system page", () => {
  it.each(["member", "guest"] as const)("is not offered to a %s, who is never asked for it", async (role) => {
    let calls = 0;
    server.use(route("get", "/system/health", () => { calls++; return { json: { nodes: [] } }; }), ...baseRoutes(role));
    await openApp(role);
    expect(screen.queryByRole("button", { name: "System" })).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(calls).toBe(0);
  });

  it("shows plain labels with a word for each colour", async () => {
    withHealth({ nodes: { total: 4, online: 3, stale: ["Bedroom fan"] }, db: { bytes: null, wal_bytes: null } });
    const { user } = await openApp("admin");
    await user.click(screen.getByRole("button", { name: "System" }));
    await screen.findByRole("heading", { name: "Chat assistant" });
    expect(within(card("Chat assistant")).getByText("Good")).toBeInTheDocument();
    expect(within(card("Devices")).getByText("3 of 4 responding")).toBeInTheDocument();
    expect(within(card("Devices")).getByText("Not responding: Bedroom fan")).toBeInTheDocument();
    expect(within(card("Devices")).getByText("Check")).toBeInTheDocument();
    expect(within(card("Assistant's database")).getByText("Not reported")).toBeInTheDocument();
    expect(within(card("Last backup")).getByText("6 hours ago")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument(); // all fine: no banner
  });

  it("warns on every page while automations are off", async () => {
    withHealth({ automations: { enabled: false } });
    await openApp("admin");
    expect(await screen.findByText(/Automations are switched off\./)).toBeInTheDocument();
  });

  it.each([[79, 0, null], [80, 1, "warn"], [93, 1, "risk"]])("disk at %i%% shows %i banner(s)", async (pct, count, tone) => {
    withHealth({ disk: { brain_pct: 20, vlmpi_pct: pct } });
    const { user } = await openApp("admin");
    await user.click(screen.getByRole("button", { name: "System" }));
    await screen.findByRole("heading", { name: "Disk, vision computer" });
    await waitFor(() => expect(screen.queryAllByRole("alert")).toHaveLength(count));
    if (tone) expect(screen.getByRole("alert")).toHaveClass(tone);
  });

  it("shows unknown values as unknown", async () => {
    withHealth({
      llm: { ok: null, latency_ms: null }, disk: { brain_pct: null, vlmpi_pct: null }, backup: { last_ok_ts: null, age_hours: null },
      nodes: { total: null, online: null, stale: [] },
    });
    const { user } = await openApp("admin");
    await user.click(screen.getByRole("button", { name: "System" }));
    await screen.findByRole("heading", { name: "Chat assistant" });
    expect(within(card("Disk, main computer")).getByText("Not measured")).toBeInTheDocument();
    expect(within(card("Last backup")).getByText("None recorded")).toBeInTheDocument();
    expect(within(card("Devices")).getByText("Unknown", { selector: "p" })).toBeInTheDocument();
  });
});
