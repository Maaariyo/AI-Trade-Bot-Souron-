import { describe, expect, it } from "vitest";

import {
  agentLabel,
  analogText,
  arrowed,
  barFill,
  coef,
  costText,
  pageHref,
  pct,
  share,
  signTone,
  tText,
  variantLabel,
} from "./track";

describe("track-record formatting", () => {
  it("shows signed percentages with arrows, so colour is never the only signal", () => {
    expect(pct(0.0123)).toBe("▲ +1.23%");
    expect(pct(-0.005)).toBe("▼ -0.50%");
    expect(pct(0)).toBe("0.00%");
    expect(pct(0.00001)).toBe("0.00%");
    expect(pct(null)).toBe("—");
    expect(pct(Number.NaN)).toBe("—");
  });

  it("formats shares, coefficients and t-statistics", () => {
    expect(share(0.625)).toBe("63%");
    expect(share(undefined)).toBe("—");
    expect(coef(0.08123)).toBe("+0.081");
    expect(coef(-0.2)).toBe("-0.200");
    expect(coef(null)).toBe("—");
    expect(tText({ n: 5, mean: 0.1, se: 0.05, t: 2.004, lag: 0 })).toBe(
      "t = 2.00",
    );
    expect(tText({ n: 1, mean: 0.1, se: null, t: null, lag: 0 })).toBe("t n/a");
    expect(tText(null)).toBe("t n/a");
  });

  it("classifies signs and fills the 24-date meter", () => {
    expect(signTone(0.1)).toBe("up");
    expect(signTone(-0.1)).toBe("down");
    expect(signTone(0)).toBe("muted");
    expect(barFill(6, 24)).toBe(25);
    expect(barFill(30, 24)).toBe(100);
    expect(barFill(1, 0)).toBe(0);
  });

  it("names agents, variants and costs in plain words", () => {
    expect(agentLabel("deep_reasoner")).toBe("Deep Reasoner");
    expect(agentLabel("risk_on")).toBe("risk_on");
    expect(variantLabel("drop_management_governance")).toBe(
      "Drop Management & Governance",
    );
    expect(variantLabel("council_off")).toBe("Council off (factor S only)");
    expect(variantLabel("round1")).toBe("Round 1 only (no debate)");
    expect(variantLabel("advocates_vote")).toBe("Advocates voting");
    expect(variantLabel("council")).toBe("Full council (post-debate C)");
    expect(variantLabel("other")).toBe("other");
    expect(
      costText({ brokerage_pct: 0, stt_pct: 0.1, slippage_pct: 0.2 }),
    ).toBe("brokerage 0% + STT 0.1% + slippage 0.2% per side");
    expect(costText(null)).toBe("—");
  });

  it("keeps filters when paging", () => {
    expect(pageHref({}, 0)).toBe("/track-record#observations");
    expect(pageHref({ date: "2026-11-02", action: "BUY" }, 50)).toBe(
      "/track-record?date=2026-11-02&action=BUY&offset=50#observations",
    );
  });
});

describe("the verdict card's analog", () => {
  const dist = (n: number, median: number) => ({
    n,
    mean: median,
    median,
    p25: median - 0.03,
    p75: median + 0.04,
    share_positive: 0.6,
  });

  it("states the decile, the 6-month median and IQR, and the caveats", () => {
    const got = analogText({
      status: "ok",
      screen_as_of: "2026-11-18",
      decile: 9,
      rank: 40,
      ranked: 400,
      horizons: { "3m": dist(120, 0.01), "6m": dist(100, 0.021) },
      backtest: {
        id: 1,
        first_date: "2021-12-01",
        last_date: "2026-11-02",
        dates: 60,
        survivorship_bias: true,
        benchmark_approximate: false,
      },
    });
    expect(got.line).toBe(
      "decile 9 · 6M excess median ▲ +2.1% (IQR -0.9% to +6.1%)",
    );
    expect(got.note).toBe(
      "3M median +1.0% · 100 stock-months, backtest 2021-12-01 to 2026-11-02 · survivorship bias",
    );
  });

  it("says why there is no analog", () => {
    expect(analogText(null).line).toBe("unavailable");
    expect(analogText({ status: "no_backtest" }).line).toBe(
      "no factor backtest yet",
    );
    expect(
      analogText({ status: "not_ranked", screen_as_of: "2026-11-18" }).line,
    ).toBe("not ranked on the 2026-11-18 screen");
    expect(analogText({ status: "not_ranked" }).line).toBe("no screen yet");
    const empty = analogText({
      status: "ok",
      screen_as_of: "2026-11-18",
      decile: 3,
      rank: 300,
      ranked: 400,
      horizons: { "3m": dist(0, 0), "6m": dist(0, 0) },
      backtest: {
        id: 1,
        first_date: null,
        last_date: null,
        dates: 2,
        survivorship_bias: false,
        benchmark_approximate: true,
      },
    });
    expect(empty.line).toBe("decile 3 · no finished 6-month windows yet");
    expect(empty.note).toBe("0 stock-months, backtest ? to ? · approx. TRI");
  });
});

describe("arrowed numbers", () => {
  it("puts an arrow on every coloured value", () => {
    expect(arrowed(0.0812)).toBe("▲ +0.081");
    expect(arrowed(-12.4, 0)).toBe("▼ -12");
    expect(arrowed(0.0001)).toBe("0.000");
    expect(arrowed(null)).toBe("—");
  });
});
