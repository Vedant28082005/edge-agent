import { actionText, boolWord, capLabel, coverPosition, fanSpeed, formatValue, roomLabel, roomSummary, ruleValue, stateSentence, when } from "../format";
import { door, lamp, thermo } from "../test/fixtures";
import type { ActionLogEntry } from "../api/types";

describe("formatters", () => {
  it("sentence case for rooms, keeping all-capital words", () => {
    expect(roomLabel("Living Room")).toBe("Living room");
    expect(roomLabel("living room")).toBe("Living room");
    expect(roomLabel("TV Room")).toBe("TV room");
    expect(roomLabel("master_bedroom")).toBe("Master bedroom");
  });

  it("temperature is whole degrees, humidity and percentages have no space", () => {
    expect(formatValue({ id: "temperature", unit: "C" }, 26.74)).toBe("27°");
    expect(formatValue({ id: "target", unit: "C" }, 22)).toBe("22°");
    expect(formatValue({ id: "humidity", unit: "%" }, 58.25)).toBe("58% humidity");
    expect(formatValue({ id: "humidity", unit: "%" }, 58.25, true)).toBe("58%");
    expect(formatValue({ id: "brightness", unit: "%" }, 50)).toBe("50%");
    expect(formatValue({ id: "illuminance", unit: "lux" }, 123.456)).toBe("123.5 lux");
    expect(formatValue({ id: "temperature" }, null)).toBe("—");
  });

  it("values inside a rule use the same words, without rounding a threshold away", () => {
    expect(ruleValue({ id: "temperature", unit: "C" }, 21.5, true)).toBe("21.5°");
    expect(ruleValue({ id: "humidity", unit: "%" }, 60, true)).toBe("60%");
    expect(ruleValue({ id: "position", min: 0, max: 100 }, 50, true)).toBe("50%");
    expect(ruleValue({ id: "position", min: 0, max: 100 }, 0)).toBe("closed");
    expect(ruleValue({ id: "power" }, true)).toBe("on");
  });

  it("fan speed words come from the range", () => {
    expect([1, 2, 3].map((v) => fanSpeed(v, { min: 1, max: 3 }))).toEqual(["Low", "Medium", "High"]);
    expect([0, 1, 3].map((v) => fanSpeed(v, { min: 0, max: 3 }))).toEqual(["Off", "Low", "High"]);
    expect(fanSpeed(2, { min: 1, max: 5 })).toBe("Speed 2 of 5");
    expect([10, 50, 100].map((v) => fanSpeed(v, { min: 0, max: 100 }))).toEqual(["Low", "Medium", "High"]);
    expect(fanSpeed(4, {})).toBe("Speed 4");
  });

  it("cover positions", () => {
    expect([0, 40, 100].map((v) => coverPosition(v, { min: 0, max: 100 }))).toEqual(["Closed", "Open 40%", "Open"]);
  });

  it("booleans per capability", () => {
    expect([boolWord("power", true), boolWord("power", false)]).toEqual(["On", "Off"]);
    expect([boolWord("motion", true), boolWord("motion", false)]).toEqual(["Detected", "Clear"]);
    expect(formatValue({ id: "mode" }, "heat")).toBe("Heat");
    expect(capLabel("color_temp")).toBe("Colour temperature");
  });

  it("local time, relative day", () => {
    const now = new Date(2026, 11, 5, 12, 0).getTime();
    expect(when(new Date(2026, 11, 5, 1, 48).getTime(), now)).toBe("Today, 01:48");
    expect(when(new Date(2026, 11, 4, 23, 10).getTime(), now)).toBe("Yesterday, 23:10");
    expect(when(new Date(2026, 10, 3, 14, 2).getTime(), now)).toMatch(/^3 Nov, 14:02$/);
    expect(when(new Date(2025, 0, 3, 14, 2).getTime(), now)).toMatch(/^3 Jan 2025, 14:02$/);
  });

  it("room summaries say All off, and mention anything not responding", () => {
    const off = { ...lamp, state: { power: false } };
    expect(roomSummary([off, { ...off, endpoint_id: "ep_00000010" }])).toBe("All off");
    expect(roomSummary([off, { ...off, state: { power: true } }])).toBe("1 on · 1 off");
    expect(roomSummary([{ ...off, online: false }, off])).toBe("All off · 1 not responding");
    expect(roomSummary([thermo])).toBe("1 device");
  });

  const entry = (over: Partial<ActionLogEntry>): ActionLogEntry => ({
    id: 1, ts: 1, user_id: "u1", source: "direct", kind: "set_state", endpoint_id: lamp.endpoint_id, capability: "power", value: false, status: "done", ...over,
  });

  it("activity rows read as sentences", () => {
    expect(actionText(entry({}), lamp)).toBe("Ceiling light turned off");
    expect(actionText(entry({ capability: "brightness", value: 40 }), lamp)).toBe("Ceiling light set to 40%");
    const fan = { ...lamp, name: "Bedroom fan", capabilities: [{ id: "speed", kind: "actuator" as const, type: "int" as const, min: 1, max: 3 }] };
    expect(actionText(entry({ capability: "speed", value: 1 }), fan)).toBe("Bedroom fan set to low");
    expect(actionText(entry({ capability: "lock", value: "unlocked" }), door)).toBe("Front door unlocked");
    expect(actionText(entry({ status: "failed" }), lamp)).toBe("Ceiling light: turn off");
    expect(actionText(entry({ capability: "lock", value: "unlocked", status: "denied" }), door)).toBe("Front door: unlock");
    expect(actionText(entry({ kind: "run_scene", scene_id: "sc_1", capability: null, value: null }), undefined, "Movie night")).toBe("Ran scene Movie night");
    expect(actionText(entry({}), undefined)).toBe("A removed device turned off");
  });

  it("live state changes read as sentences", () => {
    expect(stateSentence("Ceiling light", lamp, { power: true, brightness: 50 })).toBe("Ceiling light turned on, brightness 50%");
    expect(stateSentence("Hall sensor", thermo, { temperature: 21.55 })).toBe("Hall sensor temperature 22°");
  });
});
