// The top half of the Stock Council page: the header, the verdict card, the agent strip,
// the top points and the footer. Server components only.

import Link from "next/link";

import { DISCLAIMER } from "@/components/disclaimer";
import {
  type Agent,
  type CouncilView,
  type TopPoint,
  actionTone,
  barPercent,
  directionWord,
  formatDay,
  labelTone,
  signed,
  toneOf,
} from "@/lib/council";
import { formatIndianNumber, formatIST } from "@/lib/format";

export function nameOf(view: CouncilView, agentId: string | null): string {
  if (agentId === null) return "unknown member";
  const agent = view.agents.find((a) => a.agent_id === agentId);
  if (agent) return agent.name;
  return agentId.charAt(0).toUpperCase() + agentId.slice(1).replaceAll("_", " ");
}

export function Change({ value, label }: { value: number | null; label: string }) {
  const t = toneOf(value);
  return (
    <span>
      <span className="text-muted">{label} </span>
      {value === null ? (
        <span className="text-muted">—</span>
      ) : (
        <span className={t.cls}>
          {t.mark} {signed(value, 2)}%
        </span>
      )}
    </span>
  );
}

export function Header({ view }: { view: CouncilView }) {
  const c = view.company;
  const ids = [c.nse_symbol && `NSE: ${c.nse_symbol}`, c.bse_code && `BSE: ${c.bse_code}`]
    .filter(Boolean)
    .join(" | ");
  return (
    <header className="space-y-2 border-b border-line pb-4">
      <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
        <Link href="/screener" className="text-sm text-muted hover:text-fg">
          ‹ Screener
        </Link>
        <h1 className="text-2xl font-semibold tracking-tight">{c.name}</h1>
        <span className="text-sm text-muted">
          ({ids || c.isin}) · {c.sector || "sector unknown"}
          {c.industry ? ` / ${c.industry}` : ""}
          {c.mcap_cr !== null ? ` · Mcap ₹${formatIndianNumber(c.mcap_cr, 0)} cr` : ""}
        </span>
      </div>
      <div className="flex flex-wrap gap-x-5 gap-y-1 text-sm">
        <span>
          <span className="text-muted">Price </span>
          {c.close_rs !== null ? `₹${formatIndianNumber(c.close_rs, 2)}` : "—"}
        </span>
        <Change value={c.change_1d_pct} label="1D" />
        <Change value={c.change_1y_pct} label="1Y" />
        <span>
          <span className="text-muted">Composite </span>
          {c.composite !== null ? `${formatIndianNumber(c.composite, 0)}/100` : "—"}
          {c.rank !== null && c.ranked_stocks !== null && (
            <span className="text-muted">
              {" "}
              (rank {c.rank} of {c.ranked_stocks})
            </span>
          )}
        </span>
        <span className="text-muted">
          Data as of {formatDay(view.as_of)} · verdict {formatIST(new Date(view.verdict.at))}
        </span>
      </div>
      <p className="text-xs text-muted">
        Price changes are past moves on split-adjusted closes, not forecasts.
      </p>
    </header>
  );
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex justify-between gap-4 border-b border-line/50 py-1 text-sm">
      <dt className="text-muted">{label}</dt>
      <dd className="text-right font-mono">{children}</dd>
    </div>
  );
}

export function VerdictCard({ view }: { view: CouncilView }) {
  const v = view.verdict;
  const t = actionTone(v.action);
  const d2 = v.round2_dispersion;
  return (
    <section aria-labelledby="verdict" className="space-y-3 rounded-md border border-line p-4">
      <h2 id="verdict" className="text-xs uppercase tracking-wide text-muted">
        Verdict
      </h2>
      <p className={`text-3xl font-semibold ${t.cls}`} data-testid="action">
        {t.mark} {v.action}
      </p>
      <dl>
        <Row label="Conviction C">{v.conviction === null ? "—" : `${signed(v.conviction, 0)} / 100`}</Row>
        <Row label="Dispersion D">{v.dispersion === null ? "—" : formatIndianNumber(v.dispersion, 2)}</Row>
        <Row label="Consensus K">{v.consensus === null ? "—" : v.consensus.toFixed(2)}</Row>
        <Row label="Confidence Q">{v.confidence === null ? "—" : v.confidence.toFixed(2)}</Row>
        <Row label="Max allocation">
          {v.mode === "personal" ? `${v.allocation_pct.toFixed(2)}%` : "not shown in publish mode"}
        </Row>
        <Row label="Advocate gap G">
          {v.advocate_gap === null ? "—" : signed(v.advocate_gap, 0)}
        </Row>
        <Row label="Analysts counted">
          {v.analysts_counted} of {v.analysts_total}
        </Row>
        <Row label="Rounds">
          {v.rounds}
          {d2 !== null && ` (D after Round 2: ${d2.toFixed(2)}${d2 > 35 ? " > 35" : " ≤ 35"})`}
        </Row>
        <Row label="Analog">after the Phase 7 backtest</Row>
      </dl>
      <p className="text-xs text-muted">
        Code computes every number above (services/council/aggregate.py). The advocate gap
        never sets the action. Weights:{" "}
        {v.weight_profile ? `profile “${v.weight_profile}”` : "presets.yaml defaults"}.
      </p>
      <ChairSummary view={view} />
      <div className="flex gap-2">
        <button
          type="button"
          disabled
          title="Re-runs arrive with the Phase 6 queue; use make council for now"
          className="rounded border border-line px-3 py-1 text-sm text-muted"
        >
          Re-run
        </button>
        <button
          type="button"
          disabled
          title="The watchlist arrives in Phase 6"
          className="rounded border border-line px-3 py-1 text-sm text-muted"
        >
          Watchlist
        </button>
      </div>
    </section>
  );
}

function ChairSummary({ view }: { view: CouncilView }) {
  const chair = view.chair;
  if (chair.summary) {
    return (
      <blockquote className="border-l-2 border-line pl-3 text-sm">
        <span className="text-muted">Chair: </span>
        {chair.summary}
      </blockquote>
    );
  }
  return (
    <p className="text-sm text-muted">
      Chair summary unavailable ({chair.status}); the computed verdict stands without one.
    </p>
  );
}

function ScoreBar({ score }: { score: number | null }) {
  const pct = barPercent(score);
  const positive = (score ?? 0) >= 0;
  return (
    <div className="relative h-2 w-24 shrink-0 rounded bg-line/60" aria-hidden>
      <div
        className={`absolute top-0 h-2 rounded ${positive ? "left-1/2 bg-up" : "right-1/2 bg-down"}`}
        style={{ width: `${pct / 2}%` }}
      />
    </div>
  );
}

function moves(agent: Agent): string {
  return agent.rounds
    .map((r) => `R${r.round} ${r.score === null ? r.status : signed(r.score)}`)
    .join(" → ");
}

function AgentCard({ agent }: { agent: Agent }) {
  const t = toneOf(agent.score);
  const final = agent.rounds.find((r) => r.round === agent.final_round);
  return (
    <li className="w-72 shrink-0 snap-start rounded-md border border-line md:w-auto">
      <details>
        <summary className="flex cursor-pointer list-none flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2">
          <span className="w-40 font-medium">{agent.name}</span>
          <span className={`w-14 font-mono ${t.cls}`}>
            {agent.score === null ? "—" : `${t.mark}${signed(agent.score)}`}
          </span>
          <ScoreBar score={agent.score} />
          <span className="text-xs text-muted">{moves(agent)}</span>
          {agent.role === "analyst" && (
            <span className="text-xs text-muted">
              w {agent.weight?.toFixed(1)} · v {agent.weight_used?.toFixed(2)}
              {agent.counted ? "" : " (not counted)"}
            </span>
          )}
        </summary>
        <div className="space-y-2 border-t border-line px-3 py-2 text-sm">
          {final ? (
            <>
              <p>
                <span className="text-muted">
                  {final.stance} · confidence {final.confidence?.toFixed(2)} · {final.horizon_months}{" "}
                  months · final round {final.round}
                  {agent.false_share ? ` · ${(agent.false_share * 100).toFixed(0)}% of points false` : ""}
                </span>
              </p>
              <p>{final.thesis}</p>
              {final.score_change_reason && (
                <p className="text-muted">Score change: {final.score_change_reason}</p>
              )}
              <ul className="space-y-1">
                {final.key_points.map((p) => {
                  const l = labelTone(p.label);
                  return (
                    <li key={p.idx}>
                      <span className={l.cls}>
                        {l.mark} {l.text}
                      </span>{" "}
                      <span className="text-muted">({directionWord(p.direction)})</span> {p.claim}
                    </li>
                  );
                })}
              </ul>
              {final.risks.length > 0 && <p className="text-muted">Risks: {final.risks.join("; ")}</p>}
            </>
          ) : (
            <p className="text-down">▼ No valid output in any round.</p>
          )}
        </div>
      </details>
    </li>
  );
}

export function AgentStrip({ view }: { view: CouncilView }) {
  const analysts = view.agents.filter((a) => a.role === "analyst");
  const advocates = view.agents.filter((a) => a.role === "advocate");
  const list = "flex snap-x gap-2 overflow-x-auto pb-1 md:block md:space-y-2 md:overflow-visible";
  return (
    <section aria-label="Agents" className="min-w-0 space-y-4">
      <div className="space-y-2">
        <h2 className="text-xs uppercase tracking-wide text-muted">
          Analysts (vote) · click to expand
        </h2>
        <ul className={list} data-testid="analysts">
          {analysts.map((a) => (
            <AgentCard key={a.agent_id} agent={a} />
          ))}
        </ul>
      </div>
      <div className="space-y-2">
        <h2 className="text-xs uppercase tracking-wide text-muted">
          Advocates (debate only, no vote)
        </h2>
        <ul className={list} data-testid="advocates">
          {advocates.map((a) => (
            <AgentCard key={a.agent_id} agent={a} />
          ))}
        </ul>
      </div>
    </section>
  );
}

function Points({ title, points, view }: { title: string; points: TopPoint[]; view: CouncilView }) {
  return (
    <section className="space-y-2">
      <h2 className="text-xs uppercase tracking-wide text-muted">{title}</h2>
      {points.length === 0 ? (
        <p className="text-sm text-muted">None in the final outputs.</p>
      ) : (
        <ol className="list-decimal space-y-1 pl-5 text-sm">
          {points.map((p) => {
            const l = labelTone(p.label);
            return (
              <li key={`${p.agent_id}-${p.claim}`}>
                {p.claim}{" "}
                <span className="text-muted">
                  ({nameOf(view, p.agent_id)}, <span className={l.cls}>{l.mark} {l.text}</span>)
                </span>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}

export function BottomRow({ view }: { view: CouncilView }) {
  return (
    <div className="grid gap-6 border-t border-line pt-4 md:grid-cols-3">
      <Points title="Top 3 bull points" points={view.bull} view={view} />
      <Points title="Top 3 bear points" points={view.bear} view={view} />
      <section className="space-y-2">
        <h2 className="text-xs uppercase tracking-wide text-muted">What would flip it</h2>
        <ul className="space-y-1 text-sm">
          {view.flips.map((f) => {
            const t = actionTone(f.action);
            return (
              <li key={f.direction}>
                C {f.direction === "up" ? "rising" : "falling"} to {signed(f.at, 0)} (
                {signed(f.change, 2)}):{" "}
                <span className={t.cls}>
                  {t.mark} {f.action}
                </span>
              </li>
            );
          })}
          {view.flips.length === 0 && view.verdict.consensus !== null && (
            <li className="text-muted">Consensus K must reach 0.50 before any C changes the action.</li>
          )}
          {view.would_change.map((w) => (
            <li key={w.agent_id}>
              {w.text} <span className="text-muted">({nameOf(view, w.agent_id)})</span>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}

export function Footer({ view }: { view: CouncilView }) {
  const a = view.audit;
  return (
    <footer className="space-y-3 border-t border-line pt-4 text-sm">
      <p>
        <span className="text-muted">Chair dissent note: </span>
        {view.chair.dissent ?? <span className="text-muted">none ({view.chair.status})</span>}
      </p>
      <p className="text-xs" data-testid="disclaimer">
        {DISCLAIMER}
      </p>
      <p className="text-xs text-muted">
        Audit ID: run {a.run_id} · pack {a.pack_sha256.slice(0, 12)} · {a.setup} setup · started{" "}
        {formatIST(new Date(a.started_at))} · cost ${view.verdict.cost_usd.toFixed(4)} ·{" "}
        {a.calc_calls} calc calls
      </p>
      <details className="text-xs">
        <summary className="cursor-pointer text-muted">Models and prompt versions</summary>
        <table className="mt-2 w-full text-left">
          <thead className="text-muted">
            <tr>
              <th className="py-1 pr-3 font-normal">Member</th>
              <th className="py-1 pr-3 font-normal">Calls</th>
              <th className="py-1 pr-3 font-normal">Requested</th>
              <th className="py-1 pr-3 font-normal">Served</th>
              <th className="py-1 pr-3 font-normal">Prompt sha256</th>
            </tr>
          </thead>
          <tbody className="font-mono">
            {a.calls.map((c) => (
              <tr key={c.agent_id} className="border-t border-line/50">
                <td className="py-1 pr-3 font-sans">{nameOf(view, c.agent_id)}</td>
                <td className="py-1 pr-3">{c.calls}</td>
                <td className="py-1 pr-3">{c.models_requested.join(", ")}</td>
                <td className="py-1 pr-3">{c.models_served.join(", ") || "—"}</td>
                <td className="py-1 pr-3">{c.prompt_sha256.map((s) => s.slice(0, 12)).join(", ")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
      {view.history.length > 1 && (
        <p className="text-xs text-muted">
          Earlier runs:{" "}
          {view.history
            .filter((h) => h.run_id !== view.run_id)
            .map((h, i) => (
              <span key={h.run_id}>
                {i > 0 && ", "}
                <Link href={`/stock/${view.isin}?run=${h.run_id}`} className="underline">
                  {formatDay(h.as_of)} {h.action}
                </Link>
              </span>
            ))}
        </p>
      )}
    </footer>
  );
}
