// System / dark / light. "system" leaves the document alone so prefers-color-scheme decides. The choice is kept in
// localStorage when there is one; without storage it lasts for the page.
import { useEffect, useState } from "react";

export type Theme = "system" | "dark" | "light";
const KEY = "edge.theme";

function stored(): Theme {
  try {
    const v = localStorage.getItem(KEY);
    return v === "dark" || v === "light" ? v : "system";
  } catch { return "system"; }
}

export function useTheme() {
  const [theme, setTheme] = useState<Theme>(stored);
  useEffect(() => {
    const root = document.documentElement;
    if (theme === "system") root.removeAttribute("data-theme"); else root.setAttribute("data-theme", theme);
    try { if (theme === "system") localStorage.removeItem(KEY); else localStorage.setItem(KEY, theme); } catch { /* storage unavailable */ }
  }, [theme]);
  return [theme, () => setTheme((t) => (t === "system" ? "dark" : t === "dark" ? "light" : "system"))] as const;
}
