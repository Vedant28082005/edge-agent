// Admin-only: the `admin` fields of GET /system/health. One fetch is shared by the System page and the warning banner.
import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { api } from "../api/client";
import type { SystemHealth, SystemHealthAdmin } from "../api/types";
import { when } from "../format";
import { useLive } from "../live";
import { Status, type Tone } from "../ui";

const REFRESH_MS = 60_000;
export const DISK_WARN = 80, DISK_CRITICAL = 90; // the gateway's disk warnings use the same limits

type Health = { data: SystemHealth | null; failed: boolean; reload: () => void };
const Ctx = createContext<Health>({ data: null, failed: false, reload: () => {} });

export function SystemProvider({ enabled, children }: { enabled: boolean; children: ReactNode }) {
  const { autoRev } = useLive(); // bumped when automations change, the kill switch included
  const [state, setState] = useState<{ data: SystemHealth | null; failed: boolean }>({ data: null, failed: false });
  const reload = useCallback(() => {
    if (!enabled) return;
    api<SystemHealth>("GET", "/system/health")
      .then((data) => setState({ data, failed: false }))
      .catch(() => setState((s) => ({ data: s.data, failed: true })));
  }, [enabled]);
  useEffect(() => {
    reload();
    if (!enabled) return;
    const t = setInterval(reload, REFRESH_MS);
    return () => clearInterval(t);
  }, [enabled, reload, autoRev]);
  return <Ctx.Provider value={{ ...state, reload }}>{children}</Ctx.Provider>;
}

/** Shown on every page, to admins only, while automations are switched off or a disk is getting full. */
export function SystemBanner() {
  const { data } = useContext(Ctx);
  const admin = data?.admin;
  if (!admin) return null;
  const full = [["main computer", admin.disk.brain_pct], ["vision computer", admin.disk.vlmpi_pct]]
    .filter((d): d is [string, number] => typeof d[1] === "number" && d[1] >= DISK_WARN);
  return (
    <div className="system-banners">
      {!admin.automations.enabled && <div className="banner warn" role="alert">Automations are switched off. No rule runs until an admin switches them on (Automations page).</div>}
      {full.map(([name, pct]) => (
        <div key={name} className={`banner ${pct >= DISK_CRITICAL ? "risk" : "warn"}`} role="alert">
          The disk of the {name} is {pct}% full.
        </div>
      ))}
    </div>
  );
}

type Row = { label: string; tone: Tone; value: string; note?: string };

const working = (label: string, ok: boolean | null): Row =>
  ok === null ? { label, tone: "off", value: "Unknown or not set up" } : { label, tone: ok ? "ok" : "risk", value: ok ? "Working" : "Not working" };

const mb = (bytes: number) => `${(bytes / 1048576).toFixed(1)} MB`;

function disk(label: string, pct: number | null): Row {
  if (pct === null) return { label, tone: "off", value: "Not measured" };
  return { label, tone: pct >= DISK_CRITICAL ? "risk" : pct >= DISK_WARN ? "warn" : "ok", value: `${pct}% full` };
}

function backup(b: SystemHealthAdmin["backup"]): Row {
  const label = "Last backup";
  if (b.last_ok_ts === null || b.age_hours === null) return { label, tone: "warn", value: "None recorded" };
  const h = b.age_hours;
  const value = h < 1 ? "Less than an hour ago" : h < 48 ? `${Math.round(h)} hours ago` : `${Math.floor(h / 24)} days ago`;
  return { label, tone: h <= 26 ? "ok" : h <= 50 ? "warn" : "risk", value, note: when(b.last_ok_ts * 1000) };
}

function devices(n: SystemHealthAdmin["nodes"]): Row {
  const label = "Devices";
  if (n.total === null || n.online === null) return { label, tone: "off", value: "Unknown" };
  const tone: Tone = n.online === n.total ? "ok" : n.online === 0 ? "risk" : "warn";
  return { label, tone, value: `${n.online} of ${n.total} responding`, note: n.stale.length ? `Not responding: ${n.stale.join("; ")}` : undefined };
}

export function rows(a: SystemHealthAdmin): Row[] {
  const llm = working("Chat assistant", a.llm.ok);
  if (a.llm.latency_ms !== null) llm.note = `Its health check took ${Math.round(a.llm.latency_ms)} ms`;
  return [
    { label: "Automations", tone: a.automations.enabled ? "ok" : "risk", value: a.automations.enabled ? "Switched on" : "Switched off" },
    llm,
    working("Camera questions", a.vision.ok),
    working("Voice recognition", a.speech.ok),
    devices(a.nodes),
    disk("Disk, main computer", a.disk.brain_pct),
    disk("Disk, vision computer", a.disk.vlmpi_pct),
    backup(a.backup),
    a.db.bytes === null
      ? { label: "Assistant's database", tone: "off", value: "Not reported" }
      : { label: "Assistant's database", tone: "ok", value: mb(a.db.bytes), note: a.db.wal_bytes === null ? undefined : `Write log ${mb(a.db.wal_bytes)}` },
  ];
}

const SERVICES: Record<string, string> = { gateway: "Web gateway", "device-hub": "Device hub", agent: "Assistant", "vision-node": "Vision computer" };
const TONE_WORD: Record<Tone, string> = { ok: "Good", warn: "Check", risk: "Problem", off: "Unknown" };

function Line({ label, tone, value, note }: Row) {
  return (
    <li className={`card system-${tone}`} aria-label={label}>
      <header>
        <h3>{label}</h3>
        <span className="spacer" />
        <Status tone={tone} word={TONE_WORD[tone]} />
      </header>
      <p>{value}</p>
      {note && <p className="muted small">{note}</p>}
    </li>
  );
}

export function System() {
  const { data, failed, reload } = useContext(Ctx);
  useEffect(() => { reload(); }, [reload]); // opening the page asks again
  return (
    <section>
      <header className="row">
        <h2>System</h2>
        <span className="spacer" />
        <button className="sm" onClick={reload}>Refresh</button>
      </header>
      {failed && <p className="err" role="alert">The system status could not be read.</p>}
      {data && !data.admin && <p className="muted">This gateway does not report system details yet.</p>}
      {data?.admin && (
        <>
          <ul className="plain grid">{rows(data.admin).map((r) => <Line key={r.label} {...r} />)}</ul>
          <h3 className="section-title">Services</h3>
          <ul className="plain grid">
            {(data.nodes ?? []).map((n) => (
              <Line key={n.name} label={SERVICES[n.name ?? ""] ?? n.name ?? "Service"} tone={n.up ? "ok" : "risk"} value={n.up ? "Running" : "Not responding"} />
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
