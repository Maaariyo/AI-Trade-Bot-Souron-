// Types and display helpers for /track-record (Phase 7). The worker computes every number
// (services/backtest); these helpers only format and classify.

export type TStat = {
  n: number;
  mean: number | null;
  se: number | null;
  t: number | null;
  lag: number;
};

export type IcRow = {
  scored: number;
  ic_c: number | null;
  ic_s: number | null;
  diff: number | null;
  counted: boolean;
};

export type BasketRow = {
  eval_date: string;
  council: number | null;
  council_n: number;
  top: number | null;
  top_n: number;
  tri: number | null;
};

export type PerDate = {
  eval_date: string;
  names: number;
  "1m": IcRow;
  "3m": IcRow;
  baskets: BasketRow | null;
};

export type BandCell = {
  n: number;
  hit_rate: number | null;
  share_beating_tri: number | null;
  mean_excess: number | null;
  median_excess: number | null;
};

export type Bin = {
  lo: number;
  hi: number;
  n: number;
  mean_forecast: number | null;
  hit_rate: number | null;
};

export type Fit = { a: number; b: number; n: number; converged: boolean };

export type CalibrationRow = {
  n: number;
  hit_rate: number | null;
  mean_confidence: number | null;
  fit: Fit | null;
  needs: number;
};

export type Ablation = {
  variant: string;
  dates: number;
  mean_ic: number | null;
  mean_ic_council: number | null;
  diff: TStat | null;
  reading: string | null;
};

export type Report = {
  date_count: {
    counted: number;
    bar: number;
    interim_at: number;
    stage: "collecting" | "interim" | "decision";
    reading: string;
    pending: number;
  };
  primary: Record<
    "1m" | "3m",
    {
      dates: number;
      mean_ic_c: number | null;
      mean_ic_s: number | null;
      diff: TStat;
    }
  >;
  per_date: PerDate[];
  baskets: {
    dates: number;
    dates_without_council_basket: number;
    mean: { council: number | null; top: number | null; tri: number | null };
    cumulative: { council: number; top: number; tri: number };
    council_minus_tri: TStat;
    council_minus_top: TStat;
    top_n: number;
  };
  bands: ({ action: string } & Record<"1m" | "3m", BandCell>)[];
  brier: {
    n: number;
    brier: number | null;
    base_rate: number | null;
    reference: number | null;
    bins: Bin[];
  };
  calibration: {
    pooled: CalibrationRow & { bins: Bin[] };
    per_agent: Record<string, CalibrationRow>;
    min_per_agent: number;
  };
  ablations: Ablation[];
  observations: number;
  first_date: string | null;
  last_date: string | null;
  benchmark_approximate: boolean;
  costs: { brokerage_pct: number; stt_pct: number; slippage_pct: number };
};

export type RunMeta = {
  id: number;
  started_at: string;
  finished_at: string | null;
  status: string;
  error: string | null;
};

export type TrackRecord = {
  run: RunMeta | null;
  as_of: string | null;
  params: Record<string, unknown> | null;
  report: Report | null;
  last_failure: RunMeta | null;
  disclaimer: string;
};

export type Observation = {
  eval_date: string;
  isin: string;
  name: string | null;
  nse_symbol: string | null;
  verdict_id: number;
  council_run_id: number;
  verdict_as_of: string;
  action: string;
  conviction: number;
  confidence: number | null;
  composite: number | null;
  ret_1m: number | null;
  excess_1m: number | null;
  exit_1m: string | null;
  ret_3m: number | null;
  excess_3m: number | null;
  exit_3m: string | null;
};

export type ObservationPage = {
  run_id: number | null;
  total: number;
  items: Observation[];
  eval_dates: string[];
};

export type Dist = {
  n: number;
  mean: number | null;
  median: number | null;
  p25: number | null;
  p75: number | null;
  share_positive: number | null;
};

export type DecileRow = {
  decile: number;
  n: number;
  mean_return: number | null;
  mean_excess: number | null;
  median_excess: number | null;
  share_beating_tri: number | null;
};

export type Backtest = {
  run: RunMeta | null;
  first_date: string | null;
  last_date: string | null;
  dates: number;
  observations: number;
  profile: string | null;
  costs: {
    brokerage_pct: number;
    stt_pct: number;
    slippage_pct: number;
  } | null;
  benchmark_approximate: boolean | null;
  survivorship_bias: boolean | null;
  delisted_ranked: number;
  status_history_from: string | null;
  summary: {
    deciles: Record<"1m" | "3m" | "6m", DecileRow[]>;
    per_date: {
      eval_date: string;
      ranked: number;
      top_return: number | null;
      bottom_return: number | null;
      spread: number | null;
    }[];
    spread: TStat;
    rolling: {
      months: number;
      windows: number;
      top_beat_bottom: number;
      share: number | null;
      pass_share: number;
      passed: boolean;
    };
    analog: Record<string, Record<"3m" | "6m", Dist>>;
  } | null;
  last_failure: RunMeta | null;
};

export type Analog =
  | { status: "no_backtest" }
  | {
      status: "not_ranked";
      screen_as_of?: string;
      decile?: null;
      ranked?: number;
    }
  | {
      status: "ok";
      screen_as_of: string;
      decile: number;
      rank: number;
      ranked: number;
      horizons: Record<"3m" | "6m", Dist>;
      backtest: {
        id: number;
        first_date: string | null;
        last_date: string | null;
        dates: number;
        survivorship_bias: boolean;
        benchmark_approximate: boolean | null;
      };
    };

const DASH = "—";

/** A fraction as a signed percentage with its arrow: "▲ +1.23%", "▼ -0.50%". */
export function pct(x: number | null | undefined, digits = 2): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return DASH;
  const v = (x * 100).toFixed(digits);
  if (Number(v) === 0) return `${(0).toFixed(digits)}%`;
  return x > 0 ? `▲ +${v}%` : `▼ ${v}%`;
}

/** A share (0..1) as a plain percentage: "62%". */
export function share(x: number | null | undefined): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return DASH;
  return `${Math.round(x * 100)}%`;
}

/** An IC or other signed coefficient: "+0.081". */
export function coef(x: number | null | undefined, digits = 3): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return DASH;
  const v = x.toFixed(digits);
  return x > 0 ? `+${v}` : v;
}

/** "t = 2.14" or "t n/a" when there are too few dates or no spread. */
export function tText(t: TStat | null | undefined): string {
  if (!t || t.t === null) return "t n/a";
  return `t = ${t.t.toFixed(2)}`;
}

/** Tone for a signed number: positive "up", negative "down". */
export function signTone(
  x: number | null | undefined,
): "up" | "down" | "muted" {
  if (x === null || x === undefined || !Number.isFinite(x) || x === 0)
    return "muted";
  return x > 0 ? "up" : "down";
}

/** The progress meter's fill, 0..100. */
export function barFill(counted: number, bar: number): number {
  if (bar <= 0) return 0;
  return Math.max(0, Math.min(100, (counted / bar) * 100));
}

export const STAGE_LABEL: Record<Report["date_count"]["stage"], string> = {
  collecting: "Collecting",
  interim: "Interim read (directional only)",
  decision: "Decision",
};

const AGENT_LABEL: Record<string, string> = {
  deep_reasoner: "Deep Reasoner",
  news_catalyst: "News & Catalyst",
  company_peers: "Company & Peers",
  industry_macro: "Industry & Macro",
  management_governance: "Management & Governance",
};

export function agentLabel(id: string): string {
  return AGENT_LABEL[id] ?? id;
}

/** Plain words for an ablation variant. */
export function variantLabel(v: string): string {
  if (v === "council") return "Full council (post-debate C)";
  if (v === "council_off") return "Council off (factor S only)";
  if (v === "advocates_vote") return "Advocates voting";
  if (v === "round1") return "Round 1 only (no debate)";
  if (v.startsWith("drop_")) return `Drop ${agentLabel(v.slice(5))}`;
  return v;
}

/** "brokerage 0% + STT 0.1% + slippage 0.2% per side". */
export function costText(
  c: { brokerage_pct: number; stt_pct: number; slippage_pct: number } | null,
): string {
  if (!c) return DASH;
  return `brokerage ${c.brokerage_pct}% + STT ${c.stt_pct}% + slippage ${c.slippage_pct}% per side`;
}

/** Page through observations: the query string for a page offset, keeping filters. */
export function pageHref(
  params: { date?: string; action?: string },
  offset: number,
): string {
  const q = new URLSearchParams();
  if (params.date) q.set("date", params.date);
  if (params.action) q.set("action", params.action);
  if (offset > 0) q.set("offset", String(offset));
  const s = q.toString();
  return s ? `/track-record?${s}#observations` : "/track-record#observations";
}

/** A percentage without its arrow, for ranges: "-3.4%", "+5.6%". */
function plain(x: number | null, digits = 1): string {
  if (x === null || !Number.isFinite(x)) return DASH;
  const v = (x * 100).toFixed(digits);
  return x > 0 ? `+${v}%` : `${v}%`;
}

/** The verdict card's analog line, and a note on where it comes from. */
export function analogText(a: Analog | null): {
  line: string;
  note: string | null;
} {
  if (a === null) return { line: "unavailable", note: null };
  if (a.status === "no_backtest") {
    return {
      line: "no factor backtest yet",
      note: "make backtest, or wait for Saturday's run",
    };
  }
  if (a.status === "not_ranked") {
    return {
      line: a.screen_as_of
        ? `not ranked on the ${a.screen_as_of} screen`
        : "no screen yet",
      note: null,
    };
  }
  const h = a.horizons["6m"];
  const three = a.horizons["3m"];
  const line =
    h.n > 0
      ? `decile ${a.decile} · 6M excess median ${pct(h.median, 1)} (IQR ${plain(h.p25)} to ${plain(h.p75)})`
      : `decile ${a.decile} · no finished 6-month windows yet`;
  const parts = [
    three.n > 0 ? `3M median ${plain(three.median)}` : null,
    `${h.n} stock-months, backtest ${a.backtest.first_date ?? "?"} to ${a.backtest.last_date ?? "?"}`,
    a.backtest.survivorship_bias ? "survivorship bias" : null,
    a.backtest.benchmark_approximate ? "approx. TRI" : null,
  ].filter(Boolean);
  return { line, note: parts.join(" · ") };
}

/** A signed number with its arrow, for coloured cells: "▲ +0.081", "▼ -12", "0.000". */
export function arrowed(x: number | null | undefined, digits = 3): string {
  if (x === null || x === undefined || !Number.isFinite(x)) return DASH;
  const v = x.toFixed(digits);
  if (Number(v) === 0) return (0).toFixed(digits);
  return x > 0 ? `▲ +${v}` : `▼ ${v}`;
}
