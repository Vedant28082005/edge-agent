// Screenshots of the built dashboard against a made-up home: `npm run build` first, then `node scripts/screenshots.mjs`.
// No dependencies: a local server stands in for the gateway, a fake WebSocket is injected, and an installed Edge or
// Chrome is driven headless over the DevTools protocol. Output: dashboard/screenshots/ (git-ignored). Set BROWSER to
// use another Chromium. It starts and stops only its own browser and server.
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { extname, join, normalize } from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("..", import.meta.url));
const dist = join(root, "dist"), out = join(root, "screenshots");
if (!existsSync(join(dist, "index.html"))) throw new Error("run npm run build first");
const BROWSER = process.env.BROWSER ?? [
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe", "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "/usr/bin/chromium",
].find(existsSync);

// ---------------------------------------------------------------- the made-up home
const act = (id, type, extra = {}) => ({ id, kind: "actuator", type, ...extra });
const sense = (id, type, extra = {}) => ({ id, kind: "sensor", type, ...extra });
const power = act("power", "bool");
const ep = (n, name, room, type, capabilities, state, extra = {}) =>
  ({ endpoint_id: `ep_${String(n).padStart(8, "0")}`, name, room, type, online: true, enabled: true, risk: "normal", capabilities, state, ...extra });
const level = act("brightness", "int", { min: 0, max: 100, unit: "%" });
const endpoints = [
  // Bedroom holds one card in every state: normal, on, pending, failed, not responding, paused.
  ep(1, "Bedside lamp", "Bedroom", "light", [power], { power: false }),
  ep(2, "Ceiling light", "Bedroom", "light", [power, level], { power: true, brightness: 50 }),
  ep(3, "Bedroom fan", "Bedroom", "fan", [power, act("speed", "int", { min: 1, max: 5 })], { power: false, speed: 2 }),
  ep(4, "Reading lamp", "Bedroom", "light", [power], { power: false }),
  ep(5, "Window blind", "Bedroom", "cover", [act("position", "int", { min: 0, max: 100, unit: "%", settle_s: 30 })], { position: 40 }, { online: false }),
  ep(6, "Heater plug", "Bedroom", "outlet", [power], { power: false }, { enabled: false }),
  ep(7, "Climate sensor", "Living Room", "sensor", [sense("temperature", "float", { unit: "C" }), sense("humidity", "float", { unit: "%" })], { temperature: 26.74, humidity: 58.25 }),
  ep(8, "Test light", "Living Room", "light", [power, level], { power: true, brightness: 80 }),
  ep(9, "TV outlet", "Living Room", "outlet", [power], { power: false }),
  ep(10, "Presence", "Living Room", "sensor", [sense("motion", "bool")], { motion: false }),
  ep(11, "Front door", "Living Room", "lock", [act("lock", "enum", { values: ["locked", "unlocked"] })], { lock: "locked" }, { risk: "confirm" }),
];
const now = Math.floor(Date.now() / 1000);
const log = (id, over) => ({ id, ts: now - id * 900, user_id: "u1", source: "direct", kind: "set_state", node_id: null, endpoint_id: "ep_00000008", scene_id: null, capability: "power", value: false, status: "done", error: null, call_id: null, elapsed_ms: 120, ...over });
const api = {
  "GET /devices": endpoints,
  "GET /scenes": [
    { scene_id: "sc_1", name: "Movie night", actions: [] }, { scene_id: "sc_2", name: "Good night", actions: [] },
  ],
  "GET /notifications": { items: [], next_cursor: null },
  "POST /ws/ticket": { ticket: "A".repeat(43), expires_in_s: 30 },
  "GET /system/health": {
    nodes: ["gateway", "device-hub", "agent", "vision-node"].map((name) => ({ name, up: true })),
    admin: {
      llm: { ok: true, latency_ms: 840 }, db: { bytes: 5_242_880, wal_bytes: 32_768 }, vision: { ok: true }, speech: { ok: true },
      nodes: { total: 4, online: 3, stale: ["Window blind"] }, disk: { brain_pct: 41, vlmpi_pct: 84 }, backup: { last_ok_ts: now - 6 * 3600, age_hours: 6 },
      automations: { enabled: true },
    },
  },
  "GET /admin/nodes": [
    { node_id: "esp32-000000000001", hw: "esp32", fw: "esp32-light 0.1.0", status: "online", endpoints: [endpoints[7]] },
    { node_id: "esp32-000000000002", hw: "sim", fw: "sim-0.1.0", status: "offline", endpoints: [endpoints[4]] },
    { node_id: "esp32-000000000003", hw: "sim", fw: "sim-0.1.0", status: "online", endpoints: [endpoints[1], endpoints[2]] },
    { node_id: "esp32-000000000004", hw: "esp32", fw: "esp32-light 0.1.0", status: "pending", endpoints: [], pending_endpoints: [{ local_id: "l1", type: "light", capabilities: [power] }] },
  ],
  "GET /admin/users": [
    { user_id: "u1", username: "asha", role: "admin", rooms: [], disabled: false },
    { user_id: "u2", username: "ravi", role: "member", rooms: ["Bedroom", "Living Room"], disabled: false },
    { user_id: "u3", username: "visitor", role: "guest", rooms: ["Living Room"], disabled: true },
  ],
  "GET /admin/action-log": {
    items: [
      log(1, {}), log(2, { endpoint_id: "ep_00000003", capability: "speed", value: 3, source: "agent", user_id: "u2" }),
      log(3, { kind: "run_scene", scene_id: "sc_1", endpoint_id: null, capability: null, value: null, source: "scene" }),
      log(4, { endpoint_id: "ep_00000005", capability: "position", value: 0, status: "failed", error: "endpoint_offline", elapsed_ms: 3100 }),
    ],
    next_cursor: null,
  },
};

const TYPES = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2", ".woff": "font/woff", ".svg": "image/svg+xml" };
const server = createServer(async (req, res) => {
  const path = new URL(req.url, "http://x").pathname;
  let body = ""; for await (const c of req) body += c;
  const json = (v, status = 200) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(v)); };
  if (path === "/blank") { res.writeHead(200, { "Content-Type": "text/html" }); return res.end("<!doctype html>"); }
  if (path === "/auth/refresh") {
    const role = JSON.parse(body).refresh_token;
    return json({ access_token: "demo", refresh_token: role, role });
  }
  const set = path.match(/^\/devices\/ep_(\d+)\/set$/);
  if (set) {
    if (Number(set[1]) === 3) return; // the fan never answers: it stays pending
    return json(Number(set[1]) === 4 ? { ok: false, error: "device_timeout" } : { ok: true, status: "done" });
  }
  const hit = api[`${req.method} ${path}`];
  if (hit) return json(hit);
  const file = normalize(join(dist, path === "/" ? "index.html" : path));
  if (file.startsWith(dist) && existsSync(file)) { res.writeHead(200, { "Content-Type": TYPES[extname(file)] ?? "application/octet-stream" }); return res.end(readFileSync(file)); }
  json({ error: "not_found" }, 404);
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const base = `http://127.0.0.1:${server.address().port}/`;

// ---------------------------------------------------------------- the browser
const profile = mkdtempSync(join(tmpdir(), "edge-shots-"));
const browser = spawn(BROWSER, ["--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "--no-first-run", "--hide-scrollbars", "--force-device-scale-factor=1", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let port;
for (let i = 0; i < 100 && !port; i++) {
  await sleep(100);
  try { port = readFileSync(join(profile, "DevToolsActivePort"), "utf8").split("\n")[0].trim(); } catch { /* not yet */ }
}
if (!port) { browser.kill(); throw new Error("the browser did not start"); }
const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
const ws = new WebSocket(targets.find((t) => t.type === "page").webSocketDebuggerUrl);
await new Promise((r, j) => { ws.onopen = r; ws.onerror = j; });
let seq = 0; const waiting = new Map(); const errors = [];
ws.onmessage = (e) => {
  const m = JSON.parse(e.data);
  if (m.id) { waiting.get(m.id)?.(m); waiting.delete(m.id); }
  else if (m.method === "Runtime.exceptionThrown") errors.push(m.params.exceptionDetails.exception?.description ?? m.params.exceptionDetails.text);
};
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++seq;
  waiting.set(id, (m) => (m.error ? reject(new Error(`${method}: ${m.error.message}`)) : resolve(m.result)));
  ws.send(JSON.stringify({ id, method, params }));
});
const run = async (expression) => (await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true })).result.value;

await send("Page.enable");
await send("Runtime.enable");
await send("Page.addScriptToEvaluateOnNewDocument", {
  source: `window.WebSocket = class { constructor() { setTimeout(() => this.onopen && this.onopen(), 20); } close() {} send() {} };`,
});

const click = (selector, text) => run(`(() => {
  const el = [...document.querySelectorAll(${JSON.stringify(selector)})].find((e) => ${text ? `(e.getAttribute("aria-label") || e.textContent).trim() === ${JSON.stringify(text)}` : "true"});
  if (!el) return false; el.click(); return true; })()`);
const must = async (selector, text) => { if (!(await click(selector, text))) throw new Error(`nothing to click: ${selector} ${text ?? ""}`); await sleep(250); };

const shots = [], overflow = [];
async function shoot(name, width) {
  // The page scrolls inside .content, so the viewport is made as tall as what is in it.
  await send("Emulation.setDeviceMetricsOverride", { width, height: 700, deviceScaleFactor: 1, mobile: width < 600 });
  await sleep(150);
  const need = await run(`(() => { const c = document.querySelector(".content"); return c ? c.scrollHeight - c.clientHeight : 0; })()`);
  await send("Emulation.setDeviceMetricsOverride", { width, height: 700 + Math.max(0, need), deviceScaleFactor: 1, mobile: width < 600 });
  await sleep(250);
  const wide = await run(`(() => { const c = document.querySelector(".content"); return Math.max(document.documentElement.scrollWidth - innerWidth, c ? c.scrollWidth - c.clientWidth : 0); })()`);
  if (wide > 0) overflow.push(`${name}: ${wide}px wider than the screen`);
  const { data } = await send("Page.captureScreenshot", { format: "png" });
  writeFileSync(join(out, `${name}.png`), Buffer.from(data, "base64"));
  shots.push(`dashboard/screenshots/${name}.png`);
}

async function open(role, theme, width) {
  await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: theme }, { name: "prefers-reduced-motion", value: "reduce" }] });
  await send("Emulation.setDeviceMetricsOverride", { width, height: 900, deviceScaleFactor: 1, mobile: width < 600 });
  // an empty page of the same origin first: the app must not be running while the role is changed
  await send("Page.navigate", { url: base + "blank" });
  await sleep(300);
  await run(`sessionStorage.setItem("edge.refresh", ${JSON.stringify(role)})`);
  await send("Page.navigate", { url: base });
  for (let i = 0; i < 50; i++) { await sleep(100); if (await run(`!!document.querySelector(".card:not(.skeleton)")`)) break; }
  await sleep(300);
}

mkdirSync(out, { recursive: true });
try {
  for (const theme of ["dark", "light"]) {
    for (const width of [390, 768, 1280]) {
      const tag = `${theme}-${width}`;
      await open("member", theme, width);
      // rooms sort alphabetically: Bedroom first
      await shoot(`devices-bedroom-${tag}`, width);
      await must("button[role=switch]", "Reading lamp"); // answers ok:false
      await must("button[role=switch]", "Bedroom fan"); // never answers
      await sleep(600);
      await shoot(`card-states-${tag}`, width);
      await open("member", theme, width);
      await must(".room-tabs button", "Living room");
      await shoot(`devices-living-room-${tag}`, width);
      await open("admin", theme, width);
      await must("nav[aria-label=Main] button", "Admin");
      await sleep(500);
      await shoot(`admin-${tag}`, width);
      await must("nav[aria-label=Main] button", "System");
      await sleep(400);
      await shoot(`system-${tag}`, width);
    }
  }
} finally {
  await send("Browser.close").catch(() => {});
  ws.close();
  server.closeAllConnections();
  server.close();
  await sleep(500);
  if (browser.exitCode === null) browser.kill();
  try { rmSync(profile, { recursive: true, force: true }); } catch { /* the browser may still hold a file */ }
}
console.log(shots.join("\n"));
console.log(`\n${shots.length} screenshots; ${overflow.length} wider than the screen; ${errors.length} page errors`);
for (const line of [...overflow, ...errors]) console.log("  " + line);
