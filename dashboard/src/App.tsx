import { useEffect, useState, useSyncExternalStore } from "react";
import { logout, refreshSession, session } from "./api/client";
import { PendingConfirmations } from "./Confirmation";
import { LiveProvider, useLive } from "./live";
import { useTheme, type Theme } from "./theme";
import { NotificationBell } from "./Notifications";
import { Activity } from "./views/Activity";
import { Admin } from "./views/Admin";
import { Automations } from "./views/Automations";
import { Login, Setup } from "./views/Auth";
import { IconActivity, IconAdmin, IconAuto, IconAutomations, IconChat, IconDevices, IconLogout, IconMoon, IconSun, IconSystem } from "./icons";
import { ToastProvider } from "./toast";
import { Chat } from "./views/Chat";
import { System, SystemBanner, SystemProvider } from "./views/System";
import { Devices } from "./views/Devices";

type Tab = "devices" | "chat" | "automations" | "activity" | "admin" | "system";

const NAV: Record<Tab, { label: string; icon: () => React.JSX.Element }> = {
  devices: { label: "Devices", icon: IconDevices },
  chat: { label: "Chat", icon: IconChat },
  automations: { label: "Automations", icon: IconAutomations },
  activity: { label: "Activity", icon: IconActivity },
  admin: { label: "Admin", icon: IconAdmin },
  system: { label: "System", icon: IconSystem },
};
const TITLES: Record<Tab, string> = { devices: "Devices", chat: "Chat", automations: "Automations", activity: "Activity", admin: "Admin", system: "System" };

// Silent while the live connection works. It only speaks when it is lost.
function ConnectionIndicator() {
  const { ws } = useLive();
  if (ws !== "reconnecting" && ws !== "closed") return null;
  return <p className="connection" role="status"><span className="dot" aria-hidden="true" />Reconnecting... <span className="muted">Showing the last known state.</span></p>;
}

const THEME_ICON = { dark: IconMoon, light: IconSun, system: IconAuto };

function Shell({ theme, cycle }: { theme: Theme; cycle: () => void }) {
  const [tab, setTab] = useState<Tab>("devices");
  const canAutomate = session.role !== "guest"; // guests get 403 on every automation route: no tab, no bell
  const isAdmin = session.role === "admin"; // cosmetic only: the API enforces roles and we render only what it returns
  useEffect(() => { document.title = `${TITLES[tab]} · Edge Home`; }, [tab]);
  const ThemeIcon = THEME_ICON[theme];
  return (
    <SystemProvider enabled={isAdmin}>
    <div className="shell">
      <aside className="side">
        <strong className="brand">Home</strong>
        <nav aria-label="Main">
          {(["devices", "chat", ...(canAutomate ? ["automations"] : []), "activity", ...(isAdmin ? ["admin", "system"] : [])] as Tab[]).map((t) => {
            const Icon = NAV[t].icon;
            return (
              <button key={t} aria-current={tab === t} onClick={() => setTab(t)}><Icon /><span>{NAV[t].label}</span></button>
            );
          })}
        </nav>
        <div className="side-actions">
          {canAutomate && <NotificationBell />}
          <button className="ghost icon-btn" onClick={cycle} aria-label={`Theme: ${theme}`} title={`Theme: ${theme}`}><ThemeIcon /></button>
          <button className="ghost icon-btn" onClick={logout} aria-label="Log out" title="Log out"><IconLogout /></button>
        </div>
      </aside>
      <PendingConfirmations />
      <main className={`content${tab === "chat" ? " is-chat" : ""}`}>
        <ConnectionIndicator />
        {isAdmin && <SystemBanner />}
        {tab === "devices" && <Devices />}
        {tab === "chat" && <Chat />}
        {tab === "automations" && canAutomate && <Automations />}
        {tab === "activity" && <Activity />}
        {tab === "admin" && isAdmin && <Admin />}
        {tab === "system" && isAdmin && <System />}
      </main>
    </div>
    </SystemProvider>
  );
}

export default function App() {
  const [theme, cycle] = useTheme(); // here so the sign-in pages follow the choice too
  const authed = useSyncExternalStore(session.subscribe, () => session.authed);
  const [booting, setBooting] = useState(session.hasRefresh());
  const [setup, setSetup] = useState(false);

  useEffect(() => {
    if (!booting) return;
    void refreshSession().finally(() => setBooting(false));
  }, [booting]);

  if (booting) return <p className="muted center">Loading…</p>;
  if (!authed) return setup ? <Setup onBack={() => setSetup(false)} /> : <Login onSetup={() => setSetup(true)} />;
  return <LiveProvider onClosed={() => { /* socket gave up: session is gone, state flips via session.subscribe */ }}><ToastProvider><Shell theme={theme} cycle={cycle} /></ToastProvider></LiveProvider>;
}
