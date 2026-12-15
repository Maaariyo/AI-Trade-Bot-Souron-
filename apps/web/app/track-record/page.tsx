import Link from "next/link";
import { connection } from "next/server";
import { Suspense } from "react";

import { Disclaimer } from "@/components/disclaimer";
import { apiGet } from "@/lib/api";
import { formatIST } from "@/lib/format";
import { toneClass } from "@/lib/runs";
import {
  type Backtest,
  type Bin,
  type ObservationPage,
  type Report,
  type TStat,
  type TrackRecord,
  STAGE_LABEL,
  agentLabel,
  arrowed,
  barFill,
  costText,
  pageHref,
  pct,
  share,
  signTone,
  tText,
  variantLabel,
} from "@/lib/track";

type Props = PageProps<"/track-record">;

const th = "px-2 py-1 text-left font-normal text-muted";
const thr = "px-2 py-1 text-right font-normal text-muted";
const td = "px-2 py-1 align-top";
const tdr = "px-2 py-1 align-top text-right tabular-nums";
const h2 = "text-sm font-medium uppercase tracking-wide text-muted";
const PAGE = 50;
const ACTIONS = [
  "BUY",
  "ACCUMULATE",
  "HOLD",
  "REDUCE",
  "AVOID",
  "NO CONSENSUS",
];

function Signed({
  x,
  f = pct,
}: {
  x: number | null | undefined;
  f?: (x: number | null | undefined) => string;
}) {
  return <span className={toneClass(signTone(x))}>{f(x)}</span>;
}

function Ic({ x }: { x: number | null | undefined }) {
  return <Signed x={x} f={(v) => arrowed(v)} />;
}

function T({ t }: { t: TStat | null | undefined }) {
  return (
    <span className="text-muted">
      {tText(t)}
      {t && t.lag > 0 && ` (Newey-West, lag ${t.lag})`}
      {t && ` · ${t.n} dates`}
    </span>
  );
}

function Section({
  id,
  title,
  children,
}: {
  id: string;
  title: string;
  children: React.ReactNode;
}) {
  return (
    <section aria-labelledby={id} className="space-y-3">
      <h2 id={id} className={h2}>
        {title}
      </h2>
      {children}
    </section>
  );
}

function DateBar({ r }: { r: Report }) {
  const dc = r.date_count;
  const fill = barFill(dc.counted, dc.bar);
  const interim = barFill(dc.interim_at, dc.bar);
  return (
    <div className="space-y-2 rounded-md border border-line p-3">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="text-3xl font-semibold tabular-nums">
          {dc.counted}{" "}
          <span className="text-lg text-muted">of {dc.bar} dates</span>
        </span>
        <span className="text-sm">{STAGE_LABEL[dc.stage]}</span>
      </div>
      <div
        role="meter"
        aria-label="Monthly evaluation dates counted"
        aria-valuemin={0}
        aria-valuemax={dc.bar}
        aria-valuenow={dc.counted}
        className="relative h-2 w-full overflow-hidden rounded-full bg-line"
      >
        <div
          className="h-full rounded-full bg-fg"
          style={{ width: `${fill}%` }}
        />
        <div
          className="absolute top-0 h-full w-0.5 bg-bg"
          style={{ left: `${interim}%` }}
          title={`Interim read at ${dc.interim_at} dates`}
        />
      </div>
      <p className="text-sm">{dc.reading}</p>
      <p className="text-xs text-muted">
        A date counts once at least the minimum number of names have C, S and a
        finished 1-month outcome. Interim read at {dc.interim_at} dates,
        decision at {dc.bar}. {dc.pending} observation
        {dc.pending === 1 ? "" : "s"} still inside their first month.
      </p>
    </div>
  );
}

function Primary({ r }: { r: Report }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[40rem] text-sm">
        <thead>
          <tr className="border-b border-line">
            <th className={th}>Horizon</th>
            <th className={thr}>Dates</th>
            <th className={thr}>Mean IC of C (council)</th>
            <th className={thr}>Mean IC of S (factor)</th>
            <th className={thr}>Incremental IC (C − S)</th>
            <th className={th}>Paired t</th>
          </tr>
        </thead>
        <tbody>
          {(["1m", "3m"] as const).map((h) => {
            const p = r.primary[h];
            return (
              <tr key={h} className="border-b border-line/50">
                <td className={td}>
                  {h === "1m" ? "1 month (primary)" : "3 months (secondary)"}
                </td>
                <td className={tdr}>{p.dates}</td>
                <td className={tdr}>
                  <Ic x={p.mean_ic_c} />
                </td>
                <td className={tdr}>
                  <Ic x={p.mean_ic_s} />
                </td>
                <td className={tdr}>
                  <Ic x={p.diff.mean} />
                </td>
                <td className={td}>
                  <T t={p.diff} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function PerDate({ r }: { r: Report }) {
  if (r.per_date.length === 0)
    return <p className="text-sm text-muted">No evaluation dates yet.</p>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[60rem] text-sm">
        <thead>
          <tr className="border-b border-line">
            <th className={th}>Evaluation date</th>
            <th className={thr}>Names</th>
            <th className={thr}>Scored (1M)</th>
            <th className={thr}>IC of C</th>
            <th className={thr}>IC of S</th>
            <th className={thr}>C − S</th>
            <th className={th}>Counts</th>
            <th className={thr}>BUY + ACC basket</th>
            <th className={thr}>Top {r.baskets.top_n} factor</th>
            <th className={thr}>Nifty 500 TRI</th>
          </tr>
        </thead>
        <tbody>
          {[...r.per_date].reverse().map((d) => {
            const m = d["1m"];
            const b = d.baskets;
            return (
              <tr key={d.eval_date} className="border-b border-line/50">
                <td className={td}>{d.eval_date}</td>
                <td className={tdr}>{d.names}</td>
                <td className={tdr}>{m.scored}</td>
                <td className={tdr}>
                  <Ic x={m.ic_c} />
                </td>
                <td className={tdr}>
                  <Ic x={m.ic_s} />
                </td>
                <td className={tdr}>
                  <Ic x={m.diff} />
                </td>
                <td className={td}>
                  {m.counted ? "✓ yes" : <span className="text-muted">no</span>}
                </td>
                <td className={tdr}>
                  <Signed x={b?.council} />
                  {b && b.council_n > 0 && (
                    <span className="text-xs text-muted"> ({b.council_n})</span>
                  )}
                </td>
                <td className={tdr}>
                  <Signed x={b?.top} />
                </td>
                <td className={tdr}>
                  <Signed x={b?.tri} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Baskets({ r }: { r: Report }) {
  const b = r.baskets;
  const rows: [string, number | null, number][] = [
    ["BUY + ACCUMULATE, equal weight", b.mean.council, b.cumulative.council],
    [`Top ${b.top_n} factor names, equal weight`, b.mean.top, b.cumulative.top],
    ["Nifty 500 TRI", b.mean.tri, b.cumulative.tri],
  ];
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full min-w-[36rem] text-sm">
          <thead>
            <tr className="border-b border-line">
              <th className={th}>Basket (net of costs)</th>
              <th className={thr}>Mean month</th>
              <th className={thr}>Cumulative</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(([label, mean, cum]) => (
              <tr key={label} className="border-b border-line/50">
                <td className={td}>{label}</td>
                <td className={tdr}>
                  <Signed x={mean} />
                </td>
                <td className={tdr}>
                  <Signed x={b.dates ? cum : null} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-sm">
        Council basket minus TRI: <Signed x={b.council_minus_tri.mean} /> a
        month, <T t={b.council_minus_tri} />. Minus the top {b.top_n}:{" "}
        <Signed x={b.council_minus_top.mean} /> a month,{" "}
        <T t={b.council_minus_top} />.
      </p>
      <p className="text-xs text-muted">
        Over {b.dates} month{b.dates === 1 ? "" : "s"} where all three baskets
        finished. {b.dates_without_council_basket} month
        {b.dates_without_council_basket === 1 ? " had" : "s had"} no BUY or
        ACCUMULATE call and{" "}
        {b.dates_without_council_basket === 1 ? "is" : "are"} left out.
      </p>
    </div>
  );
}

function Bands({ r }: { r: Report }) {
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full min-w-[56rem] text-sm">
          <thead>
            <tr className="border-b border-line">
              <th className={th}>Action</th>
              <th className={thr}>n (1M)</th>
              <th className={thr}>Hit rate</th>
              <th className={thr}>Beat TRI</th>
              <th className={thr}>Mean excess</th>
              <th className={thr}>Median excess</th>
              <th className={thr}>n (3M)</th>
              <th className={thr}>Hit rate 3M</th>
              <th className={thr}>Mean excess 3M</th>
            </tr>
          </thead>
          <tbody>
            {r.bands.map((b) => (
              <tr key={b.action} className="border-b border-line/50">
                <td className={td}>{b.action}</td>
                <td className={tdr}>{b["1m"].n}</td>
                <td className={tdr}>{share(b["1m"].hit_rate)}</td>
                <td className={tdr}>{share(b["1m"].share_beating_tri)}</td>
                <td className={tdr}>
                  <Signed x={b["1m"].mean_excess} />
                </td>
                <td className={tdr}>
                  <Signed x={b["1m"].median_excess} />
                </td>
                <td className={tdr}>{b["3m"].n}</td>
                <td className={tdr}>{share(b["3m"].hit_rate)}</td>
                <td className={tdr}>
                  <Signed x={b["3m"].mean_excess} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-xs text-muted">
        Excess is net total return minus the Nifty 500 TRI over the same window.
        A hit is a call in the right direction (BUY and ACCUMULATE beat the TRI;
        REDUCE and AVOID trail it). HOLD and NO CONSENSUS make no directional
        call, so they have no hit rate.
      </p>
    </div>
  );
}

function Bins({ bins, label }: { bins: Bin[]; label: string }) {
  if (bins.length === 0) return null;
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[28rem] text-xs">
        <thead>
          <tr className="border-b border-line">
            <th className={th}>{label}</th>
            <th className={thr}>n</th>
            <th className={thr}>Mean stated</th>
            <th className={thr}>Observed hit rate</th>
          </tr>
        </thead>
        <tbody>
          {bins.map((b) => (
            <tr key={b.lo} className="border-b border-line/50">
              <td className={td}>
                {b.lo.toFixed(1)}–{b.hi.toFixed(1)}
              </td>
              <td className={tdr}>{b.n}</td>
              <td className={tdr}>
                {b.mean_forecast === null ? "—" : b.mean_forecast.toFixed(2)}
              </td>
              <td className={tdr}>{share(b.hit_rate)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Calibration({ r }: { r: Report }) {
  const b = r.brier;
  const c = r.calibration;
  return (
    <div className="grid gap-6 lg:grid-cols-2">
      <div className="min-w-0 space-y-2">
        <h3 className="font-medium">Verdict confidence Q (Brier score)</h3>
        <p className="text-sm">
          Brier {b.brier === null ? "—" : b.brier.toFixed(3)} on {b.n}{" "}
          directional verdict{b.n === 1 ? "" : "s"}. A constant forecast at the
          base rate ({share(b.base_rate)}) would score{" "}
          {b.reference === null ? "—" : b.reference.toFixed(3)}; lower is
          better.
        </p>
        <Bins bins={b.bins} label="Q" />
      </div>
      <div className="min-w-0 space-y-2">
        <h3 className="font-medium">
          Analysts&apos; stated confidence (pooled logistic)
        </h3>
        <p className="text-sm">
          {c.pooled.n} analyst outcomes, hit rate {share(c.pooled.hit_rate)}.{" "}
          {c.pooled.fit
            ? `P(hit) = 1 / (1 + e^-(${c.pooled.fit.a.toFixed(2)} + ${c.pooled.fit.b.toFixed(2)} × c))${c.pooled.fit.converged ? "" : " (did not converge)"}.`
            : `Needs ${c.pooled.needs} more outcomes for a fit.`}
        </p>
        <Bins bins={c.pooled.bins} label="Stated c" />
        <div className="overflow-x-auto">
          <table className="w-full min-w-[28rem] text-xs">
            <thead>
              <tr className="border-b border-line">
                <th className={th}>Analyst</th>
                <th className={thr}>Outcomes</th>
                <th className={thr}>Hit rate</th>
                <th className={thr}>Mean c</th>
                <th className={th}>Own fit</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(c.per_agent).map(([agent, row]) => (
                <tr key={agent} className="border-b border-line/50">
                  <td className={td}>{agentLabel(agent)}</td>
                  <td className={tdr}>{row.n}</td>
                  <td className={tdr}>{share(row.hit_rate)}</td>
                  <td className={tdr}>
                    {row.mean_confidence === null
                      ? "—"
                      : row.mean_confidence.toFixed(2)}
                  </td>
                  <td className={td}>
                    {row.fit
                      ? `a ${row.fit.a.toFixed(2)}, b ${row.fit.b.toFixed(2)}`
                      : `after ${c.min_per_agent} (needs ${row.needs})`}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="text-xs text-muted">
          Reported only. Calibrated confidence does not feed back into verdicts:
          SPEC allows that once each analyst has {c.min_per_agent} outcomes, and
          the change would be made in aggregate.py by the owner.
        </p>
      </div>
    </div>
  );
}

function Ablations({ r }: { r: Report }) {
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full min-w-[56rem] text-sm">
          <thead>
            <tr className="border-b border-line">
              <th className={th}>Variant</th>
              <th className={thr}>Dates</th>
              <th className={thr}>Mean IC</th>
              <th className={thr}>Council IC, same names</th>
              <th className={thr}>Δ vs council</th>
              <th className={th}>Paired t</th>
              <th className={th}>Reading</th>
            </tr>
          </thead>
          <tbody>
            {r.ablations.map((a) => (
              <tr key={a.variant} className="border-b border-line/50">
                <td className={td}>{variantLabel(a.variant)}</td>
                <td className={tdr}>{a.dates}</td>
                <td className={tdr}>
                  <Ic x={a.mean_ic} />
                </td>
                <td className={tdr}>
                  <Ic x={a.mean_ic_council} />
                </td>
                <td className={tdr}>{a.diff ? <Ic x={a.diff.mean} /> : "—"}</td>
                <td className={td}>
                  {a.diff ? (
                    <span className="text-muted">{tText(a.diff)}</span>
                  ) : (
                    "—"
                  )}
                </td>
                <td className={`${td} text-xs`}>{a.reading ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-xs text-muted">
        1-month IC on the dates that count. Each variant is compared with the
        full council on the same names and dates: a negative Δ means the variant
        ranks worse. Cut any agent or round that adds no IC; the council-off
        line matters most, since a council that cannot beat the free screen is
        paying tokens for theatre.
      </p>
    </div>
  );
}

function Observations({
  page,
  query,
}: {
  page: ObservationPage;
  query: { date?: string; action?: string; offset: number };
}) {
  return (
    <div className="space-y-2">
      <form
        method="get"
        action="/track-record#observations"
        className="flex flex-wrap items-end gap-2 text-sm"
      >
        <label className="space-y-1">
          <span className="block text-xs text-muted">Evaluation date</span>
          <select
            name="date"
            defaultValue={query.date ?? ""}
            className="rounded border border-line bg-bg px-2 py-1"
          >
            <option value="">All</option>
            {page.eval_dates.map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
        </label>
        <label className="space-y-1">
          <span className="block text-xs text-muted">Action</span>
          <select
            name="action"
            defaultValue={query.action ?? ""}
            className="rounded border border-line bg-bg px-2 py-1"
          >
            <option value="">All</option>
            {ACTIONS.map((a) => (
              <option key={a} value={a}>
                {a}
              </option>
            ))}
          </select>
        </label>
        <button
          type="submit"
          className="rounded border border-line px-3 py-1 hover:bg-line"
        >
          Filter
        </button>
      </form>
      {page.items.length === 0 ? (
        <p className="text-sm text-muted">
          No observations{query.date || query.action ? " match" : " yet"}.
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[60rem] text-sm">
            <thead>
              <tr className="border-b border-line">
                <th className={th}>Date</th>
                <th className={th}>Stock</th>
                <th className={th}>Action</th>
                <th className={thr}>C</th>
                <th className={thr}>Q</th>
                <th className={thr}>S</th>
                <th className={thr}>1M net</th>
                <th className={thr}>1M excess</th>
                <th className={thr}>3M excess</th>
                <th className={th}>Verdict</th>
              </tr>
            </thead>
            <tbody>
              {page.items.map((o) => (
                <tr
                  key={`${o.eval_date}-${o.isin}`}
                  className="border-b border-line/50"
                >
                  <td className={td}>{o.eval_date}</td>
                  <td className={td}>
                    <Link href={`/stock/${o.isin}`} className="hover:underline">
                      {o.name ?? o.isin}
                    </Link>
                    <div className="text-xs text-muted">
                      {o.nse_symbol ?? o.isin}
                    </div>
                  </td>
                  <td className={td}>{o.action}</td>
                  <td className={tdr}>
                    <Signed x={o.conviction} f={(v) => arrowed(v, 0)} />
                  </td>
                  <td className={tdr}>
                    {o.confidence === null ? "—" : o.confidence.toFixed(2)}
                  </td>
                  <td className={tdr}>
                    {o.composite === null
                      ? "not ranked"
                      : o.composite.toFixed(1)}
                  </td>
                  <td className={tdr}>
                    {o.ret_1m === null ? (
                      <span className="text-muted">pending</span>
                    ) : (
                      <Signed x={o.ret_1m} />
                    )}
                  </td>
                  <td className={tdr}>
                    {o.excess_1m === null ? "—" : <Signed x={o.excess_1m} />}
                  </td>
                  <td className={tdr}>
                    {o.excess_3m === null ? "—" : <Signed x={o.excess_3m} />}
                  </td>
                  <td className={`${td} text-xs`}>
                    <Link
                      href={`/audit?run=${o.council_run_id}`}
                      className="text-muted hover:text-fg"
                    >
                      run {o.council_run_id} · {o.verdict_as_of}
                    </Link>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="flex gap-4 text-sm">
        {query.offset > 0 && (
          <Link
            href={pageHref(query, Math.max(0, query.offset - PAGE))}
            className="text-muted hover:text-fg"
          >
            ← Newer
          </Link>
        )}
        {query.offset + PAGE < page.total && (
          <Link
            href={pageHref(query, query.offset + PAGE)}
            className="text-muted hover:text-fg"
          >
            Older →
          </Link>
        )}
        <span className="text-muted">
          {page.total} observation{page.total === 1 ? "" : "s"}
        </span>
      </div>
    </div>
  );
}

function FactorBacktest({ bt }: { bt: Backtest | null }) {
  if (!bt || !bt.run || !bt.summary) {
    return (
      <p className="text-sm text-muted">
        No factor backtest yet. It runs on Saturday mornings, or now with{" "}
        <code>make backtest</code>.
        {bt?.last_failure && (
          <span className="text-down">
            {" "}
            ▼ Last attempt failed: {bt.last_failure.error}
          </span>
        )}
      </p>
    );
  }
  const s = bt.summary;
  const roll = s.rolling;
  return (
    <div className="space-y-3">
      <p className="text-sm">
        {bt.dates} monthly dates, {bt.first_date} to {bt.last_date};{" "}
        {bt.observations.toLocaleString("en-IN")} stock-months; costs{" "}
        {costText(bt.costs)}. Run {bt.run.id},{" "}
        {bt.run.finished_at ? formatIST(new Date(bt.run.finished_at)) : "—"}.
      </p>
      {bt.survivorship_bias && (
        <p className="rounded-md border border-line p-2 text-sm">
          ⚠ Survivorship bias: there is no licensed source of delisted price
          history (decision D5), so stocks that stopped trading are included
          only where their prices were stored ({bt.delisted_ranked} delisted
          name
          {bt.delisted_ranked === 1 ? " was" : "s were"} ranked). Returns are
          likely flattered.
        </p>
      )}
      {bt.benchmark_approximate && (
        <p className="text-sm">
          ⚠ Benchmark is the approximate TRI (price index plus published
          dividend yield).
        </p>
      )}
      <p className="text-sm">
        Top decile beat the bottom decile in {roll.top_beat_bottom} of{" "}
        {roll.windows} rolling {roll.months}-month windows ({share(roll.share)};
        pass bar {share(roll.pass_share)}):{" "}
        {roll.windows === 0 ? (
          <span className="text-muted">not enough months yet</span>
        ) : roll.passed ? (
          <span className="text-up">▲ passed</span>
        ) : (
          <span className="text-down">▼ not passed</span>
        )}
        . Top-minus-bottom spread <Signed x={s.spread.mean} /> a month,{" "}
        <T t={s.spread} />.
      </p>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[56rem] text-sm">
          <thead>
            <tr className="border-b border-line">
              <th className={th}>Decile of S</th>
              <th className={thr}>n (1M)</th>
              <th className={thr}>Mean 1M net</th>
              <th className={thr}>Mean 1M excess</th>
              <th className={thr}>Beat TRI</th>
              <th className={thr}>3M median excess (IQR)</th>
              <th className={thr}>6M median excess (IQR)</th>
            </tr>
          </thead>
          <tbody>
            {[...s.deciles["1m"]].reverse().map((d) => {
              const a = s.analog[String(d.decile)];
              return (
                <tr key={d.decile} className="border-b border-line/50">
                  <td className={td}>
                    {d.decile === 10
                      ? "10 (best)"
                      : d.decile === 1
                        ? "1 (worst)"
                        : d.decile}
                  </td>
                  <td className={tdr}>{d.n}</td>
                  <td className={tdr}>
                    <Signed x={d.mean_return} />
                  </td>
                  <td className={tdr}>
                    <Signed x={d.mean_excess} />
                  </td>
                  <td className={tdr}>{share(d.share_beating_tri)}</td>
                  {(["3m", "6m"] as const).map((h) => (
                    <td key={h} className={tdr}>
                      <Signed x={a?.[h].median} />
                      {a && a[h].n > 0 && (
                        <span className="text-xs text-muted">
                          {" "}
                          ({pct(a[h].p25, 1).replace(/[▲▼] /, "")} to{" "}
                          {pct(a[h].p75, 1).replace(/[▲▼] /, "")})
                        </span>
                      )}
                    </td>
                  ))}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="text-xs text-muted">
        Point in time: each month the screen is recomputed as of the previous
        close, with fundamentals filtered by their available-from date and
        status and surveillance as they were then
        {bt.status_history_from
          ? ` (status history starts ${bt.status_history_from}; earlier dates assume active, no surveillance)`
          : ""}
        . The 3- and 6-month columns are the historical analog the Stock Council
        page shows.
      </p>
    </div>
  );
}

async function Body({ searchParams }: Props) {
  await connection();
  const q = await searchParams;
  const one = (v: string | string[] | undefined) =>
    (Array.isArray(v) ? v[0] : v) || undefined;
  const query = {
    date: one(q.date),
    action: one(q.action),
    offset: Math.max(0, Number(one(q.offset) ?? 0) || 0),
  };
  const params = new URLSearchParams({
    limit: String(PAGE),
    offset: String(query.offset),
  });
  if (query.date) params.set("eval_date", query.date);
  if (query.action) params.set("action", query.action);
  const [tr, page, bt] = await Promise.all([
    apiGet<TrackRecord>("/track-record"),
    apiGet<ObservationPage>(`/track-record/observations?${params}`),
    apiGet<Backtest>("/backtest"),
  ]);
  if (!tr)
    return (
      <p className="text-sm text-down">
        ▼ The API is unreachable, so the track record cannot load.
      </p>
    );
  const r = tr.report;
  return (
    <div className="space-y-8">
      <p className="text-xs text-muted">
        {tr.run
          ? `Snapshot ${tr.run.id}, refreshed ${tr.run.finished_at ? formatIST(new Date(tr.run.finished_at)) : "—"}, data to ${tr.as_of}.`
          : "No snapshot yet: the worker refreshes it every morning at 07:30 IST, or run make track-record."}
        {tr.last_failure && (
          <span className="text-down">
            {" "}
            ▼ The latest refresh failed: {tr.last_failure.error}
          </span>
        )}
      </p>
      {r && (
        <>
          <Section id="bar" title="Dates against the 24-date bar">
            <DateBar r={r} />
          </Section>
          <Section
            id="primary"
            title="Council against the factor screen, same names and dates"
          >
            <Primary r={r} />
            <p className="text-xs text-muted">
              Spearman IC of conviction C and of the factor composite S against
              forward excess total return, per evaluation date and averaged.
              Entry at the evaluation date&apos;s open after the previous close,
              exit at the close before the next evaluation date; costs{" "}
              {costText(r.costs)}.
              {r.benchmark_approximate &&
                " ⚠ The benchmark is the approximate TRI."}
            </p>
          </Section>
          <Section id="per-date" title="Per evaluation date">
            <PerDate r={r} />
          </Section>
          <Section
            id="baskets"
            title="Does it make money: equal-weight baskets after costs"
          >
            <Baskets r={r} />
          </Section>
          <Section id="bands" title="Hit rate and excess return by action band">
            <Bands r={r} />
          </Section>
          <Section id="calibration" title="Calibration">
            <Calibration r={r} />
          </Section>
          <Section id="ablations" title="Ablations">
            <Ablations r={r} />
          </Section>
        </>
      )}
      <Section id="observations" title="Every verdict and what happened next">
        {page ? (
          <Observations page={page} query={query} />
        ) : (
          <p className="text-sm text-muted">Unavailable.</p>
        )}
      </Section>
      <Section id="backtest" title="Factor backtest">
        <FactorBacktest bt={bt} />
      </Section>
    </div>
  );
}

export default function TrackRecordPage(props: Props) {
  return (
    <section className="space-y-6">
      <header className="space-y-2">
        <h1 className="text-2xl font-semibold tracking-tight">Track record</h1>
        <p className="text-muted">
          Paper trading from launch. Each month counts each stock&apos;s latest
          verdict once, and judges the council against the free factor screen on
          the same stocks. The LLMs are never backtested: they already know
          events up to June 2026.
        </p>
        <Disclaimer />
      </header>
      <Suspense
        fallback={
          <p className="text-sm text-muted">Loading the track record…</p>
        }
      >
        <Body {...props} />
      </Suspense>
    </section>
  );
}
