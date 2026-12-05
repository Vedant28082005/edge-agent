// Shared pieces: the switch, status marks and command feedback. Every status has a word or a shape besides its colour.
import type { ReactNode } from "react";
import { IconWarn } from "./icons";

/** A real switch: a button with role=switch, so Space and Enter work and the state is announced. */
export function Switch({ checked, label, disabled, pending, onChange }: {
  checked: boolean; label: string; disabled?: boolean; pending?: boolean; onChange: (next: boolean) => void;
}) {
  return (
    <button type="button" role="switch" className="switch" aria-checked={checked} aria-label={label} aria-busy={pending || undefined}
      disabled={disabled} tabIndex={disabled ? -1 : undefined} onClick={() => onChange(!checked)}>
      <span className="switch-track" aria-hidden="true"><span className="switch-knob" /></span>
    </button>
  );
}

export function NotResponding({ children = "Not responding" }: { children?: ReactNode }) {
  return <span className="status status-warn"><IconWarn />{children}</span>;
}

export type Tone = "ok" | "warn" | "risk" | "off";

/** A coloured dot with its meaning as text beside it, or as the accessible name when `compact`. */
export function Status({ tone, word, compact }: { tone: Tone; word: string; compact?: boolean }) {
  return compact
    ? <span className={`status status-${tone}`} role="img" aria-label={word} title={word}><span className="dot" /></span>
    : <span className={`status status-${tone}`}><span className="dot" aria-hidden="true" />{word}</span>;
}

/** What a command is doing. Silent when it worked. */
export function CommandState({ pending, error, onRetry }: { pending: string | null; error: string | null; onRetry?: () => void }) {
  return (
    <>
      <span className="cmd-pending" aria-live="polite">{pending ?? ""}</span>
      {error && (
        <span className="err cmd-failed" role="alert">
          <span>{error}</span>
          {onRetry && <button type="button" className="link" onClick={onRetry}>Retry</button>}
        </span>
      )}
    </>
  );
}
