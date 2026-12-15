import { describe, expect, it } from "vitest";

import {
  actionTone,
  barPercent,
  cell,
  formatDay,
  labelTone,
  metricLabel,
  metricsOf,
  moveText,
  periodKey,
  signed,
  sortPeriods,
  tabOf,
  toneOf,
} from "./council";

describe("tabOf", () => {
  it("defaults to the debate tab and ignores unknown values", () => {
    expect(tabOf(undefined)).toBe("debate");
    expect(tabOf("peers")).toBe("peers");
    expect(tabOf(["news", "peers"])).toBe("news");
    expect(tabOf("orders")).toBe("debate");
  });
});

describe("signs and tones", () => {
  it("adds a plus sign only to positive numbers", () => {
    expect(signed(29)).toBe("+29");
    expect(signed(-5, 2)).toBe("-5.00");
    expect(signed(0)).toBe("0");
    expect(signed(123456.789, 2)).toBe("+1,23,456.79");
  });

  it("never uses colour without an arrow", () => {
    for (const x of [-3, 4]) {
      const t = toneOf(x);
      expect(t.mark).not.toBe("");
      expect(t.cls).toMatch(/text-(up|down)/);
    }
    expect(toneOf(0).cls).toBe("text-muted");
    expect(toneOf(null).mark).toBe("");
    expect(actionTone("BUY")).toEqual({ mark: "▲", cls: "text-up" });
    expect(actionTone("AVOID")).toEqual({ mark: "▼", cls: "text-down" });
    expect(actionTone("HOLD").mark).toBe("■");
    expect(actionTone("NO CONSENSUS").cls).toBe("text-muted");
  });

  it("labels verifier results", () => {
    expect(labelTone("verified")).toMatchObject({ mark: "▲", text: "verified" });
    expect(labelTone("false")).toMatchObject({ mark: "▼", text: "false" });
    expect(labelTone("unverified").text).toBe("unverified");
    expect(labelTone(null).text).toBe("not checked");
  });
});

describe("moveText", () => {
  it("describes score moves between rounds", () => {
    expect(moveText(60, 30)).toBe("+60 → +30 (-30)");
    expect(moveText(-10, 5)).toBe("-10 → +5 (+15)");
    expect(moveText(30, 30)).toBe("+30 kept");
    expect(moveText(null, -20)).toBe("-20");
    expect(moveText(10, null)).toBe("+10 kept (invalid reply)");
    expect(moveText(null, null)).toBe("no valid output");
  });

  it("caps bars at the scale", () => {
    expect(barPercent(-35)).toBe(35);
    expect(barPercent(null)).toBe(0);
    expect(barPercent(140)).toBe(100);
  });
});

describe("pack tables", () => {
  it("orders fiscal periods", () => {
    expect(periodKey("FY26")).toBeGreaterThan(periodKey("Q4FY26"));
    expect(periodKey("Q1FY27")).toBeGreaterThan(periodKey("FY26"));
    expect(sortPeriods(["Q1FY27", "FY26", "Q3FY25", "Q4FY26", "FY25"])).toEqual([
      "Q3FY25",
      "FY25",
      "Q4FY26",
      "FY26",
      "Q1FY27",
    ]);
    expect(sortPeriods(["b", "a"])).toEqual(["a", "b"]);
  });

  it("labels metrics with their units", () => {
    expect(metricLabel("pat_margin_pct")).toBe("PAT margin (%)");
    expect(metricLabel("revenue_cr")).toBe("Revenue (₹ cr)");
    expect(metricLabel("close_rs")).toBe("Close (₹)");
    expect(metricLabel("ttm_ebitda_margin_pct")).toBe("TTM EBITDA margin (%)");
    expect(metricLabel("pe_ttm")).toBe("PE TTM");
  });

  it("formats cells with Indian grouping", () => {
    expect(cell(74409.36)).toBe("74,409.36");
    expect(cell(1234567)).toBe("12,34,567");
    expect(cell(null)).toBe("—");
    expect(cell(Number.NaN)).toBe("—");
    expect(cell(true)).toBe("yes");
    expect(cell("FY26")).toBe("FY26");
    expect(cell({ a: 1 })).toBe('{"a":1}');
  });

  it("collects metrics across periods in first-seen order", () => {
    expect(metricsOf({ FY25: { a: 1, b: 2 }, FY26: { b: 3, c: 4 } })).toEqual(["a", "b", "c"]);
  });

  it("formats dates the Indian way", () => {
    expect(formatDay("2026-11-18")).toBe("18-Nov-2026");
    expect(formatDay("soon")).toBe("soon");
  });
});
