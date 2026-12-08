// The six tabs of the Stock Council page. The pack sections are shown as the council
// saw them: the same values, from the same stored data pack.

import {
  type CouncilView,
  type Evidence,
  type Rebuttal,
  cell,
  directionWord,
  formatDay,
  isRecord,
  labelTone,
  metricLabel,
  metricsOf,
  moveText,
  sortPeriods,
  toneOf,
} from "@/lib/council";

import { nameOf } from "./verdict";

type Table = Record<string, Record<string, unknown>>;

function asTable(x: unknown): Table {
  if (!isRecord(x)) return {};
  const out: Table = {};
  for (const [k, v] of Object.entries(x)) if (isRecord(v)) out[k] = v;
  return out;
}

function section(view: CouncilView, ...path: string[]): unknown {
  let node: unknown = view.pack;
  for (const key of path) node = isRecord(node) ? node[key] : undefined;
  return node;
}

function Empty({ children }: { children: React.ReactNode }) {
  return <p className="text-sm text-muted">{children}</p>;
}

function Label({ label }: { label: string | null }) {
  const l = labelTone(label);
  return (
    <span className={l.cls}>
      {l.mark} {l.text}
    </span>
  );
}

/** Metrics down the side, periods across the top, oldest first. */
export function PeriodTable({ table, caption }: { table: Table; caption: string }) {
  const periods = sortPeriods(Object.keys(table));
  if (periods.length === 0) return <Empty>No {caption.toLowerCase()} in the pack.</Empty>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <caption className="pb-1 text-left text-xs uppercase tracking-wide text-muted">
          {caption}
        </caption>
        <thead>
          <tr className="text-muted">
            <th className="py-1 pr-4 text-left font-normal">Metric</th>
            {periods.map((p) => (
              <th key={p} className="px-2 py-1 text-right font-normal">
                {p}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="font-mono">
          {metricsOf(table).map((m) => (
            <tr key={m} className="border-t border-line/50">
              <th scope="row" className="py-1 pr-4 text-left font-sans font-normal">
                {metricLabel(m)}
              </th>
              {periods.map((p) => (
                <td key={p} className="px-2 py-1 text-right">
                  {cell(table[p][m])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function KeyValues({ data, caption }: { data: Record<string, unknown>; caption: string }) {
  const entries = Object.entries(data).filter(([, v]) => !isRecord(v) && !Array.isArray(v));
  if (entries.length === 0) return null;
  return (
    <dl className="grid gap-x-6 text-sm sm:grid-cols-2">
      <dt className="col-span-full pb-1 text-xs uppercase tracking-wide text-muted">{caption}</dt>
      {entries.map(([k, v]) => (
        <div key={k} className="flex justify-between gap-4 border-b border-line/50 py-1">
          <dt className="text-muted">{metricLabel(k)}</dt>
          <dd className="font-mono">{cell(v)}</dd>
        </div>
      ))}
    </dl>
  );
}

// --- Debate ------------------------------------------------------------------------------

/** A score, or a score move, coloured by direction and always with its arrow. Round 1
 * scores are coloured by sign; later moves by the change. */
function Moved({ before, after }: { before: number | null; after: number | null }) {
  const t = toneOf(after === null ? null : before === null ? after : after - before);
  return (
    <span className={t.cls}>
      {t.mark ? `${t.mark} ` : ""}
      {moveText(before, after)}
    </span>
  );
}

function RebuttalItem({ view, rb }: { view: CouncilView; rb: Rebuttal }) {
  const by = view.agents.find((a) => a.agent_id === rb.by);
  const r = by?.rounds.find((x) => x.round === rb.round);
  const before = by?.rounds.filter((x) => x.round < rb.round && x.score !== null).at(-1)?.score ?? null;
  return (
    <li className="space-y-1 rounded-md border border-line p-3 text-sm">
      <p>
        <span className="font-medium">{nameOf(view, rb.by)}</span>
        <span className="text-muted"> → </span>
        <span className="font-medium">{nameOf(view, rb.target_agent)}</span>
        <span className="text-muted">
          , point {rb.target_point} (shown to it as {rb.shown_as}):{" "}
        </span>
        “{rb.target_claim ?? "claim not found"}” <Label label={rb.target_label} />
      </p>
      <p className="border-l-2 border-line pl-3">{rb.rebuttal}</p>
      <p className="text-xs">
        <span className="text-muted">Verifier on the rebuttal: </span>
        <Label label={rb.label} />
        {rb.label_reason && <span className="text-muted"> ({rb.label_reason})</span>}
        <span className="text-muted"> · {nameOf(view, rb.by)}&apos;s score: </span>
        <Moved before={before} after={r?.score ?? null} />
      </p>
    </li>
  );
}

export function DebateTab({ view }: { view: CouncilView }) {
  return (
    <ol className="space-y-6" data-testid="timeline">
      {view.timeline.map((t) => (
        <li key={t.round} className="space-y-3">
          <h3 className="font-medium">
            Round {t.round}
            <span className="text-muted">
              {t.round === 1
                ? ", blind"
                : t.round === 2
                  ? ", cross-examination"
                  : ", the three most contested claims"}
            </span>
          </h3>
          {t.contested.length > 0 && (
            <ol className="list-decimal space-y-1 pl-5 text-sm">
              {t.contested.map((c) => (
                <li key={`${c.agent_id}-${c.point}`}>
                  {nameOf(view, c.agent_id)}, point {c.point}: “{c.claim}”
                </li>
              ))}
            </ol>
          )}
          {t.rebuttals.length > 0 && (
            <ul className="space-y-2">
              {t.rebuttals.map((rb) => (
                <RebuttalItem key={`${rb.by}-${rb.idx}`} view={view} rb={rb} />
              ))}
            </ul>
          )}
          <table className="text-sm">
            <tbody>
              {t.moves.map((m) => (
                <tr key={m.agent_id} className="align-top">
                  <th scope="row" className="py-0.5 pr-4 text-left font-normal text-muted">
                    {nameOf(view, m.agent_id)}
                  </th>
                  <td className="py-0.5 pr-4 font-mono">
                    {m.status === "VALID" ? (
                      <Moved before={m.before} after={m.after} />
                    ) : (
                      <span className="text-down">
                        ▼ {m.status}: {moveText(m.before, null)}
                      </span>
                    )}
                  </td>
                  <td className="py-0.5 text-muted">{m.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="text-sm">
            <span className="text-muted">Verifier: </span>
            {t.verifier.verified} verified · {t.verifier.unverified} unverified ·{" "}
            <span className={t.verifier.false > 0 ? "text-down" : ""}>
              {t.verifier.false > 0 ? "▼ " : ""}
              {t.verifier.false} false
            </span>
            {t.dispersion_after !== null && (
              <span className="text-muted">
                {" "}
                · D after this round: {t.dispersion_after.toFixed(2)}
                {t.round === 2 && t.dispersion_after > 35 && " (above 35: Round 3 runs)"}
                {t.round === 2 && t.dispersion_after <= 35 && " (35 or less: no Round 3)"}
              </span>
            )}
          </p>
        </li>
      ))}
    </ol>
  );
}

// --- Evidence ----------------------------------------------------------------------------

function EvidenceItem({ e }: { e: Evidence }) {
  if (e.kind === "url") {
    return (
      <li>
        <span className="text-muted">page </span>
        <a href={e.ref} target="_blank" rel="noopener noreferrer" className="break-all underline">
          {e.ref}
        </a>
      </li>
    );
  }
  const value = isRecord(e.value) || Array.isArray(e.value) ? JSON.stringify(e.value) : cell(e.value);
  return (
    <li>
      <span className="text-muted">{e.kind === "data" ? "pack " : "tool result "}</span>
      <code className="text-xs">{e.ref}</code>
      {e.found ? (
        <span className="break-all font-mono text-xs"> = {value}</span>
      ) : (
        <span className="text-down"> ▼ not found</span>
      )}
    </li>
  );
}

export function EvidenceTab({ view }: { view: CouncilView }) {
  return (
    <div className="space-y-5">
      {view.agents.map((a) => {
        const final = a.rounds.find((r) => r.round === a.final_round);
        return (
          <section key={a.agent_id} className="space-y-2">
            <h3 className="font-medium">
              {a.name}{" "}
              <span className="text-sm text-muted">
                ({a.role}, final round {a.final_round ?? "none"})
              </span>
            </h3>
            {!final ? (
              <Empty>No valid output.</Empty>
            ) : (
              <ol className="space-y-2">
                {final.key_points.map((p) => (
                  <li key={p.idx} className="rounded-md border border-line p-3 text-sm">
                    <p>
                      {p.claim} <span className="text-muted">({directionWord(p.direction)})</span>
                    </p>
                    <p className="text-xs">
                      <Label label={p.label} />
                      {p.label_reason && <span className="text-muted"> · {p.label_reason}</span>}
                      {p.labelled_by && <span className="text-muted"> · by {p.labelled_by}</span>}
                    </p>
                    <ul className="mt-1 space-y-0.5 text-xs">
                      {p.evidence.map((e, i) => (
                        <EvidenceItem key={i} e={e} />
                      ))}
                    </ul>
                  </li>
                ))}
              </ol>
            )}
          </section>
        );
      })}
    </div>
  );
}

// --- Peers -------------------------------------------------------------------------------

const PEER_COLUMNS = [
  "mcap_cr",
  "latest_fy",
  "fy_revenue_cr",
  "fy_pat_cr",
  "fy_pat_margin_pct",
  "fy_roe_pct",
  "fy_revenue_yoy_pct",
  "ttm_ebitda_margin_pct",
  "pe_ttm",
];

export function PeersTab({ view }: { view: CouncilView }) {
  const peers = section(view, "peers");
  const companies = asTable(isRecord(peers) ? peers.companies : undefined);
  const industry = section(view, "industry");
  return (
    <div className="space-y-6">
      {Object.keys(companies).length === 0 ? (
        <Empty>No peer table in the pack (no screen run on this date).</Empty>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="pb-1 text-left text-xs uppercase tracking-wide text-muted">
              Peers by {isRecord(peers) ? cell(peers.basis) : "—"}: {isRecord(peers) ? cell(peers.group) : ""}
            </caption>
            <thead>
              <tr className="text-muted">
                <th className="py-1 pr-4 text-left font-normal">Company</th>
                {PEER_COLUMNS.map((c) => (
                  <th key={c} className="px-2 py-1 text-right font-normal">
                    {metricLabel(c)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="font-mono">
              {Object.entries(companies).map(([isin, p]) => (
                <tr key={isin} className="border-t border-line/50">
                  <th scope="row" className="py-1 pr-4 text-left font-sans font-normal">
                    {cell(p.nse_symbol) !== "—" ? cell(p.nse_symbol) : isin}{" "}
                    <span className="text-xs text-muted">{cell(p.name)}</span>
                  </th>
                  {PEER_COLUMNS.map((c) => (
                    <td key={c} className="px-2 py-1 text-right">
                      {cell(p[c])}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {isRecord(industry) && (
        <div className="space-y-4">
          <KeyValues data={industry} caption={`Industry: ${cell(industry.basis)} ${cell(industry.group)}`} />
          {isRecord(industry.median) && <KeyValues data={industry.median} caption="Industry medians" />}
          <PeriodTable table={asTable(industry.quarterly)} caption="Industry by quarter" />
        </div>
      )}
    </div>
  );
}

// --- Management --------------------------------------------------------------------------

const USABLE = new Set(["QUOTE_VERIFIED", "HUMAN_REVIEWED"]);

export function ManagementTab({ view }: { view: CouncilView }) {
  const guidance = section(view, "mgmt", "guidance");
  const rows = asTable(isRecord(guidance) ? guidance.rows : undefined);
  const governance = section(view, "governance");
  const events = asTable(isRecord(governance) ? governance.events : undefined);
  return (
    <div className="space-y-6">
      {isRecord(guidance) && <KeyValues data={guidance} caption="Guidance scorecard (code-computed)" />}
      {Object.keys(rows).length === 0 ? (
        <Empty>
          No quote-verified or reviewed guidance rows for this stock as of {formatDay(view.as_of)}.
        </Empty>
      ) : (
        <ul className="space-y-2" data-testid="guidance">
          {Object.entries(rows).map(([id, g]) => {
            const ok = USABLE.has(String(g.status));
            const outcome = String(g.outcome);
            const t = outcome === "MET" ? toneOf(1) : outcome === "MISSED" ? toneOf(-1) : toneOf(0);
            return (
              <li key={id} className="space-y-1 rounded-md border border-line p-3 text-sm">
                <p className="flex flex-wrap gap-x-3">
                  <span className="font-medium">
                    {cell(g.detail) !== "—" ? cell(g.detail) : cell(g.metric)} {cell(g.target_low)}
                    {g.target_high !== g.target_low ? `–${cell(g.target_high)}` : ""} {cell(g.unit)} for{" "}
                    {cell(g.period)}
                  </span>
                  <span className="text-muted">actual {cell(g.actual)}</span>
                  <span className={t.cls}>
                    {t.mark} {outcome}
                  </span>
                  <span className={ok ? "text-up" : "text-down"}>
                    {ok ? "▲" : "▼"} {String(g.status).toLowerCase().replace("_", "-")}
                  </span>
                  <span className="text-muted">stated {formatDay(String(g.stated_on))}</span>
                </p>
                <blockquote className="border-l-2 border-line pl-3 text-muted">{cell(g.quote)}</blockquote>
                {typeof g.source_url === "string" && (
                  <a href={g.source_url} target="_blank" rel="noopener noreferrer" className="text-xs underline">
                    source{g.page ? `, page ${cell(g.page)}` : ""}
                  </a>
                )}
              </li>
            );
          })}
        </ul>
      )}
      <PeriodTable table={asTable(section(view, "shareholding"))} caption="Shareholding" />
      <section className="space-y-2">
        <h3 className="text-xs uppercase tracking-wide text-muted">
          Governance events
          {isRecord(governance) && governance.last_checked
            ? ` (last checked ${formatDay(String(governance.last_checked))})`
            : ""}
        </h3>
        {Object.keys(events).length === 0 ? (
          <Empty>None recorded.</Empty>
        ) : (
          <ul className="space-y-1 text-sm">
            {Object.entries(events).map(([id, e]) => (
              <li key={id}>
                <span className="text-down">▼</span> {formatDay(String(e.date))} {cell(e.type)}{" "}
                <span className="text-muted">
                  {cell(e.note)} ({cell(e.source)})
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

// --- News --------------------------------------------------------------------------------

function DatedLinks({ title, rows, empty }: { title: string; rows: Table; empty: string }) {
  const entries = Object.entries(rows).sort(([, a], [, b]) => String(b.date).localeCompare(String(a.date)));
  return (
    <section className="space-y-2">
      <h3 className="text-xs uppercase tracking-wide text-muted">{title}</h3>
      {entries.length === 0 ? (
        <Empty>{empty}</Empty>
      ) : (
        <ul className="space-y-1 text-sm">
          {entries.map(([id, r]) => (
            <li key={id}>
              <span className="font-mono text-xs text-muted">{formatDay(String(r.date ?? ""))}</span>{" "}
              {typeof r.url === "string" ? (
                <a href={r.url} target="_blank" rel="noopener noreferrer" className="underline">
                  {cell(r.title ?? r.type)}
                </a>
              ) : (
                cell(r.title ?? r.type)
              )}{" "}
              <span className="text-xs text-muted">{cell(r.publisher ?? r.category ?? r.period)}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export function NewsTab({ view }: { view: CouncilView }) {
  const news = section(view, "news");
  const digests = asTable(isRecord(news) ? news.digests : undefined);
  const results = section(view, "calendar", "results");
  return (
    <div className="space-y-6">
      <p className="text-xs text-muted">Stored as summaries and links only.</p>
      {Object.keys(digests).length > 0 && (
        <section className="space-y-2">
          <h3 className="text-xs uppercase tracking-wide text-muted">Daily digests</h3>
          <ul className="space-y-1 text-sm">
            {Object.entries(digests)
              .sort(([a], [b]) => b.localeCompare(a))
              .map(([day, d]) => (
                <li key={day}>
                  <span className="font-mono text-xs text-muted">{day.slice(3)}</span> {cell(d.summary)}
                </li>
              ))}
          </ul>
        </section>
      )}
      <DatedLinks
        title="News"
        rows={asTable(isRecord(news) ? news.items : undefined)}
        empty="No news items in the pack window."
      />
      <DatedLinks title="Exchange filings" rows={asTable(section(view, "filings"))} empty="No filings in the pack window." />
      <DatedLinks title="Documents" rows={asTable(section(view, "documents"))} empty="No documents." />
      {isRecord(results) && <KeyValues data={results} caption="Results calendar" />}
    </div>
  );
}

// --- Financials --------------------------------------------------------------------------

export function FinancialsTab({ view }: { view: CouncilView }) {
  const price = section(view, "price");
  const factors = section(view, "factors");
  return (
    <div className="space-y-6">
      {isRecord(price) && <KeyValues data={price} caption="Price and valuation (price changes, not total returns)" />}
      <PeriodTable table={asTable(section(view, "financials", "annual"))} caption="Annual" />
      <PeriodTable table={asTable(section(view, "financials", "quarterly"))} caption="Quarterly" />
      {isRecord(factors) && (
        <div className="space-y-4">
          {isRecord(factors.family_score) && (
            <KeyValues data={factors.family_score} caption="Factor family scores (0 to 100)" />
          )}
          {isRecord(factors.percentile) && (
            <KeyValues data={factors.percentile} caption="Factor percentiles within the industry" />
          )}
        </div>
      )}
    </div>
  );
}

export function TabBody({ view, tab }: { view: CouncilView; tab: string }) {
  switch (tab) {
    case "evidence":
      return <EvidenceTab view={view} />;
    case "peers":
      return <PeersTab view={view} />;
    case "management":
      return <ManagementTab view={view} />;
    case "news":
      return <NewsTab view={view} />;
    case "financials":
      return <FinancialsTab view={view} />;
    default:
      return <DebateTab view={view} />;
  }
}

