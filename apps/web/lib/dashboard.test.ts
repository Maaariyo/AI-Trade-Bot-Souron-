import { describe, expect, it } from "vitest";

import {
  HEAT_DOWN,
  HEAT_NEUTRAL,
  HEAT_UP,
  type WatchChange,
  changeText,
  heatFill,
  heatStep,
  level,
  sectorName,
} from "./dashboard";

describe("sector heatmap", () => {
  it("bins a day's move into three steps each way", () => {
    expect(heatStep(0.001)).toBe(0); // 0.1%: flat
    expect(heatStep(0.0025)).toBe(1);
    expect(heatStep(0.012)).toBe(2);
    expect(heatStep(0.02)).toBe(3);
    expect(heatStep(-0.005)).toBe(-1);
    expect(heatStep(-0.15)).toBe(-3);
    expect(heatStep(null)).toBe(0);
    expect(heatStep(Number.NaN)).toBe(0);
  });

  it("maps steps to the diverging fills, gray at the midpoint", () => {
    expect(heatFill(0)).toBe(HEAT_NEUTRAL);
    expect(heatFill(1)).toBe(HEAT_UP[0]);
    expect(heatFill(3)).toBe(HEAT_UP[2]);
    expect(heatFill(-2)).toBe(HEAT_DOWN[1]);
    expect(heatFill(9)).toBe(HEAT_UP[2]);
  });

  it("names sectors and formats levels", () => {
    expect(sectorName("NIFTY PVT BANK")).toBe("Pvt Bank");
    expect(sectorName("NIFTY IT")).toBe("IT");
    expect(sectorName("NIFTY PSU BANK")).toBe("PSU Bank");
    expect(sectorName("NIFTY FIN SERVICE")).toBe("Fin Service");
    expect(level(24512.345)).toBe("24,512.35");
    expect(level(123456.7)).toBe("1,23,456.70");
    expect(level(null)).toBe("—");
  });
});

describe("watchlist changes", () => {
  const base: WatchChange = {
    isin: "INE000X01010",
    name: "X",
    nse_symbol: "X",
    action: "REDUCE",
    conviction: -20,
    as_of: "2026-11-18",
    run_id: 1,
    previous_action: "BUY",
    previous_conviction: 50,
    previous_as_of: "2026-11-17",
    changed: true,
    flip: true,
    conviction_change: -70,
  };

  it("says what changed", () => {
    expect(changeText(base)).toBe("BUY → REDUCE");
    expect(changeText({ ...base, changed: false, action: "BUY" })).toBe("BUY (unchanged)");
    expect(changeText({ ...base, previous_action: null })).toBe("REDUCE (first verdict)");
    expect(changeText({ ...base, action: null })).toBe("no verdict yet");
  });
});
