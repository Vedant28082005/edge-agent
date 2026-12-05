// Small inline icon set (stroke icons, currentColor). Decorative: always aria-hidden; the control carries the label.
import type { ReactNode } from "react";

function Svg({ children, size = 20 }: { children: ReactNode; size?: number }) {
  return (
    <svg className="icon" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      {children}
    </svg>
  );
}

export const IconDevices = () => <Svg><path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2V16h5v-.1c0-.8.4-1.5 1-2A6 6 0 0 0 12 3Z" /></Svg>;
export const IconChat = () => <Svg><path d="M21 12a8 8 0 0 1-11.7 7L4 20.5l1.5-4.6A8 8 0 1 1 21 12Z" /></Svg>;
export const IconAutomations = () => <Svg><path d="M13 2 4 14h7l-1 8 9-12h-7l1-8Z" /></Svg>;
export const IconActivity = () => <Svg><path d="M3 12h4l3-8 4 16 3-8h4" /></Svg>;
export const IconAdmin = () => <Svg><path d="M12 3 4 6v6c0 4.5 3.2 7.8 8 9 4.8-1.2 8-4.5 8-9V6l-8-3Z" /><path d="m9 12 2 2 4-4" /></Svg>;
export const IconSystem = () => <Svg><rect x="3" y="4" width="18" height="12" rx="2" /><path d="M8 20h8M12 16v4M6 10h3l1.5-3 3 6 1.5-3h3" /></Svg>;
export const IconBell = () => <Svg><path d="M6 9a6 6 0 1 1 12 0c0 5 2 6 2 6H4s2-1 2-6ZM10 19a2 2 0 0 0 4 0" /></Svg>;
export const IconSun = () => <Svg><circle cx="12" cy="12" r="4" /><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" /></Svg>;
export const IconMoon = () => <Svg><path d="M20 14.5A8 8 0 0 1 9.5 4 8 8 0 1 0 20 14.5Z" /></Svg>;
export const IconAuto = () => <Svg><circle cx="12" cy="12" r="9" /><path d="M12 3v18" /><path d="M12 3a9 9 0 0 1 0 18Z" fill="currentColor" stroke="none" /></Svg>;
export const IconLogout = () => <Svg><path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3M10 8l-4 4 4 4M6 12h10" /></Svg>;
export const IconMic = () => <Svg><rect x="9" y="3" width="6" height="11" rx="3" /><path d="M5 11a7 7 0 0 0 14 0M12 18v3" /></Svg>;
export const IconSend = () => <Svg><path d="M12 19V5M5 12l7-7 7 7" /></Svg>;
export const IconStop = () => <svg className="icon" width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true" focusable="false"><rect x="3" y="3" width="10" height="10" rx="2" /></svg>;
export const IconCopy = () => <Svg size={16}><rect x="9" y="9" width="11" height="11" rx="2" /><path d="M5 15V6a2 2 0 0 1 2-2h8" /></Svg>;
export const IconCheck = () => <Svg size={16}><path d="m5 12 5 5 9-10" /></Svg>;
export const IconChevron = () => <Svg size={16}><path d="m9 6 6 6-6 6" /></Svg>;
export const IconMore = () => <Svg><circle cx="5" cy="12" r="1" fill="currentColor" /><circle cx="12" cy="12" r="1" fill="currentColor" /><circle cx="19" cy="12" r="1" fill="currentColor" /></Svg>;
export const IconDown = () => <Svg size={16}><path d="M12 5v14M5 12l7 7 7-7" /></Svg>;

// One icon per device type.
export const IconLight = () => <Svg><path d="M9 18h6M10 21h4M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2V16h5v-.1c0-.8.4-1.5 1-2A6 6 0 0 0 12 3Z" /></Svg>;
export const IconFan = () => <Svg><circle cx="12" cy="12" r="2" /><path d="M12 10c-1-4 0-7 3-7 2 0 3 2 2 4s-3 3-5 3ZM14 12c4-1 7 0 7 3 0 2-2 3-4 2s-3-3-3-5ZM12 14c1 4 0 7-3 7-2 0-3-2-2-4s3-3 5-3ZM10 12c-4 1-7 0-7-3 0-2 2-3 4-2s3 3 3 5Z" /></Svg>;
export const IconOutlet = () => <Svg><rect x="4" y="4" width="16" height="16" rx="4" /><path d="M9 10v3M15 10v3M12 17v.5" /></Svg>;
export const IconCover = () => <Svg><path d="M3 4h18M5 4v14h14V4M5 8h14M5 12h14M12 18v3" /></Svg>;
export const IconThermostat = () => <Svg><path d="M14 14.8V5a2 2 0 0 0-4 0v9.800a4 4 0 1 0 4 0ZM12 9v7" /></Svg>;
export const IconSensor = () => <Svg><circle cx="12" cy="12" r="2.5" /><path d="M7.8 16.2a6 6 0 0 1 0-8.4M16.2 7.8a6 6 0 0 1 0 8.4M5 19a10 10 0 0 1 0-14M19 5a10 10 0 0 1 0 14" /></Svg>;
export const IconLock = () => <Svg><rect x="5" y="11" width="14" height="10" rx="2" /><path d="M8 11V8a4 4 0 0 1 8 0v3" /></Svg>;
export const IconUnlock = () => <Svg><rect x="5" y="11" width="14" height="10" rx="2" /><path d="M8 11V8a4 4 0 0 1 7.5-2" /></Svg>;
export const IconWarn = () => <Svg size={16}><path d="M12 4 2.5 20h19L12 4ZM12 10v4M12 17v.5" /></Svg>;
export const IconScene = () => <Svg size={16}><path d="M8 5v14l11-7L8 5Z" /></Svg>;
