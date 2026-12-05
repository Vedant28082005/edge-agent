// @vitest-environment node
// @ts-expect-error plain script, no types
import { report, systemLight, themes } from "../../scripts/contrast.mjs";

type Row = { theme: string; fg: string; bg: string; need: number; ratio: number };

describe("theme tokens", () => {
  it("meet WCAG AA for text and controls in both themes", () => {
    const rows = report() as Row[];
    expect(rows.length).toBeGreaterThan(80);
    expect(rows.filter((r) => r.ratio < r.need).map((r) => `${r.theme} ${r.fg}/${r.bg} ${r.ratio.toFixed(2)}`)).toEqual([]);
  });

  it("use the same light colours whether light comes from the system or the toggle", () => {
    expect(systemLight).toEqual(themes.light);
    expect(Object.keys(themes.light).sort()).toEqual(Object.keys(themes.dark).sort());
  });
});
