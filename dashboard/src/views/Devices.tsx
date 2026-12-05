import { useEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { api, session } from "../api/client";
import type { ConfirmationRequired } from "../api/events";
import type { Capability, Endpoint, SetResult } from "../api/types";
import { explain } from "../errors";
import { capLabel, formatValue, roomLabel, roomSummary, sentence, type Value } from "../format";
import { IconCover, IconFan, IconLight, IconLock, IconOutlet, IconSensor, IconThermostat, IconUnlock } from "../icons";
import { settleKey, useLive, type Settle } from "../live";
import { useToast } from "../toast";
import { CommandState, NotResponding, Switch } from "../ui";
import { Scenes } from "./Scenes";

const TYPE_ICON: Record<string, () => React.JSX.Element> = {
  light: IconLight, fan: IconFan, outlet: IconOutlet, cover: IconCover, thermostat: IconThermostat, sensor: IconSensor, lock: IconLock,
};
const TOGGLE_DEBOUNCE_MS = 250;
const TAP_TYPES = new Set(["light", "fan", "outlet"]);
const NO_RESPONSE = "Didn't respond.";
const UNKNOWN = "Unknown";
// Outcomes that say more than "it did not answer": the approval was refused or used up, or there were too many requests.
const EXPLAINED = new Set(["expired", "used", "hash_mismatch", "unknown", "confirmation_required", "rate_limited"]);

// While settling, "Moving…" runs for at most the capability's announced settle_s. If the result message never arrives
// (lost socket), it stops claiming motion once that time is up. Driven strictly by server events; success is silent.
export function SettleTrail({ s, cap }: { s?: Settle; cap: Capability }) {
  const last = s?.phases[s.phases.length - 1];
  const deadline = last === "settling" ? s?.deadline : undefined;
  const [lapsed, setLapsed] = useState(false);
  useEffect(() => {
    setLapsed(false);
    if (deadline === undefined) return;
    const left = deadline - Date.now();
    if (left <= 0) { setLapsed(true); return; }
    const t = setTimeout(() => setLapsed(true), left);
    return () => clearTimeout(t);
  }, [deadline]);
  if (!s || (last !== "settling" && last !== "settle_timeout")) return null;
  const text = last === "settle_timeout"
    ? `Didn't get there${s.observed == null ? "" : `, stopped at ${formatValue(cap, s.observed, true)}`}`
    : lapsed ? "No result yet" : "Moving…";
  return <span className={`motion settle-${last}`} role="status" aria-label="motion progress">{text}</span>;
}

type Pending = { value: Value; summary: string; action: ConfirmationRequired["action"] };

function pendingWords(cap: Capability, value: Value): string {
  if (cap.id === "lock") return value === "unlocked" ? "Unlocking…" : "Locking…";
  if (typeof value === "boolean") return value ? "Turning on…" : "Turning off…";
  return "Setting…";
}

// Shared send/confirm machinery for any capability. A press shows the wanted value at once; the gateway's answer settles
// it; a failure rolls it back and offers Retry. The server's own prompt (summary) and the exact action to mint for are
// the only confirm text shown; the client never writes its own wording and never sees or stores the confirmation handle.
function useCommand(ep: Endpoint, cap: Capability | undefined) {
  const { noteSettle } = useLive();
  const [err, setErr] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<Pending | null>(null);
  const [busy, setBusy] = useState(false);
  const [queued, setQueued] = useState(false);
  const [want, setWant] = useState<Value | null>(null);
  const last = useRef<Value | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const cur = cap ? ep.state?.[cap.id] : undefined;
  useEffect(() => () => clearTimeout(timer.current), []);
  useEffect(() => { setWant(null); }, [cur]); // the server state arrived: drop the wanted value

  const send = async (value: Value, token?: string): Promise<boolean> => {
    if (!cap) return false;
    setErr(null);
    setBusy(true);
    try {
      const r = await api<SetResult>("POST", `/devices/${ep.endpoint_id}/set`, { capability: cap.id, value, ...(token ? { confirmation_token: token } : {}) });
      if (!r.ok) { setErr(r.error && EXPLAINED.has(r.error) ? explain(r.error) : NO_RESPONSE); return false; }
      noteSettle(ep.endpoint_id, cap.id, "accepted");
      if (r.status === "moving") noteSettle(ep.endpoint_id, cap.id, "settling", cap.settle_s);
      return true;
    } catch (e) {
      const { code, status, body } = e as { code?: string; status?: number; body?: Partial<ConfirmationRequired> };
      if (code === "confirmation_required" && body?.summary && body.action) setConfirm({ value, summary: body.summary, action: body.action });
      else setErr(status === 502 || status === 504 || code === "endpoint_offline" ? NO_RESPONSE : explain(e));
      return false;
    } finally { setBusy(false); }
  };

  const commit = async (value: Value) => {
    last.current = value;
    setWant(value);
    if (!(await send(value))) setWant(null);
  };
  // Rapid toggles collapse into one command carrying the last value.
  const toggle = (value: boolean) => {
    last.current = value;
    setWant(value);
    setErr(null);
    setQueued(true);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => { setQueued(false); void commit(value); }, TOGGLE_DEBOUNCE_MS);
  };

  // Direct flow for risk:confirm: the gateway mints the token on POST /confirmations {action}; we only pass it along.
  const confirmDirect = async () => {
    if (confirm === null) return;
    setBusy(true); setErr(null);
    try {
      const m = await api<{ confirmation_token?: string }>("POST", "/confirmations", { action: confirm.action });
      const v = confirm.value;
      setConfirm(null);
      setBusy(false);
      await send(v, m.confirmation_token);
    } catch (e) { setErr(explain(e)); setConfirm(null); } finally { setBusy(false); }
  };

  const pending = cap && (busy || queued) && last.current !== null ? pendingWords(cap, last.current) : null;
  return {
    value: want ?? cur, busy, pending, err, confirm, commit, toggle, confirmDirect,
    cancel: () => setConfirm(null),
    retry: () => { if (last.current !== null) void commit(last.current); },
  };
}
type Command = ReturnType<typeof useCommand>;

export function ConfirmInline({ summary, busy, onConfirm, onCancel }: { summary: string; busy: boolean; onConfirm: () => void; onCancel: () => void }) {
  return (
    <div className="conf" role="group" aria-label="Confirmation required">
      <p>{summary}</p>
      <div className="row">
        <button className="primary" onClick={onConfirm} disabled={busy}>Confirm</button>
        <button onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}

function Feedback({ cmd, showPending = true }: { cmd: Command; showPending?: boolean }) {
  return (
    <>
      <CommandState pending={showPending ? cmd.pending : null} error={cmd.err} onRetry={cmd.retry} />
      {cmd.confirm && <ConfirmInline summary={cmd.confirm.summary} busy={cmd.busy} onConfirm={cmd.confirmDirect} onCancel={cmd.cancel} />}
    </>
  );
}

// One actuator that is not the card's power switch: switch, choice, slider or number.
function Control({ ep, cap, offline }: { ep: Endpoint; cap: Capability; offline: boolean }) {
  const { settle } = useLive();
  const cmd = useCommand(ep, cap);
  const cur = ep.state?.[cap.id];
  const [draft, setDraft] = useState<number | null>(null);
  useEffect(() => { setDraft(null); }, [cur]);
  useEffect(() => { if (cmd.err) setDraft(null); }, [cmd.err]); // failed: back to the last known value
  const label = capLabel(cap.id);
  const disabled = offline || cmd.busy;
  let control: ReactNode;
  if (session.role === "guest") {
    control = <span className="readout">{formatValue(cap, cur, true)}</span>; // guests never get a control that won't work for them
  } else if (cap.type === "bool") {
    control = <Switch label={`${ep.name} ${label.toLowerCase()}`} checked={cmd.value === true} disabled={offline} pending={!!cmd.pending} onChange={cmd.toggle} />;
  } else if (cap.type === "enum") {
    control = (
      <select aria-label={label} value={typeof cmd.value === "string" ? cmd.value : ""} disabled={disabled} onChange={(e) => void cmd.commit(e.target.value)}>
        {typeof cmd.value !== "string" && <option value="" disabled>—</option>}
        {(cap.values ?? []).map((v) => <option key={v} value={v}>{sentence(v)}</option>)}
      </select>
    );
  } else if (cap.min != null && cap.max != null) {
    const shown = draft ?? (typeof cmd.value === "number" ? cmd.value : cap.min);
    const fill = cap.max > cap.min ? ((shown - cap.min) / (cap.max - cap.min)) * 100 : 0;
    // The command goes out on release (pointer up / key up), never on every drag tick.
    const release = () => { if (draft !== null && draft !== cur) void cmd.commit(draft); };
    const words = formatValue(cap, shown, true);
    control = (
      <span className="slider">
        <input type="range" aria-label={label} aria-valuetext={words} min={cap.min} max={cap.max} step={cap.type === "int" ? 1 : "any"} value={shown} disabled={disabled}
          tabIndex={offline ? -1 : undefined} style={{ "--fill": `${fill}%` } as React.CSSProperties}
          onChange={(e) => setDraft(Number(e.target.value))} onPointerUp={release} onKeyUp={release} />
        <output aria-label={`${label} value`}>{words}</output>
      </span>
    );
  } else {
    control = <input type="number" aria-label={label} defaultValue={typeof cur === "number" ? cur : undefined} disabled={disabled}
      onKeyDown={(e) => { if (e.key === "Enter") void cmd.commit(Number((e.target as HTMLInputElement).value)); }} />;
  }
  return (
    <div className="cap">
      <span className="cap-name">{label}</span>
      {control}
      <Feedback cmd={cmd} />
      <SettleTrail s={settle[settleKey(ep.endpoint_id, cap.id)]} cap={cap} />
    </div>
  );
}

// A sensor of a device that is not responding has no current value: the last one must never be shown as if it were.
function SensorValue({ ep, cap, hubDown }: { ep: Endpoint; cap: Capability; hubDown: boolean }) {
  const unknown = !ep.online || hubDown;
  const value = unknown ? UNKNOWN : formatValue(cap, ep.state?.[cap.id]);
  const selfExplaining = cap.id === "temperature" || cap.id === "humidity";
  return (
    <div className="sensor">
      <span className={selfExplaining ? "sr-only" : "cap-name"}>{capLabel(cap.id)}</span>
      <span className={`sensor-value${unknown ? " muted" : ""}`}>{value}</span>
    </div>
  );
}

export function EndpointCard({ ep, hubDown = false }: { ep: Endpoint; hubDown?: boolean }) {
  const guest = session.role === "guest";
  const offline = !ep.online || !ep.enabled || hubDown;
  const power = ep.capabilities.find((c) => c.id === "power" && c.type === "bool" && c.kind === "actuator");
  const cmd = useCommand(ep, power);
  const on = !!power && cmd.value === true && ep.online && !hubDown;
  // The whole card is a switch only where a stray tap does no harm: one plain on/off capability, nothing to confirm.
  const tappable = !guest && !offline && !!power && ep.capabilities.length === 1 && ep.risk !== "confirm" && TAP_TYPES.has(ep.type);
  const tap = (e: MouseEvent) => {
    if ((e.target as HTMLElement).closest("button, input, select, a, label, .conf, [role=alert]")) return;
    cmd.toggle(cmd.value !== true);
  };
  const position = ep.capabilities.find((c) => c.id === "position" && ep.type === "cover");
  const sensors = ep.capabilities.filter((c) => c.kind === "sensor");
  const controls = ep.capabilities.filter((c) => c.kind === "actuator" && c !== power);
  const Icon = TYPE_ICON[ep.type] ?? IconSensor;

  let sub: ReactNode = null;
  if (!ep.online && !hubDown) sub = <NotResponding />;
  else if (!ep.enabled) sub = "Paused";
  else if (cmd.pending) sub = <span aria-live="polite">{cmd.pending}</span>;
  else if (power) sub = cmd.value === true ? "On" : cmd.value === false ? "Off" : null;
  else if (position && ep.state?.position != null) sub = formatValue(position, ep.state.position);

  return (
    <article className={`card device${on ? " is-on" : ""}${offline ? " offline" : ""}${tappable ? " tappable" : ""}${cmd.pending ? " is-pending" : ""}`}
      aria-label={ep.name} onClick={tappable ? tap : undefined}>
      <header className="device-head">
        <span className="type-icon"><Icon /></span>
        <div className="device-title">
          <h3>{ep.name}</h3>
          {sub && <p className="device-sub">{sub}</p>}
        </div>
        {guest && <span className="badge view-only">View only</span>}
        {power && !guest && <Switch label={ep.name} checked={cmd.value === true} disabled={offline} pending={!!cmd.pending} onChange={cmd.toggle} />}
      </header>
      {power && <Feedback cmd={cmd} showPending={false} />}
      {sensors.length > 0 && <div className="sensors">{sensors.map((c) => <SensorValue key={c.id} ep={ep} cap={c} hubDown={hubDown} />)}</div>}
      {controls.map((c) => <Control key={c.id} ep={ep} cap={c} offline={offline} />)}
    </article>
  );
}

// Risky devices look different: never a switch. Unlock always goes through the server's confirmation.
export function LockCard({ ep, hubDown = false }: { ep: Endpoint; hubDown?: boolean }) {
  const cap = ep.capabilities.find((c) => c.kind === "actuator") ?? ep.capabilities[0];
  const cmd = useCommand(ep, cap);
  // A lock never shows the wanted value as if it had happened: only what the server reported.
  const locked = ep.state?.[cap.id] !== "unlocked";
  const guest = session.role === "guest";
  const offline = !ep.online || !ep.enabled || hubDown;
  const Icon = locked ? IconLock : IconUnlock;
  const state = locked ? "Locked" : "Unlocked";

  return (
    <article className={`card device lock-card${locked ? "" : " unlocked"}${offline ? " offline" : ""}`} aria-label={ep.name}>
      <header className="device-head">
        <span className="type-icon"><Icon /></span>
        <div className="device-title">
          <h3>{ep.name}</h3>
          <p className="device-sub">
            {!ep.online && !hubDown ? <NotResponding /> : !ep.enabled ? "Paused" : <span className="secured-label">Secured device</span>}
          </p>
        </div>
        {guest && <span className="badge view-only">View only</span>}
      </header>
      <p className="lock-state">{offline ? `Last known: ${state.toLowerCase()}` : state}</p>
      {!guest && (
        <button className="unlock-action" disabled={offline || cmd.busy} onClick={() => void cmd.commit(locked ? "unlocked" : "locked")}>
          {cmd.pending ?? (locked ? "Unlock…" : "Lock…")}
        </button>
      )}
      {!guest && <Feedback cmd={cmd} showPending={false} />}
    </article>
  );
}

type Tile = { key: string; label: string; value: string };

// Only what is worth a glance: temperature, humidity, and what is on. Each tile is named after the capability it shows
// (never after the device, whose name may say something else), and nothing stale is shown.
export function summaryTiles(eps: Endpoint[], hubDown: boolean): Tile[] {
  if (hubDown) return [];
  const live = eps.filter((e) => e.online && e.enabled);
  const out: Tile[] = [];
  for (const id of ["temperature", "humidity"]) {
    for (const e of live) {
      const cap = e.capabilities.find((c) => c.id === id && c.kind === "sensor");
      const v = e.state?.[id];
      if (cap && typeof v === "number") { out.push({ key: id, label: capLabel(id), value: formatValue(cap, v, true) }); break; }
    }
  }
  const on = live.filter((e) => e.state?.power === true);
  if (on.length) out.push({ key: "on", label: "On now", value: on.length === 1 ? on[0].name : `${on.length} devices` });
  return out;
}

function ReadingsStrip({ eps, hubDown }: { eps: Endpoint[]; hubDown: boolean }) {
  const tiles = summaryTiles(eps, hubDown);
  if (!tiles.length) return null;
  return (
    <div className="readings-strip" role="group" aria-label="Room readings">
      {tiles.map((t) => (
        <div key={t.key} className="reading">
          <div className="reading-label">{t.label}</div>
          <div className="reading-value">{t.value}</div>
        </div>
      ))}
    </div>
  );
}

export function Devices() {
  const { endpoints, loadError, ws } = useLive();
  const toast = useToast();
  useEffect(() => { if (loadError) toast(loadError); }, [loadError, toast]);
  const rooms = useMemo(() => [...new Set((endpoints ?? []).map((e) => e.room))].sort((a, b) => a.localeCompare(b)), [endpoints]);
  const [room, setRoom] = useState<string | null>(null);
  const activeRoom = room && rooms.includes(room) ? room : rooms[0] ?? null;
  const roomEps = useMemo(() => (endpoints ?? []).filter((e) => e.room === activeRoom), [endpoints, activeRoom]);
  const others = rooms.filter((r) => r !== activeRoom);
  // Without the live connection nothing on screen is known to be current: no controls, no sensor values.
  const hubDown = ws === "reconnecting" || ws === "closed";
  const empty = session.role === "guest" ? "No devices visible to you." : session.role === "admin" ? "No devices yet. Add one in Admin." : "No devices yet.";

  return (
    <section>
      <h2>Devices</h2>
      {loadError && <p className="err" role="alert">{loadError}</p>}
      {endpoints === null && !loadError && (
        <div className="grid" aria-busy="true" aria-label="Loading devices">
          {[0, 1, 2].map((i) => <div key={i} className="card skeleton" aria-hidden="true"><span className="sk sk-title" /><span className="sk sk-line" /><span className="sk sk-line" /></div>)}
        </div>
      )}
      {endpoints?.length === 0 && <div className="empty"><p>{empty}</p></div>}
      {endpoints !== null && endpoints.length > 0 && <Scenes hubDown={hubDown} />}
      {rooms.length > 0 && (
        <div className="devices-layout">
          <nav className="room-tabs segmented" aria-label="Rooms">
            {rooms.map((r) => (
              <button key={r} aria-pressed={r === activeRoom} onClick={() => setRoom(r)}>{roomLabel(r)}</button>
            ))}
          </nav>
          <div className="devices-main">
            {activeRoom && (
              <div>
                <h3 className="room-name">{roomLabel(activeRoom)}</h3>
                <ReadingsStrip eps={roomEps} hubDown={hubDown} />
                <div className="grid">
                  {roomEps.map((e) => (e.type === "lock" ? <LockCard key={e.endpoint_id} ep={e} hubDown={hubDown} /> : <EndpointCard key={e.endpoint_id} ep={e} hubDown={hubDown} />))}
                </div>
              </div>
            )}
          </div>
          {others.length > 0 && (
            <aside className="rail" aria-label="Other rooms">
              <h3>Other rooms</h3>
              {others.map((r) => (
                <button key={r} type="button" className="rail-room" onClick={() => setRoom(r)}>
                  <span>{roomLabel(r)}</span>
                  <span className="muted small">{roomSummary((endpoints ?? []).filter((e) => e.room === r))}</span>
                </button>
              ))}
            </aside>
          )}
        </div>
      )}
    </section>
  );
}
