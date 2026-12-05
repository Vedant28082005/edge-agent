// Every piece of device wording on screen goes through here, so a value reads the same on a card, in a tile,
// in the admin activity table and in the live feed. Pure functions only.
import type { ActionLogEntry, ActionStatus, Capability, Endpoint } from "./api/types";

export type Value = boolean | number | string;

const LOCALE = "en-IN";

/** Sentence case for room names: "Living Room" -> "Living room". All-capital words ("TV") are kept. */
export function sentence(text: string): string {
  const t = text.trim().replace(/_/g, " ");
  const words = t.split(/\s+/).map((w, i) => (i > 0 && /^\p{Lu}[\p{Ll}'’]*$/u.test(w) ? w.toLowerCase() : w));
  const s = words.join(" ");
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
}
export const roomLabel = sentence;

const CAP_NAMES: Record<string, string> = {
  power: "Power", brightness: "Brightness", speed: "Fan speed", position: "Position", target: "Target temperature",
  mode: "Mode", temperature: "Temperature", humidity: "Humidity", lock: "Lock", color_temp: "Colour temperature",
  motion: "Motion", occupancy: "Presence", presence: "Presence", contact: "Contact", illuminance: "Light level",
};
export const capLabel = (id: string) => CAP_NAMES[id] ?? sentence(id);

/** At most one decimal, never "21.50". */
export const num = (v: number) => String(Math.round(v * 10) / 10);
export const temperature = (v: number) => `${Math.round(v)}°`;
export const percent = (v: number) => `${Math.round(v)}%`;

const DETECTS = new Set(["motion", "occupancy", "presence", "leak", "smoke"]);
const OPENS = new Set(["contact", "door", "window"]);

export function boolWord(capId: string, v: boolean): string {
  if (DETECTS.has(capId)) return v ? "Detected" : "Clear";
  if (OPENS.has(capId)) return v ? "Open" : "Closed";
  return v ? "On" : "Off";
}

const THIRDS = ["Low", "Medium", "High"];

/** Low / Medium / High from the capability's range; a short stepped range other than three reads "Speed 2 of 5". */
export function fanSpeed(v: number, cap: Pick<Capability, "min" | "max">): string {
  const { min, max } = cap;
  if (min == null || max == null || max <= min) return `Speed ${num(v)}`;
  if (v <= 0 && min <= 0) return "Off";
  const first = min <= 0 ? 1 : min;
  const levels = Math.round(max - first) + 1;
  const step = Math.round(v - first) + 1;
  if (levels === 3) return THIRDS[Math.min(2, Math.max(0, step - 1))];
  if (levels <= 10) return `Speed ${step} of ${levels}`;
  return THIRDS[Math.min(2, Math.max(0, Math.ceil(((v - min) / (max - min)) * 3) - 1))];
}

export function coverPosition(v: number, cap: Pick<Capability, "min" | "max"> = {}): string {
  const min = cap.min ?? 0, max = cap.max ?? 100;
  if (v <= min) return "Closed";
  if (v >= max) return "Open";
  return `Open ${percent(((v - min) / (max - min)) * 100)}`;
}

const isTemperature = (id: string, unit?: string) => id === "temperature" || id === "target" || unit === "C" || unit === "°C" || unit === "°F";

/** A capability's value as people read it. `labelled` means the capability's name is already beside it. */
export function formatValue(cap: Pick<Capability, "id" | "min" | "max" | "unit">, v: unknown, labelled = false): string {
  if (v == null) return "—";
  if (typeof v === "boolean") return boolWord(cap.id, v);
  if (typeof v !== "number") return sentence(String(v));
  if (cap.id === "speed") return fanSpeed(v, cap);
  if (cap.id === "position") return coverPosition(v, cap);
  if (cap.id === "humidity") return labelled ? percent(v) : `${percent(v)} humidity`;
  if (cap.id === "color_temp") return `${Math.round(v)}K`;
  if (isTemperature(cap.id, cap.unit)) return temperature(v);
  if (cap.id === "brightness" || cap.unit === "%") return percent(v);
  return cap.unit ? `${num(v)} ${cap.unit}` : num(v);
}

/**
 * A value inside a rule ("temperature is above 21.5°"). Same words as everywhere else, except that a threshold
 * is a setting, not a reading: it is never rounded away, and a cover compared by size reads as a percentage.
 */
export function ruleValue(cap: Pick<Capability, "id" | "min" | "max" | "unit">, v: Value, compared = false): string {
  if (typeof v === "number") {
    if (isTemperature(cap.id, cap.unit)) return `${num(v)}°`;
    if (cap.id === "position" && compared) return percent(v);
  }
  return formatValue(cap, v, true).toLowerCase();
}

// ---------------------------------------------------------------- time
const timeFmt = new Intl.DateTimeFormat(LOCALE, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const dayFmt = new Intl.DateTimeFormat(LOCALE, { day: "numeric", month: "short" });
const yearFmt = new Intl.DateTimeFormat(LOCALE, { day: "numeric", month: "short", year: "numeric" });

/** "Today, 01:48", "Yesterday, 23:10", "3 Dec, 14:02" in the browser's time zone. `ms` since the epoch. */
export function when(ms: number, now: number = Date.now()): string {
  const d = new Date(ms), n = new Date(now);
  const days = Math.round((new Date(n.getFullYear(), n.getMonth(), n.getDate()).getTime() - new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()) / 86_400_000);
  const day = days === 0 ? "Today" : days === 1 ? "Yesterday" : (d.getFullYear() === n.getFullYear() ? dayFmt : yearFmt).format(d);
  return `${day}, ${timeFmt.format(d)}`;
}

// ---------------------------------------------------------------- counts
export const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

/** One line about a room: how much is on, and anything that is not responding. */
export function roomSummary(eps: Endpoint[]): string {
  const down = eps.filter((e) => !e.online).length;
  const powered = eps.filter((e) => e.online && typeof e.state?.power === "boolean");
  const on = powered.filter((e) => e.state?.power === true).length;
  let text = !powered.length ? plural(eps.length, "device") : on === 0 ? "All off" : on === powered.length ? `${on} on` : `${on} on · ${powered.length - on} off`;
  if (down) text += ` · ${down} not responding`;
  return text;
}

// ---------------------------------------------------------------- sentences about actions
type CapLike = Pick<Capability, "id" | "min" | "max" | "unit">;

/** What a value did, as the end of "<device> ...". */
function didPhrase(cap: CapLike, v: Value): string {
  if (cap.id === "power" && typeof v === "boolean") return v ? "turned on" : "turned off";
  if (cap.id === "lock") return String(v) === "unlocked" ? "unlocked" : "locked";
  if (cap.id === "position" && typeof v === "number") {
    const p = coverPosition(v, cap);
    return p === "Closed" ? "closed" : p === "Open" ? "opened" : `set to ${p.toLowerCase()}`;
  }
  const shown = formatValue(cap, v, true);
  if (cap.id === "speed") return `set to ${shown.toLowerCase()}`; // "set to low", "set to speed 3 of 5"
  if (cap.id === "brightness") return `set to ${shown}`;
  return `${capLabel(cap.id).toLowerCase()} set to ${shown}`;
}

/** The same change as an attempt ("turn off"), for rows where nothing is known to have happened. */
function tryPhrase(cap: CapLike, v: Value): string {
  const did = didPhrase(cap, v);
  return did.replace(/^turned /, "turn ").replace(/^unlocked$/, "unlock").replace(/^locked$/, "lock").replace(/^closed$/, "close").replace(/^opened$/, "open").replace(/(^| )set to /, "$1set to ");
}

const capOf = (ep: Endpoint | undefined, id: string): CapLike => ep?.capabilities.find((c) => c.id === id) ?? { id };

export function stateSentence(name: string, ep: Endpoint | undefined, values: Record<string, unknown>): string {
  const parts = Object.entries(values).map(([id, v]) => {
    const cap = capOf(ep, id);
    if (id === "power" && typeof v === "boolean") return v ? "turned on" : "turned off";
    if (id === "lock") return String(v) === "unlocked" ? "unlocked" : "locked";
    return `${capLabel(id).toLowerCase()} ${formatValue(cap, v, true)}`;
  });
  return `${name} ${parts.join(", ")}`;
}

const SUCCEEDED = new Set<ActionStatus>(["done", "moving", "settled"]);

export function actionText(r: ActionLogEntry, ep: Endpoint | undefined, sceneName?: string): string {
  if (r.kind === "run_scene") {
    const scene = sceneName ?? r.scene_id ?? "a scene";
    return SUCCEEDED.has(r.status) ? `Ran scene ${scene}` : `Run scene ${scene}`;
  }
  const name = ep?.name ?? "A removed device";
  if (!r.capability || r.value == null) return `${name} command`;
  const cap = capOf(ep, r.capability);
  return SUCCEEDED.has(r.status) ? `${name} ${didPhrase(cap, r.value)}` : `${name}: ${tryPhrase(cap, r.value)}`;
}

export const STATUS_WORDS: Record<ActionStatus, string> = {
  done: "Completed", moving: "Moving", settled: "Reached target", settle_timeout: "Did not reach target", failed: "Failed",
  blocked: "Blocked", confirmation_required: "Waiting for confirmation", declined: "Declined", expired: "Expired", denied: "Not allowed",
};

export function sourceWords(source: string): string {
  if (source.startsWith("automation:")) return "Automation";
  return ({ direct: "App", agent: "Assistant", scene: "Scene", admin: "Admin" } as Record<string, string>)[source] ?? sentence(source);
}
