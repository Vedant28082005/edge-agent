import type { Endpoint } from "../api/types";
import { capLabel, formatValue, sentence, stateSentence, when } from "../format";
import { useLive } from "../live";

// Live feed of what the WebSocket delivered to this browser (state, settle, confirmations, notifications), in memory only.
// The persistent history is in Admin, Activity.
// Devices are named by their admin-set label, never by endpoint id (handoff rule 4).
const LEVEL: Record<string, string> = { action_blocked: "Blocked", rule_proposed: "Needs approval", rule_broken: "Rule broken", rule_limit: "Limit reached", kill_switch: "Automations" };

function describe(m: ReturnType<typeof useLive>["feed"][number]["msg"], find: (id: string) => Endpoint | undefined): string {
  const name = (id: string) => find(id)?.name ?? "A device";
  const value = (id: string, capability: string, v: unknown) => formatValue(find(id)?.capabilities.find((c) => c.id === capability) ?? { id: capability }, v, true);
  switch (m.type) {
    case "state": return stateSentence(name(m.endpoint_id), find(m.endpoint_id), m.values);
    case "action_settled": return `${name(m.endpoint_id)} ${capLabel(m.capability).toLowerCase()} reached ${value(m.endpoint_id, m.capability, m.observed)}`;
    case "action_settle_timeout": return `${name(m.endpoint_id)} ${capLabel(m.capability).toLowerCase()} didn't get there`;
    case "confirmation_request": return `Waiting for confirmation: ${m.summary}`;
    case "confirmation_declined": return `Declined: ${m.summary}`;
    case "confirmation_expired": return `Expired: ${m.summary}`;
    case "notification":
    case "automation_notification": return LEVEL[m.level] ? `${LEVEL[m.level]}: ${m.text}` : m.level === "info" ? m.text : `${sentence(m.level)}: ${m.text}`;
    case "async_result": return m.text;
    case "scenes_changed": return "Scenes were changed";
    case "automations_changed": return "Automations were changed";
    default: return "Something changed";
  }
}

export function Activity() {
  const { feed, endpoints } = useLive();
  // `registry_changed` only tells the app to reload the device list (live.tsx); it is not an event for people.
  const shown = feed.filter((f) => f.msg.type !== "registry_changed");
  const find = (id: string) => (endpoints ?? []).find((e) => e.endpoint_id === id);
  return (
    <section>
      <h2>Activity</h2>
      {shown.length === 0 && <div className="empty"><p><strong>Nothing yet</strong></p><p className="small">Events appear here as they arrive.</p></div>}
      <ul className="plain feed">
        {shown.map((f) => (
          <li key={f.id}><time>{when(f.at)}</time> <span>{describe(f.msg, find)}</span></li>
        ))}
      </ul>
    </section>
  );
}
