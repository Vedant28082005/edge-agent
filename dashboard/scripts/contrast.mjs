// WCAG contrast of every colour pair the stylesheet uses, in both themes, read from src/tokens.css.
// `node scripts/contrast.mjs` prints the report; src/__tests__/contrast.test.ts fails the build on any pair below AA.
import { readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";

const css = readFileSync(fileURLToPath(new URL("../src/tokens.css", import.meta.url)), "utf8").replace(/\r\n/g, "\n");
const vars = (body) => Object.fromEntries([...body.matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6});/g)].map((m) => [m[1], m[2]]));
const blockAfter = (start) => { const i = css.indexOf(start); return vars(css.slice(i, css.indexOf("color-scheme", i))); };

export const themes = {
  dark: blockAfter(':root,\n[data-theme="dark"] {'),
  light: blockAfter('\n[data-theme="light"] {'),
};
export const systemLight = blockAfter(':root:not([data-theme="dark"]) {');

// [foreground, background]. Text needs 4.5:1, control outlines, icons and focus rings 3:1 (WCAG 1.4.3 and 1.4.11).
const TEXT = [
  ["ink", "bg"], ["ink", "surface"], ["ink", "surface-2"], ["ink", "on-soft"], ["ink", "warn-soft"], ["ink", "risk-soft"], ["ink", "info-soft"],
  ["ink-2", "bg"], ["ink-2", "surface"], ["ink-2", "surface-2"], ["ink-2", "on-soft"], ["ink-2", "risk-soft"],
  ["ink-3", "bg"], ["ink-3", "surface"], ["ink-3", "surface-2"],
  ["on-accent", "accent"], ["on-ink", "on"], ["on-risk", "risk-fill"],
  ["warn", "bg"], ["warn", "surface"], ["warn", "warn-soft"], ["warn", "on-soft"],
  ["risk", "bg"], ["risk", "surface"], ["risk", "risk-soft"],
  ["ok", "surface"], ["ok", "ok-soft"], ["info", "surface"], ["info", "info-soft"], ["info", "bg"],
];
const UI = [
  ["control-line", "bg"], ["control-line", "surface"], ["control-line", "on-soft"],
  ["on", "surface"], ["on", "on-soft"], ["on", "bg"], // switch track, slider fill, icons, card edge when on
  ["ink-2", "surface-3"], // switch knob on the off track
  ["on-ink", "on"], // switch knob on the on track
  ["focus", "bg"], ["focus", "surface"], ["focus", "surface-2"], ["ok", "bg"],
];

const lum = (hex) => {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
export const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

export function report() {
  const out = [];
  for (const [theme, t] of Object.entries(themes)) {
    for (const [list, need, kind] of [[TEXT, 4.5, "text"], [UI, 3, "control"]]) {
      for (const [fg, bg] of list) {
        if (!t[fg] || !t[bg]) throw new Error(`${theme}: unknown token ${fg} or ${bg}`);
        out.push({ theme, kind, fg, bg, need, ratio: ratio(t[fg], t[bg]) });
      }
    }
  }
  return out;
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? "").href) {
  const rows = report();
  console.log("| Foreground on background | Kind | Needs | Dark | Light |\n|---|---|---|---|---|");
  for (const r of rows.filter((x) => x.theme === "dark")) {
    const l = rows.find((x) => x.theme === "light" && x.fg === r.fg && x.bg === r.bg && x.kind === r.kind);
    console.log(`| ${r.fg} on ${r.bg} | ${r.kind} | ${r.need} | ${r.ratio.toFixed(2)} | ${l.ratio.toFixed(2)} |`);
  }
  const bad = rows.filter((r) => r.ratio < r.need);
  console.log(`\n${rows.length} checks, ${bad.length} below AA.`);
  for (const r of bad) console.log(`  FAIL ${r.theme} ${r.fg} on ${r.bg}: ${r.ratio.toFixed(2)} < ${r.need}`);
  process.exitCode = bad.length ? 1 : 0;
}
