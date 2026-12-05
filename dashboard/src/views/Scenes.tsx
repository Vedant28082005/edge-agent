// The scenes that exist (GET /scenes), each with a run action (POST /scenes/{id}/run). Creating scenes is not done here.
import { useCallback, useEffect, useState } from "react";
import { api } from "../api/client";
import type { Scene, SceneRunResult } from "../api/types";
import { explain } from "../errors";
import { IconScene } from "../icons";
import { useLive } from "../live";
import { CommandState } from "../ui";
import { ConfirmInline } from "./Devices";

function SceneButton({ scene, hubDown }: { scene: Scene; hubDown: boolean }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [summary, setSummary] = useState<string | null>(null);

  const run = async (token?: string) => {
    setBusy(true); setErr(null);
    try {
      const r = await api<SceneRunResult>("POST", `/scenes/${encodeURIComponent(scene.scene_id)}/run`, token ? { confirmation_token: token } : {});
      if (!r.ok) setErr("Some devices didn't respond.");
    } catch (e) {
      const { status, body } = e as { status?: number; body?: Partial<SceneRunResult> };
      if (status === 409 && body?.status === "needs_confirmation" && body.summary) setSummary(body.summary);
      else setErr(status === 502 || status === 504 ? "Didn't respond." : explain(e));
    } finally { setBusy(false); }
  };
  const confirm = async () => {
    setBusy(true);
    try {
      const m = await api<{ confirmation_token?: string }>("POST", "/confirmations", { action: { type: "run_scene", scene: scene.scene_id } });
      setSummary(null);
      await run(m.confirmation_token);
    } catch (e) { setSummary(null); setErr(explain(e)); setBusy(false); }
  };

  return (
    <li>
      <button type="button" className="scene" aria-label={`Run ${scene.name}`} disabled={busy || hubDown || scene.broken} onClick={() => void run()}>
        <IconScene /><span>{scene.name}</span>
      </button>
      {scene.broken && <span className="muted small">Needs updating</span>}
      <CommandState pending={busy ? "Running…" : null} error={err} onRetry={() => void run()} />
      {summary && <ConfirmInline summary={summary} busy={busy} onConfirm={() => void confirm()} onCancel={() => setSummary(null)} />}
    </li>
  );
}

export function Scenes({ hubDown }: { hubDown: boolean }) {
  const { feed } = useLive();
  const rev = feed.find((f) => f.msg.type === "scenes_changed")?.id ?? 0;
  const [scenes, setScenes] = useState<Scene[]>([]);
  const [failed, setFailed] = useState(false);
  const load = useCallback(() => {
    api<Scene[]>("GET", "/scenes").then((s) => { setScenes(s); setFailed(false); }).catch(() => setFailed(true));
  }, []);
  useEffect(() => { load(); }, [load, rev]);
  if (failed && !scenes.length) return <p className="muted small">Scenes could not be loaded.</p>;
  if (!scenes.length) return null;
  return (
    <ul className="plain scenes" aria-label="Scenes">
      {scenes.map((s) => <SceneButton key={s.scene_id} scene={s} hubDown={hubDown} />)}
    </ul>
  );
}
