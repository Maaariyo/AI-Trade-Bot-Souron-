// Types and display helpers for /runs, /audit and /settings (Phase 6). The API computes
// every number; these helpers only format and classify.

import { formatIndianNumber } from "./format";

export type Totals = {
  calls: number;
  failed_calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  web_searches: number;
  web_fetches: number;
  cost_usd: string;
  models_served: string[];
};

export type CouncilRequest = {
  id: number;
  isin: string;
  name: string | null;
  source: "nightly" | "ui" | "cli";
  reason: string | null;
  nightly_id: number | null;
  requested_at: string;
  status: string;
  run_id: number | null;
  started_at: string | null;
  finished_at: string | null;
  detail: string | null;
  outcome: string | null;
  action: string | null;
  batch: boolean | null;
  totals: Totals;
};

export type NightlyRun = {
  id: number;
  ist_date: string;
  started_at: string;
  finished_at: string | null;
  status: string;
  selected: number;
  deferred: number;
  done: number;
  cost_usd: string;
  deadline_hit: boolean;
  detail: string | null;
};

export type NightlyStep = {
  step: string;
  status: string;
  detail: string | null;
  at: string | null;
};

export type Pick = { isin: string; reason: string };

export type NightlyDetail = NightlyRun & {
  steps: NightlyStep[];
  picks: Pick[];
  deferred_picks: Pick[];
  requests: CouncilRequest[];
};

export type AgentRound = {
  agent_id: string;
  round: number;
  status: string;
  attempts: number;
  cost_usd: string;
  errors: string[];
};

export type Call = {
  id: number;
  agent_id: string;
  round: number;
  seq: number;
  attempt: number;
  model_requested: string;
  model_served: string | null;
  effort: string;
  stop_reason: string | null;
  error: string | null;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  web_searches: number;
  web_fetches: number;
  cost_usd: string;
  batch_id: string | null;
  at: string;
};

export type RunCalls = {
  run_id: number;
  isin: string;
  as_of: string;
  batch: boolean;
  outcome: string | null;
  reason: string | null;
  totals: Totals;
  rounds: { round: number; agents: AgentRound[]; totals: Totals }[];
  calls: Call[];
};

export type AuditSummary = {
  run_id: number;
  isin: string;
  name: string | null;
  as_of: string;
  started_at: string;
  batch: boolean;
  setup: string;
  pack_sha256: string;
  outcome: string | null;
  reason: string | null;
  action: string | null;
  cost_usd: string;
  calls: number;
  calls_failed: number;
  batched_calls: number;
  models_requested: string[];
  models_served: string[];
};

export type Row = Record<string, unknown>;

export type AuditDetail = AuditSummary & {
  prompts: Record<string, string>;
  missing: string[];
  outputs: Row[];
  claim_labels: Row[];
  peer_labels: Row[];
  calc_calls: Row[];
  pack_tokens: number | null;
};

export type CapSet = {
  per_run_usd: string | null;
  per_day_usd: string | null;
  per_month_usd: string | null;
};

export type SettingsView = {
  mode: "personal" | "publish";
  keys: { anthropic: boolean; upstox: boolean; kite: boolean };
  kill_switch: { on: boolean; env: boolean; settings: boolean };
  caps: { env: CapSet; override: CapSet; effective: CapSet };
  spend: { today_usd: string; month_usd: string; reserved_usd: string };
  nightly: {
    enabled: boolean;
    run_at: string;
    deadline: string;
    top_n: number;
    max_stocks: number;
    per_stock_usd: string;
    measured: boolean;
    room_usd: string;
    capacity: number;
  };
  schedules: { job: string; when: string }[];
  kite: {
    price_source: "upstox" | "kite";
    connected: boolean;
    expires_at: string | null;
    login_path: string;
  };
  events: {
    at: string;
    field: string;
    old: string | null;
    new: string | null;
    reason: string | null;
  }[];
};

export type Alert = { kind: string; message: string; created_at: string };

export const CAP_FIELDS = [
  ["per_run_usd", "Per run"],
  ["per_day_usd", "Per day (IST)"],
  ["per_month_usd", "Per month (IST)"],
] as const;

/** "$1.23"; amounts under a cent keep four decimals ("$0.0045"). */
export function usd(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const abs = Math.abs(n);
  const digits = abs > 0 && abs < 0.01 ? 4 : 2;
  const text = abs.toLocaleString("en-IN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  return `${n < 0 ? "-" : ""}$${text}`;
}

/** Token counts with Indian grouping: 1,23,456. */
export function tokens(n: number): string {
  return formatIndianNumber(n);
}

export type Tone = "up" | "down" | "muted";

const UP = new Set(["done", "completed", "succeeded", "ok", "VALID", "verified"]);
const DOWN = new Set([
  "failed",
  "aborted",
  "FAILED",
  "INVALID",
  "REFUSED",
  "BUDGET",
  "false",
  "orphaned",
]);

/** Colour class for a status word: ▲ green for finished work, ▼ red for failures. */
export function statusTone(status: string | null | undefined): Tone {
  if (!status) return "muted";
  if (UP.has(status)) return "up";
  if (DOWN.has(status)) return "down";
  return "muted";
}

export function toneClass(t: Tone): string {
  return t === "up" ? "text-up" : t === "down" ? "text-down" : "text-muted";
}

/** A status with its arrow, so colour is never the only signal. */
export function statusText(status: string | null | undefined): string {
  if (!status) return "—";
  const t = statusTone(status);
  return t === "up" ? `▲ ${status}` : t === "down" ? `▼ ${status}` : status;
}

export function shortHash(sha: string, n = 12): string {
  return sha.length > n ? `${sha.slice(0, n)}…` : sha;
}

/** "4m 12s" between two instants; "running" with no end. */
export function duration(start: string | null, end: string | null): string {
  if (!start) return "—";
  if (!end) return "running";
  const s = Math.max(0, Math.round((Date.parse(end) - Date.parse(start)) / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

/** A positive integer id from a query value, or null. */
export function idParam(x: string | string[] | undefined): number | null {
  const v = Array.isArray(x) ? x[0] : x;
  if (!v || !/^\d{1,12}$/.test(v)) return null;
  const n = Number(v);
  return n > 0 ? n : null;
}

/** How many stocks tonight's budget covers against what the nightly list wants. */
export function capacityNote(s: SettingsView["nightly"]): { ok: boolean; text: string } {
  const per = usd(s.per_stock_usd);
  const basis = s.measured ? "measured mean of recent batch runs" : "pre-launch estimate";
  if (s.capacity >= s.max_stocks) {
    return {
      ok: true,
      text: `Room for ${s.capacity} stocks at ${per} each (${basis}); the list is capped at ${s.max_stocks}.`,
    };
  }
  return {
    ok: false,
    text: `Room for only ${s.capacity} stocks at ${per} each (${basis}), against a list of up to ${s.max_stocks}. The rest are deferred and raise a cost-cap alert. Raise the daily cap in .env or shorten the list.`,
  };
}

/** Parse a cap typed in the settings form: "" clears it; otherwise a positive amount. */
export function parseCap(raw: FormDataEntryValue | null): number | null | "invalid" {
  const text = String(raw ?? "").trim();
  if (text === "") return null;
  if (!/^\d+(\.\d{1,2})?$/.test(text)) return "invalid";
  const n = Number(text);
  return n > 0 ? n : "invalid";
}
