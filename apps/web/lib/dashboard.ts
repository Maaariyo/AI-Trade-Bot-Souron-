// Types and display helpers for the dashboard (SPEC section 8). The API computes every
// number; these helpers only format and classify.

import { formatIndianNumber } from "./format";

export type IndexPanel = {
  code: string;
  as_of: string | null;
  close: number | null;
  change_1d: number | null;
  change_1m: number | null;
  change_1y: number | null;
};

export type TodayVerdict = {
  isin: string;
  name: string;
  nse_symbol: string | null;
  action: string;
  conviction: number | null;
  consensus: number | null;
  confidence: number | null;
  run_id: number;
  watched: boolean;
};

export type WatchChange = {
  isin: string;
  name: string;
  nse_symbol: string | null;
  action: string | null;
  conviction: number | null;
  as_of: string | null;
  run_id: number | null;
  previous_action: string | null;
  previous_conviction: number | null;
  previous_as_of: string | null;
  changed: boolean;
  flip: boolean;
  conviction_change: number | null;
};

export type Dashboard = {
  indices: IndexPanel[];
  sectors: IndexPanel[];
  verdicts_as_of: string | null;
  verdicts: TodayVerdict[];
  watchlist: WatchChange[];
  disclaimer: string;
};

// Diverging fills for the sector heatmap on the dark surface: blue for up, red for down,
// the reference gray at the midpoint, three steps per arm. Each step mixes the neutral
// with the dark-mode categorical blue (#338ced) or red (#eb6263) at 28%, 44% and 58%:
// OKLab L rises step by step on both arms (0.42, 0.47, 0.51 / 0.43, 0.48, 0.53), and the
// label ink (--fg) clears 4.5:1 WCAG on every fill (6.8, 5.6, 4.6 / 6.8, 5.5, 4.6).
export const HEAT_NEUTRAL = "#383838";
export const HEAT_UP = ["#37506b", "#365d88", "#3569a1"] as const;
export const HEAT_DOWN = ["#6a4444", "#874a4b", "#a05051"] as const;

/** Bin edges for a day's move, in percent: under 0.25 is flat. */
export const HEAT_EDGES = [0.25, 1, 2] as const;

/** -3..3: the heatmap step for a fractional change; 0 for flat or unknown. */
export function heatStep(change: number | null | undefined): number {
  if (change === null || change === undefined || !Number.isFinite(change)) return 0;
  const p = Math.abs(change * 100);
  let step = 0;
  for (const edge of HEAT_EDGES) if (p >= edge) step += 1;
  return change > 0 ? step : -step;
}

export function heatFill(step: number): string {
  if (step > 0) return HEAT_UP[Math.min(step, 3) - 1];
  if (step < 0) return HEAT_DOWN[Math.min(-step, 3) - 1];
  return HEAT_NEUTRAL;
}

/** The legend, from the biggest fall to the biggest rise. */
export const HEAT_LEGEND: { step: number; label: string }[] = [
  { step: -3, label: "▼ 2% or more" },
  { step: -2, label: "▼ 1–2%" },
  { step: -1, label: "▼ 0.25–1%" },
  { step: 0, label: "flat" },
  { step: 1, label: "▲ 0.25–1%" },
  { step: 2, label: "▲ 1–2%" },
  { step: 3, label: "▲ 2% or more" },
];

/** An index level with Indian grouping: 24,512.35. */
export function level(x: number | null): string {
  return x === null ? "—" : formatIndianNumber(x, 2);
}

/** "NIFTY PVT BANK" -> "Pvt Bank"; the broad indices keep their names. */
export function sectorName(code: string): string {
  const rest = code.replace(/^NIFTY /, "");
  const keep = new Set(["IT", "FMCG", "PSU"]);
  return rest
    .split(" ")
    .map((w) => (keep.has(w) ? w : w.charAt(0) + w.slice(1).toLowerCase()))
    .join(" ");
}

/** "BUY → REDUCE", or the action alone when nothing changed. */
export function changeText(c: WatchChange): string {
  if (!c.action) return "no verdict yet";
  if (!c.previous_action) return `${c.action} (first verdict)`;
  return c.changed ? `${c.previous_action} → ${c.action}` : `${c.action} (unchanged)`;
}
