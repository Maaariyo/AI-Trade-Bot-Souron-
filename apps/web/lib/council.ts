// The Stock Council page's data (GET /council/{isin}/latest) and its display helpers.
// The verdict numbers are computed in services/council/aggregate.py; nothing here
// recomputes them, it only formats.

import { formatIndianNumber } from "./format";

export type Evidence = {
  kind: "data" | "calc" | "url";
  ref: string;
  value: unknown;
  found: boolean;
};

export type Point = {
  idx: number;
  claim: string;
  direction: string;
  evidence: Evidence[];
  label: string | null;
  label_reason: string;
  labelled_by: string | null;
};

export type Rebuttal = {
  round: number;
  by: string;
  idx: number;
  shown_as: string;
  target_agent: string | null;
  target_point: number;
  target_claim: string | null;
  target_label: string | null;
  rebuttal: string;
  evidence: Evidence[];
  label: string | null;
  label_reason: string;
};

export type AgentRound = {
  round: number;
  status: string;
  attempts: number;
  errors: string[];
  score: number | null;
  stance: string | null;
  confidence: number | null;
  horizon_months: number | null;
  thesis: string | null;
  key_points: Point[];
  risks: string[];
  would_change_my_mind: string[];
  data_gaps: string[];
  scenarios: { name: string; probability: number; thesis: string }[] | null;
  rebuttals: Rebuttal[];
  score_change_reason: string | null;
  model_requested: string;
  models_served: string[];
  prompt_sha256: string;
  cost_usd: number;
};

export type Agent = {
  agent_id: string;
  name: string;
  role: "analyst" | "advocate";
  weight: number | null;
  weight_used: number | null;
  counted: boolean;
  final_round: number | null;
  score: number | null;
  stance: string | null;
  confidence: number | null;
  thesis: string | null;
  false_share: number | null;
  rounds: AgentRound[];
};

export type Move = {
  agent_id: string;
  status: string;
  before: number | null;
  after: number | null;
  reason: string | null;
};

export type TimelineRound = {
  round: number;
  moves: Move[];
  rebuttals: Rebuttal[];
  verifier: Record<string, number>;
  contested: { agent_id: string; point: number; claim: string | null }[];
  dispersion_after: number | null;
};

export type TopPoint = {
  agent_id: string;
  claim: string;
  direction: string;
  label: string | null;
};

export type Flip = {
  direction: "up" | "down";
  at: number;
  action: string;
  change: number;
};

export type Verdict = {
  action: string;
  conviction: number | null;
  dispersion: number | null;
  consensus: number | null;
  confidence: number | null;
  allocation_pct: number;
  advocate_gap: number | null;
  analysts_counted: number;
  analysts_total: number;
  rounds: number;
  round2_dispersion: number | null;
  round2_conviction: number | null;
  weight_profile: string | null;
  sigma_stock: number | null;
  mode: "personal" | "publish";
  cost_usd: number;
  at: string;
};

export type Company = {
  isin: string;
  name: string;
  nse_symbol: string;
  bse_code: string;
  sector: string;
  industry: string;
  mcap_cr: number | null;
  close_rs: number | null;
  close_date: string | null;
  change_1d_pct: number | null;
  change_1y_pct: number | null;
  composite: number | null;
  rank: number | null;
  ranked_stocks: number | null;
};

export type CallSummary = {
  agent_id: string;
  calls: number;
  prompt_sha256: string[];
  models_requested: string[];
  models_served: string[];
  cost_usd: number;
};

export type CouncilView = {
  run_id: number;
  isin: string;
  as_of: string;
  company: Company;
  verdict: Verdict;
  chair: { status: string; summary: string | null; dissent: string | null };
  agents: Agent[];
  timeline: TimelineRound[];
  bull: TopPoint[];
  bear: TopPoint[];
  flips: Flip[];
  would_change: { agent_id: string; text: string }[];
  pack: Record<string, unknown>;
  audit: {
    run_id: number;
    pack_sha256: string;
    setup: string;
    started_at: string;
    calls: CallSummary[];
    calc_calls: number;
  };
  history: { run_id: number; as_of: string; action: string; at: string }[];
  disclaimer: string;
};

// --- Tabs ---------------------------------------------------------------------------

export const TABS = [
  { id: "debate", label: "Debate" },
  { id: "evidence", label: "Evidence" },
  { id: "peers", label: "Peers" },
  { id: "management", label: "Management" },
  { id: "news", label: "News" },
  { id: "financials", label: "Financials" },
] as const;

export type TabId = (typeof TABS)[number]["id"];

export function tabOf(param: string | string[] | undefined): TabId {
  const value = Array.isArray(param) ? param[0] : param;
  return TABS.find((t) => t.id === value)?.id ?? "debate";
}

// --- Signs and tones (colour always comes with ▲ or ▼) --------------------------------

export type Tone = { mark: string; cls: string };

const UP: Tone = { mark: "▲", cls: "text-up" };
const DOWN: Tone = { mark: "▼", cls: "text-down" };
const FLAT: Tone = { mark: "", cls: "text-muted" };

/** "+29" or "-5.00": an explicit plus sign for positive numbers. */
export function signed(x: number, digits = 0): string {
  const text = formatIndianNumber(x, digits);
  return x > 0 ? `+${text}` : text;
}

export function toneOf(x: number | null | undefined): Tone {
  if (x === null || x === undefined || x === 0) return FLAT;
  return x > 0 ? UP : DOWN;
}

export function actionTone(action: string): Tone {
  if (action === "BUY" || action === "ACCUMULATE") return UP;
  if (action === "REDUCE" || action === "AVOID") return DOWN;
  return { mark: action === "HOLD" ? "■" : "◆", cls: "text-muted" };
}

export function labelTone(label: string | null): Tone & { text: string } {
  if (label === "verified") return { ...UP, text: "verified" };
  if (label === "false") return { ...DOWN, text: "false" };
  if (label === "unverified") return { mark: "●", cls: "text-muted", text: "unverified" };
  return { mark: "○", cls: "text-muted", text: "not checked" };
}

export function directionWord(direction: string): string {
  return direction === "+" ? "for owning" : direction === "-" ? "against owning" : "neutral";
}

/** A score move between rounds: "+60 → +30 (-30)", or "+30 kept". */
export function moveText(before: number | null, after: number | null): string {
  if (after === null) return before === null ? "no valid output" : `${signed(before)} kept (invalid reply)`;
  if (before === null) return signed(after);
  if (before === after) return `${signed(after)} kept`;
  return `${signed(before)} → ${signed(after)} (${signed(after - before)})`;
}

/** Width of an agent's score bar, as a share of the -100..+100 half scale. */
export function barPercent(score: number | null): number {
  if (score === null) return 0;
  return Math.min(100, Math.abs(score));
}

// --- Pack tables --------------------------------------------------------------------

/** Sort key for fiscal periods: FY26 after Q4FY26, Q1FY27 after FY26. */
export function periodKey(period: string): number {
  const fy = /^FY(\d{2})$/.exec(period);
  if (fy) return Number(fy[1]) * 10 + 5;
  const q = /^Q([1-4])FY(\d{2})$/.exec(period);
  if (q) return Number(q[2]) * 10 + Number(q[1]);
  return Number.NaN;
}

export function sortPeriods(periods: string[]): string[] {
  return [...periods].sort((a, b) => {
    const ka = periodKey(a);
    const kb = periodKey(b);
    if (Number.isNaN(ka) || Number.isNaN(kb)) return a.localeCompare(b);
    return ka - kb;
  });
}

const UPPER = new Set([
  "pat", "ebit", "ebitda", "cfo", "fcf", "roe", "roce", "pe", "pb", "ttm", "fy", "yoy",
  "qoq", "eps", "dii", "fii", "ev", "cagr", "dma", "nse", "bse",
]);

/** "pat_margin_pct" -> "PAT margin (%)", "revenue_cr" -> "Revenue (₹ cr)". */
export function metricLabel(key: string): string {
  let unit = "";
  let base = key;
  if (key.endsWith("_cr")) [base, unit] = [key.slice(0, -3), " (₹ cr)"];
  else if (key.endsWith("_pct")) [base, unit] = [key.slice(0, -4), " (%)"];
  else if (key.endsWith("_rs")) [base, unit] = [key.slice(0, -3), " (₹)"];
  const words = base
    .split("_")
    .filter(Boolean)
    .map((w) => (UPPER.has(w) ? w.toUpperCase() : w));
  if (words.length === 0) return key;
  const first = words[0];
  words[0] = first === first.toUpperCase() ? first : first[0].toUpperCase() + first.slice(1);
  return words.join(" ") + unit;
}

/** A pack value for a table cell: Indian grouping, 2 decimals for money and percents. */
export function cell(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "—";
    return formatIndianNumber(value, Number.isInteger(value) ? 0 : 2);
  }
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

/** The rows of a {period: {metric: value}} table: metrics in first-seen order. */
export function metricsOf(table: Record<string, Record<string, unknown>>): string[] {
  const seen: string[] = [];
  for (const row of Object.values(table)) {
    for (const k of Object.keys(row)) if (!seen.includes(k)) seen.push(k);
  }
  return seen;
}

export function isRecord(x: unknown): x is Record<string, unknown> {
  return typeof x === "object" && x !== null && !Array.isArray(x);
}

/** "2026-11-18" -> "18-Nov-2026". */
export function formatDay(iso: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  if (!m) return iso;
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${m[3]}-${months[Number(m[2]) - 1]}-${m[1]}`;
}
