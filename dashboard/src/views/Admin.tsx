import { useCallback, useEffect, useMemo, useState } from "react";
import { api, ApiError } from "../api/client";
import type { ActionLogEntry, ActionLogPage, ActionStatus, Endpoint, ForgetUsage, Node, Role, Scene, User } from "../api/types";
import { explain } from "../errors";
import { actionText, plural, roomLabel, sentence, sourceWords, STATUS_WORDS, when } from "../format";
import { useToast } from "../toast";
import { Status } from "../ui";

// The approve form shows the server's own error message verbatim when it sent one (e.g. a name
// collision), falling back to the generic explanation only when it didn't.
function explainApprove(e: unknown): string {
  if (e instanceof ApiError) {
    const body = e.body as { message?: string } | undefined;
    if (body?.message) return body.message;
  }
  return explain(e);
}

const csv = (s: string) => s.split(",").map((x) => x.trim()).filter(Boolean);
const ROLES: Role[] = ["admin", "member", "guest"];

// guest = rooms-only + view-only (gateway.yaml Role enum: admin, member, guest).
function RoleSelect({ value, onChange, label }: { value: Role; onChange: (r: Role) => void; label: string }) {
  return (
    <select className="quiet" aria-label={label} value={value} onChange={(e) => onChange(e.target.value as Role)}>
      {ROLES.map((r) => <option key={r} value={r}>{sentence(r)}</option>)}
    </select>
  );
}

// Room checklist, populated from the rooms currently in use (the contract has no standalone "list of rooms"
// endpoint; rooms only exist as a free-form field on endpoints and users). A room with no devices yet cannot
// be offered here until an admin places a device in it.
function RoomChecklist({ rooms, selected, onChange, label }: { rooms: string[]; selected: string[]; onChange: (next: string[]) => void; label: string }) {
  if (rooms.length === 0) return <span className="muted small">No rooms yet</span>;
  return (
    <div className="checklist" role="group" aria-label={label}>
      {rooms.map((r) => (
        <label key={r}>
          <input
            type="checkbox"
            aria-label={r}
            checked={selected.includes(r)}
            onChange={(e) => onChange(e.target.checked ? [...selected, r] : selected.filter((x) => x !== r))}
          />
          {roomLabel(r)}
        </label>
      ))}
    </div>
  );
}

function useLoad<T>(path: string) {
  const [data, setData] = useState<T | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const toast = useToast();
  const reload = useCallback(async () => {
    try { setData(await api<T>("GET", path)); setErr(null); } catch (e) { const m = explain(e); setErr(m); toast(m); }
  }, [path, toast]);
  useEffect(() => { void reload(); }, [reload]);
  return { data, err, reload };
}

function ApproveForm({ node, rooms, onDone }: { node: Node; rooms: string[]; onDone: () => void }) {
  // A pending node has no approved endpoints yet: what it announced is in pending_endpoints.
  const eps = node.pending_endpoints ?? [];
  const [rows, setRows] = useState(() => eps.map((e) => ({ local_id: e.local_id ?? "", name: e.type ? sentence(e.type) : "", room: "" })));
  const [err, setErr] = useState<string | null>(null);
  const set = (i: number, k: "name" | "room", v: string) => setRows((r) => r.map((x, j) => (j === i ? { ...x, [k]: v } : x)));
  const valid = rows.every((r) => r.name.trim() && r.room.trim());
  const datalistId = `rooms-${node.node_id}`;
  const submit = async (ev: React.FormEvent) => {
    ev.preventDefault();
    try {
      await api("POST", `/admin/nodes/${node.node_id}/approve`, {
        endpoints: rows.map((r) => ({ local_id: r.local_id, name: r.name, room: r.room })),
      });
      onDone();
    } catch (e) { setErr(explainApprove(e)); }
  };
  // The type alone does not identify a device (a temperature sensor and a presence sensor are both "Sensor"), so the
  // legend also says what the endpoint reports or controls.
  const legend = (i: number) => {
    const type = eps[i]?.type ? sentence(eps[i].type) : "Endpoint";
    const what = (eps[i]?.capabilities ?? []).map((c) => c.id).join(", ");
    return `${type}${eps.length > 1 ? ` ${i + 1}` : ""}${what ? ` (${what})` : ""}`;
  };
  return (
    <form onSubmit={submit} className="stack">
      <datalist id={datalistId}>{rooms.map((r) => <option key={r} value={r} />)}</datalist>
      {rows.map((r, i) => (
        <fieldset key={r.local_id || i}>
          <legend>{legend(i)}</legend>
          <label>Name <input required maxLength={48} value={r.name} onChange={(e) => set(i, "name", e.target.value)} /></label>
          <label>Room <input required maxLength={48} list={datalistId} value={r.room} onChange={(e) => set(i, "room", e.target.value)} /></label>
        </fieldset>
      ))}
      {err && <p className="err" role="alert">{err}</p>}
      <button className="primary" disabled={!valid}>Approve</button>
    </form>
  );
}

function NodeRow({ node, rooms, reload }: { node: Node; rooms: string[]; reload: () => void }) {
  const [open, setOpen] = useState(false);
  const [edit, setEdit] = useState(false);
  const [usage, setUsage] = useState<ForgetUsage | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const toast = useToast();
  const pending = node.status === "pending";
  // Each device appears once: one endpoint is the card itself, several are listed under it. The raw node id is only a
  // title while a node is still waiting for approval; afterwards it lives under Details with the firmware.
  const eps = pending ? [] : node.endpoints ?? [];
  const single = eps.length === 1 ? eps[0] : null;
  const title = single?.name ?? (eps.length ? `Hardware with ${plural(eps.length, "device")}` : "Unnamed device");

  const remove = async (confirm: boolean) => {
    setErr(null);
    try {
      await api("DELETE", `/admin/nodes/${node.node_id}${confirm ? "?confirm=true" : ""}`);
      setUsage(null); setConfirming(false); reload();
    } catch (e) {
      if ((e as { status?: number }).status === 409 && !confirm) {
        // The 409 body is the usage list ("2 scenes, 1 automation").
        setUsage(((e as { body?: ForgetUsage }).body) ?? {});
      } else { const m = explain(e); setErr(m); toast(m); }
    }
  };
  const find = () => api("POST", `/admin/nodes/${node.node_id}/identify`, {}).catch((e) => { const m = explain(e); setErr(m); toast(m); });

  return (
    <li className="card" aria-label={pending ? node.node_id : title}>
      <header className="device-head">
        {pending
          ? <Status tone="warn" word="Waiting for approval" compact />
          : <Status tone={node.status === "online" ? "ok" : "warn"} word={node.status === "online" ? "Responding" : "Not responding"} compact />}
        <div className="device-title">
          <h3 className="node-title">{pending ? <code>{node.node_id}</code> : title}</h3>
          <p className="device-sub">
            {pending ? "Waiting for approval" : [single ? roomLabel(single.room) : null, single && !single.enabled ? "Paused" : null].filter(Boolean).join(" · ")}
            {node.status === "offline" && <>{single ? " · " : ""}<span className="status status-warn">Not responding</span></>}
          </p>
        </div>
      </header>
      {eps.length > 1 && (
        <ul className="plain">{eps.map((e) => <li key={e.endpoint_id ?? e.local_id}><EndpointLine ep={e} reload={reload} /></li>)}</ul>
      )}
      <div className="row">
        {pending && <button className="primary" onClick={() => setOpen(!open)}>{open ? "Hide" : "Approve…"}</button>}
        <button className="secondary" onClick={() => void find()}>Find</button>
        {single?.endpoint_id && <button className="secondary" aria-expanded={edit} onClick={() => setEdit(!edit)}>{edit ? "Close" : "Edit"}</button>}
        <span className="spacer" />
        <button className="danger" onClick={() => setConfirming(true)} disabled={confirming}>Remove</button>
      </div>
      {edit && single && <EndpointForm ep={single} onSaved={() => { setEdit(false); reload(); }} />}
      {open && pending && <ApproveForm node={node} rooms={rooms} onDone={() => { setOpen(false); reload(); }} />}
      {confirming && (
        <div className="conf" role="alertdialog" aria-label="Remove device">
          {usage ? (
            <>
              <p>{usage.message ?? `Used by ${usage.scenes ?? 0} scenes and ${usage.automations ?? 0} automations.`} Removing it revokes the device&apos;s credentials.</p>
              <div className="row"><button className="primary" onClick={() => void remove(true)}>Remove anyway</button><button onClick={() => { setUsage(null); setConfirming(false); }}>Cancel</button></div>
            </>
          ) : (
            <>
              <p>Remove {pending ? "this device" : title}? The device is removed and its credentials revoked.</p>
              <div className="row"><button className="primary" onClick={() => void remove(false)}>Yes, remove</button><button onClick={() => setConfirming(false)}>Cancel</button></div>
            </>
          )}
        </div>
      )}
      {err && <p className="err" role="alert">{err}</p>}
      <details className="tech">
        <summary>Details</summary>
        <dl>
          {node.hw && <><dt>Hardware</dt><dd>{node.hw}</dd></>}
          {node.fw && <><dt>Firmware</dt><dd>{node.fw}</dd></>}
          <dt>ID</dt><dd>{node.node_id}</dd>
        </dl>
      </details>
    </li>
  );
}

function EndpointLine({ ep, reload }: { ep: Endpoint; reload: () => void }) {
  const [edit, setEdit] = useState(false);
  if (!ep.endpoint_id) return null;
  return (
    <div className="ep-line">
      <div className="row">
        <strong>{ep.name}</strong>
        <span className="muted small">{roomLabel(ep.room)}{ep.enabled === false ? " · Paused" : ""}</span>
        <span className="spacer" />
        <button className="secondary sm" aria-expanded={edit} aria-label={`${edit ? "Close" : "Edit"} ${ep.name}`} onClick={() => setEdit(!edit)}>{edit ? "Close" : "Edit"}</button>
      </div>
      {edit && <EndpointForm ep={ep} onSaved={() => { setEdit(false); reload(); }} />}
    </div>
  );
}

function EndpointForm({ ep, onSaved }: { ep: Endpoint; onSaved: () => void }) {
  const [f, setF] = useState({ name: ep.name ?? "", room: ep.room ?? "", tags: (ep.tags ?? []).join(","), risk: ep.risk ?? "normal", enabled: ep.enabled ?? true });
  const [err, setErr] = useState<string | null>(null);
  const save = async () => {
    try {
      await api("PATCH", `/admin/endpoints/${ep.endpoint_id}`, { name: f.name, room: f.room, tags: csv(f.tags), risk: f.risk, enabled: f.enabled });
      onSaved();
    } catch (e) { setErr(explain(e)); }
  };
  return (
    <div className="stack">
      <label>Name <input value={f.name} maxLength={48} onChange={(e) => setF({ ...f, name: e.target.value })} /></label>
      <label>Room <input value={f.room} maxLength={48} onChange={(e) => setF({ ...f, room: e.target.value })} /></label>
      <label>Tags <input value={f.tags} onChange={(e) => setF({ ...f, tags: e.target.value })} /></label>
      <label>Risk <select value={f.risk} onChange={(e) => setF({ ...f, risk: e.target.value as "normal" | "confirm" })}><option value="normal">Normal</option><option value="confirm">Ask before acting</option></select></label>
      <label className="inline"><input type="checkbox" checked={!f.enabled} onChange={(e) => setF({ ...f, enabled: !e.target.checked })} /> Paused</label>
      {err && <p className="err" role="alert">{err}</p>}
      <button className="primary" onClick={() => void save()}>Save</button>
    </div>
  );
}

function Nodes({ rooms }: { rooms: string[] }) {
  const { data, err, reload } = useLoad<Node[]>("/admin/nodes");
  const sorted = [...(data ?? [])].sort((a, b) => Number(b.status === "pending") - Number(a.status === "pending"));
  return (
    <div className="admin-block">
      <h3>Devices and hardware</h3>
      {err && <p className="err" role="alert">{err}</p>}
      {data === null && !err && <div className="cards" aria-busy="true" aria-label="Loading hardware"><div className="card skeleton" aria-hidden="true"><span className="sk sk-title" /><span className="sk sk-line" /></div></div>}
      <ul className="plain cards">{sorted.map((n) => <NodeRow key={n.node_id} node={n} rooms={rooms} reload={reload} />)}</ul>
      {data?.length === 0 && <div className="empty"><p>Nothing yet. New devices show up here when they join.</p></div>}
    </div>
  );
}

function UserRow({ u, rooms, reload }: { u: User; rooms: string[]; reload: () => void }) {
  const [role, setRole] = useState<Role>(u.role ?? "member");
  const [userRooms, setUserRooms] = useState<string[]>(u.rooms ?? []);
  const [confirming, setConfirming] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const patch = (body: object) => api("PATCH", `/admin/users/${u.user_id}`, body).then(() => { setErr(null); reload(); }).catch((e) => setErr(explain(e)));
  const changed = role !== (u.role ?? "member") || [...userRooms].sort().join("\n") !== [...(u.rooms ?? [])].sort().join("\n");
  return (
    <tr>
      <td>{u.username}{u.disabled && <span className="muted small"> · Paused</span>}</td>
      <td><RoleSelect value={role} onChange={setRole} label={`role of ${u.username}`} /></td>
      <td>
        {role === "admin"
          ? <span className="muted small">Every room</span>
          : <RoomChecklist rooms={rooms} selected={userRooms} onChange={setUserRooms} label={`rooms of ${u.username}`} />}
      </td>
      <td>
        <div className="btn-row">
          {changed && <button className="primary sm" onClick={() => void patch({ role, rooms: role === "admin" ? [] : userRooms })}>Save</button>}
          <button className="ghost sm" onClick={() => void patch({ disabled: !u.disabled })}>{u.disabled ? "Resume" : "Pause"}</button>
          {!confirming && <button className="danger sm" onClick={() => setConfirming(true)}>Delete</button>}
        </div>
        {confirming && (
          <div className="conf" role="alertdialog" aria-label="Delete user">
            <p>Delete {u.username}? They can no longer sign in. This cannot be undone.</p>
            <div className="row">
              <button className="primary sm" onClick={() => void api("DELETE", `/admin/users/${u.user_id}`).then(reload).catch((e) => { setConfirming(false); setErr(explain(e)); })}>Yes, delete</button>
              <button className="sm" onClick={() => setConfirming(false)}>Cancel</button>
            </div>
          </div>
        )}
        {err && <span className="err" role="alert">{err}</span>}
      </td>
    </tr>
  );
}

function Users({ rooms, users: { data, err, reload } }: { rooms: string[]; users: ReturnType<typeof useLoad<User[]>> }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<Role>("member");
  const [selRooms, setSelRooms] = useState<string[]>([]);
  const [cerr, setCerr] = useState<string | null>(null);
  const create = async (ev: React.FormEvent) => {
    ev.preventDefault();
    try {
      await api("POST", "/admin/users", { username, password, role, rooms: role === "admin" ? [] : selRooms });
      setUsername(""); setPassword(""); setRole("member"); setSelRooms([]); setCerr(null); reload();
    } catch (e) { setCerr(explain(e)); }
  };
  return (
    <div className="admin-block">
      <h3>Users</h3>
      {err && <p className="err" role="alert">{err}</p>}
      {data === null && !err && <div className="card skeleton" aria-busy="true" aria-label="Loading users"><span className="sk sk-title" /><span className="sk sk-line" /></div>}
      <div className="table-wrap"><table className="table users-table">
        <thead><tr><th>User</th><th>Role</th><th>Rooms they can use</th><th><span className="sr-only">Actions</span></th></tr></thead>
        <tbody>{(data ?? []).map((u) => <UserRow key={u.user_id} u={u} rooms={rooms} reload={reload} />)}</tbody>
      </table></div>
      <form onSubmit={create} className="stack" aria-label="Create user">
        <div className="row wrap">
          <input aria-label="New username" required maxLength={64} placeholder="Username" value={username} onChange={(e) => setUsername(e.target.value)} />
          <input aria-label="New password" required minLength={8} maxLength={256} type="password" autoComplete="new-password" placeholder="Password (min 8)" value={password} onChange={(e) => setPassword(e.target.value)} />
          <RoleSelect value={role} onChange={setRole} label="New role" />
          <button className="primary">Create</button>
        </div>
        {role !== "admin" && <RoomChecklist rooms={rooms} selected={selRooms} onChange={setSelRooms} label="New rooms" />}
      </form>
      {cerr && <p className="err" role="alert">{cerr}</p>}
    </div>
  );
}

const STATUSES: ActionStatus[] = ["done", "moving", "settled", "settle_timeout", "failed", "blocked", "confirmation_required", "declined", "expired", "denied"];
const EMPTY_FILTERS = { endpoint_id: "", user_id: "", status: "", range: "" };
const RANGES: Array<{ value: string; label: string; seconds: number }> = [
  { value: "3600", label: "Last hour", seconds: 3600 },
  { value: "86400", label: "Last 24 hours", seconds: 86400 },
  { value: "604800", label: "Last 7 days", seconds: 604800 },
  { value: "2592000", label: "Last 30 days", seconds: 2592000 },
];
const PAGE_LIMIT = 50;


function logQuery(f: typeof EMPTY_FILTERS, cursor?: string): string {
  const q = new URLSearchParams();
  if (f.endpoint_id) q.set("endpoint_id", f.endpoint_id);
  if (f.user_id) q.set("user_id", f.user_id);
  if (f.status) q.set("status", f.status);
  if (f.range) q.set("from", String(Math.floor(Date.now() / 1000) - Number(f.range)));
  if (cursor) q.set("cursor", cursor);
  const qs = q.toString();
  return `/admin/action-log${qs ? `?${qs}` : ""}`;
}

// A row is worth timing only when it was slow.
const SLOW_MS = 2000;

function ActionLog({ endpoints, users, scenes }: { endpoints: Endpoint[]; users: User[]; scenes: Scene[] }) {
  const [draft, setDraft] = useState(EMPTY_FILTERS);
  const [applied, setApplied] = useState(EMPTY_FILTERS);
  const [rows, setRows] = useState<ActionLogEntry[]>([]);
  const [next, setNext] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async (f: typeof EMPTY_FILTERS, cursor?: string) => {
    setBusy(true);
    try {
      const page = await api<ActionLogPage>("GET", logQuery(f, cursor));
      setRows((r) => (cursor ? [...r, ...page.items] : page.items));
      setNext(page.next_cursor);
      setErr(null);
    } catch (e) { setErr(explain(e)); } finally { setBusy(false); setLoaded(true); }
  }, []);
  useEffect(() => { void load(applied); }, [applied, load]);

  const set = (k: keyof typeof EMPTY_FILTERS, v: string) => setDraft((d) => ({ ...d, [k]: v }));
  const apply = (ev: React.FormEvent) => { ev.preventDefault(); setApplied(draft); };

  const slow = (r: ActionLogEntry) => (r.elapsed_ms ?? 0) > SLOW_MS;
  const anyError = rows.some((r) => r.error);
  const anySlow = rows.some(slow);

  return (
    <div className="admin-block">
      <h3>Activity</h3>
      <form onSubmit={apply} className="log-filters" aria-label="Activity filters">
        <label className="field">Device
          <select aria-label="Filter device" value={draft.endpoint_id} onChange={(e) => set("endpoint_id", e.target.value)}>
            <option value="">Any device</option>
            {endpoints.map((e) => <option key={e.endpoint_id} value={e.endpoint_id}>{e.name}{e.room ? ` (${roomLabel(e.room)})` : ""}</option>)}
          </select>
        </label>
        <label className="field">User
          <select aria-label="Filter user" value={draft.user_id} onChange={(e) => set("user_id", e.target.value)}>
            <option value="">Anyone</option>
            {users.filter((u) => u.user_id).map((u) => <option key={u.user_id} value={u.user_id}>{u.username}</option>)}
          </select>
        </label>
        <label className="field">Status
          <select aria-label="Filter status" value={draft.status} onChange={(e) => set("status", e.target.value)}>
            <option value="">Any status</option>
            {STATUSES.map((st) => <option key={st} value={st}>{STATUS_WORDS[st]}</option>)}
          </select>
        </label>
        <label className="field">When
          <select aria-label="Filter time range" value={draft.range} onChange={(e) => set("range", e.target.value)}>
            <option value="">Any time</option>
            {RANGES.map((r) => <option key={r.value} value={r.value}>{r.label}</option>)}
          </select>
        </label>
        <div className="btn-row">
          <button className="primary">Apply</button>
          <button type="button" className="secondary" onClick={() => { setDraft(EMPTY_FILTERS); setApplied(EMPTY_FILTERS); }}>Clear</button>
        </div>
      </form>
      {err && <p className="err" role="alert">{err}</p>}
      {!loaded && !err && <div className="card skeleton" aria-busy="true" aria-label="Loading actions"><span className="sk sk-title" /><span className="sk sk-line" /></div>}
      {rows.length > 0 && (
        <div className="table-wrap"><table className="table activity-table" aria-label="Activity">
          <thead><tr><th>Time</th><th>What happened</th><th>Result</th>{anyError && <th>Error</th>}{anySlow && <th>Took</th>}</tr></thead>
          <tbody>
            {rows.map((r) => {
              const ep = endpoints.find((e) => e.endpoint_id === r.endpoint_id);
              const who = r.user_id === "household" ? "Household" : users.find((u) => u.user_id === r.user_id)?.username ?? "Unknown user";
              const bad = r.status !== "done" && r.status !== "moving" && r.status !== "settled";
              return (
                <tr key={r.id} className="log-row">
                  <td className="log-time"><time dateTime={new Date(r.ts * 1000).toISOString()}>{when(r.ts * 1000)}</time></td>
                  <td>{actionText(r, ep, scenes.find((x) => x.scene_id === r.scene_id)?.name)}<span className="muted small log-by">{who} · {sourceWords(r.source)}</span></td>
                  <td className={bad ? "warn" : "muted"}>{STATUS_WORDS[r.status] ?? sentence(r.status)}</td>
                  {anyError && <td className="log-error">{r.error ? explain(r.error) : ""}</td>}
                  {anySlow && <td>{slow(r) ? `${(r.elapsed_ms! / 1000).toFixed(1)} s` : ""}</td>}
                </tr>
              );
            })}
          </tbody>
        </table></div>
      )}
      {loaded && !err && rows.length === 0 && <p className="muted">No matching actions.</p>}
      <div className="pager">
        {next && <button disabled={busy} onClick={() => load(applied, next)}>Load {PAGE_LIMIT} more</button>}
        {loaded && rows.length > 0 && <span className="count">Showing {rows.length}{next ? "" : " (all matching)"}</span>}
      </div>
    </div>
  );
}

export function Admin() {
  const { data: endpoints } = useLoad<Endpoint[]>("/devices");
  const { data: scenes } = useLoad<Scene[]>("/scenes");
  const users = useLoad<User[]>("/admin/users");
  const rooms = useMemo(() => [...new Set((endpoints ?? []).map((e) => e.room))].sort((a, b) => a.localeCompare(b)), [endpoints]);
  return (
    <section>
      <h2>Admin</h2>
      <Nodes rooms={rooms} />
      <Users rooms={rooms} users={users} />
      <ActionLog endpoints={endpoints ?? []} users={users.data ?? []} scenes={scenes ?? []} />
    </section>
  );
}
