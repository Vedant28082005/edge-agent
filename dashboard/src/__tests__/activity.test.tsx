import { screen } from "@testing-library/react";
import { server } from "../test/server";
import { baseRoutes } from "../test/fixtures";
import { openApp, push } from "./helpers";

describe("activity feed", () => {
  it("lists live WebSocket events", async () => {
    server.use(...baseRoutes());
    const { user, ws } = await openApp();
    push(ws, { type: "notification", level: "action_blocked", text: "Rule wanted to unlock the front door" });
    await user.click(screen.getByRole("button", { name: "Activity" }));
    expect(await screen.findByText(/action_blocked: Rule wanted to unlock the front door/)).toBeInTheDocument();
  });

  it("does not list registry_changed, which only refreshes the device list", async () => {
    server.use(...baseRoutes());
    const { user, ws } = await openApp();
    push(ws, { type: "registry_changed", version: 3, endpoint_ids: ["ep_00000009"] });
    await user.click(screen.getByRole("button", { name: "Activity" }));
    expect(screen.getByText("Nothing yet")).toBeInTheDocument();              // alone, it leaves the feed empty
    push(ws, { type: "notification", level: "info", text: "a later event" });
    expect(await screen.findByText(/info: a later event/)).toBeInTheDocument();
    expect(screen.getAllByRole("listitem").filter((li) => /registry/i.test(li.textContent ?? ""))).toHaveLength(0);
  });
});
