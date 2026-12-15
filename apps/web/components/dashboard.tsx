import Link from "next/link";
import { connection } from "next/server";

import { DISCLAIMER } from "@/components/disclaimer";
import { apiGet } from "@/lib/api";
import {
  type Dashboard,
  type IndexPanel,
  HEAT_LEGEND,
  changeText,
  heatFill,
  heatStep,
  level,
  sectorName,
} from "@/lib/dashboard";
import { toneClass } from "@/lib/runs";
import { arrowed, pct, signTone } from "@/lib/track";

const th = "px-2 py-1 text-left font-normal text-muted";
const thr = "px-2 py-1 text-right font-normal text-muted";
const td = "px-2 py-1 align-top";
const tdr = "px-2 py-1 align-top text-right tabular-nums";
const h2 = "text-sm font-medium uppercase tracking-wide text-muted";

function Move({ x, digits = 2 }: { x: number | null; digits?: number }) {
  return <span className={toneClass(signTone(x))}>{pct(x, digits)}</span>;
}

function IndexTile({ p }: { p: IndexPanel }) {
  const name = p.code === "NIFTY 50" ? "Nifty 50" : "Nifty 500";
  return (
    <div className="space-y-1 rounded-md border border-line p-3">
      <div className="flex items-baseline justify-between gap-2">
        <h3 className="text-sm text-muted">{name}</h3>
        <span className="text-xs text-muted">{p.as_of ?? "no prices yet"}</span>
      </div>
      <p className="text-2xl font-semibold tabular-nums">{level(p.close)}</p>
      <dl className="flex flex-wrap gap-x-4 text-sm">
        {(
          [
            ["1D", p.change_1d],
            ["1M", p.change_1m],
            ["1Y", p.change_1y],
          ] as const
        ).map(([k, v]) => (
          <div key={k} className="flex gap-1">
            <dt className="text-muted">{k}</dt>
            <dd>
              <Move x={v} />
            </dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function Heatmap({ sectors }: { sectors: IndexPanel[] }) {
  const loaded = sectors.filter((s) => s.close !== null);
  if (loaded.length === 0) {
    return (
      <p className="text-sm text-muted">
        No sector index prices yet. They load with the nightly prices (<code>make ingest</code>).
      </p>
    );
  }
  const asOf = loaded[0].as_of;
  return (
    <div className="space-y-2">
      <ul className="grid grid-cols-2 gap-1 sm:grid-cols-3 lg:grid-cols-4" aria-label="Sector indices by today's move">
        {sectors.map((s) => (
          <li
            key={s.code}
            className="rounded-sm p-2"
            style={{ background: s.close === null ? "transparent" : heatFill(heatStep(s.change_1d)) }}
            title={
              s.close === null
                ? `${s.code}: no prices`
                : `${s.code} ${level(s.close)} on ${s.as_of}: 1D ${pct(s.change_1d)}, 1M ${pct(s.change_1m)}, 1Y ${pct(s.change_1y)}`
            }
          >
            <span className="block truncate text-sm">{sectorName(s.code)}</span>
            {s.close === null ? (
              <span className="text-xs text-muted">no prices</span>
            ) : (
              <>
                <span className="block text-sm font-medium tabular-nums">{pct(s.change_1d)}</span>
                <span className="block text-xs tabular-nums">1M {pct(s.change_1m, 1)}</span>
              </>
            )}
          </li>
        ))}
      </ul>
      <ul className="flex flex-wrap gap-1 text-xs" aria-label="Heatmap legend">
        {HEAT_LEGEND.map((l) => (
          <li key={l.step} className="rounded-sm px-1.5 py-0.5" style={{ background: heatFill(l.step) }}>
            {l.label}
          </li>
        ))}
      </ul>
      <p className="text-xs text-muted">
        Price-index moves on {asOf}, best first: past moves, not total returns. Blue is up and red is down; every tile
        also prints its move.
      </p>
    </div>
  );
}

function TodayVerdicts({ d }: { d: Dashboard }) {
  if (d.verdicts.length === 0) {
    return (
      <p className="text-sm text-muted">
        No council verdicts yet. The nightly run makes them; <Link href="/runs" className="underline">/runs</Link>{" "}
        queues one stock.
      </p>
    );
  }
  return (
    <div className="space-y-2">
      <p className="text-xs text-muted">
        {d.verdicts.length} verdict{d.verdicts.length === 1 ? "" : "s"} as of {d.verdicts_as_of}, by conviction.
      </p>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[36rem] text-sm">
          <thead>
            <tr className="border-b border-line">
              <th className={th}>Stock</th>
              <th className={th}>Action</th>
              <th className={thr}>Conviction C</th>
              <th className={thr}>Consensus K</th>
              <th className={thr}>Confidence Q</th>
            </tr>
          </thead>
          <tbody>
            {d.verdicts.map((v) => (
              <tr key={v.isin} className="border-b border-line/50">
                <td className={td}>
                  <Link href={`/stock/${v.isin}`} className="hover:underline">
                    {v.name}
                  </Link>
                  {v.watched && <span className="text-xs text-muted"> ☆ watchlist</span>}
                  <div className="text-xs text-muted">{v.nse_symbol ?? v.isin}</div>
                </td>
                <td className={td}>{v.action}</td>
                <td className={tdr}>
                  <span className={toneClass(signTone(v.conviction))}>{arrowed(v.conviction, 0)}</span>
                </td>
                <td className={tdr}>{v.consensus === null ? "—" : v.consensus.toFixed(2)}</td>
                <td className={tdr}>{v.confidence === null ? "—" : v.confidence.toFixed(2)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Watchlist({ d }: { d: Dashboard }) {
  if (d.watchlist.length === 0) {
    return (
      <p className="text-sm text-muted">
        Your watchlist is empty. Add stocks from their Stock Council page (☆ Watchlist).
      </p>
    );
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[36rem] text-sm">
        <thead>
          <tr className="border-b border-line">
            <th className={th}>Stock</th>
            <th className={th}>Change</th>
            <th className={thr}>C now</th>
            <th className={thr}>Move in C</th>
            <th className={th}>Verdicts</th>
          </tr>
        </thead>
        <tbody>
          {d.watchlist.map((w) => (
            <tr key={w.isin} className="border-b border-line/50">
              <td className={td}>
                <Link href={`/stock/${w.isin}`} className="hover:underline">
                  {w.name}
                </Link>
                <div className="text-xs text-muted">{w.nse_symbol ?? w.isin}</div>
              </td>
              <td className={td}>
                {w.flip ? <span className="font-medium">⇄ {changeText(w)} (flip)</span> : changeText(w)}
              </td>
              <td className={tdr}>
                <span className={toneClass(signTone(w.conviction))}>{arrowed(w.conviction, 0)}</span>
              </td>
              <td className={tdr}>
                <span className={toneClass(signTone(w.conviction_change))}>{arrowed(w.conviction_change, 0)}</span>
              </td>
              <td className={`${td} text-xs text-muted`}>
                {w.as_of ?? "—"}
                {w.previous_as_of && ` · before ${w.previous_as_of}`}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** The dashboard's market and verdict panels. Render inside <Suspense>: it reads at
 * request time. */
export async function DashboardPanels() {
  await connection();
  const d = await apiGet<Dashboard>("/dashboard");
  if (d === null) return <p className="text-sm text-down">▼ The API is unreachable, so the panels cannot load.</p>;
  return (
    <div className="space-y-8">
      <section aria-labelledby="markets" className="space-y-3">
        <h2 id="markets" className={h2}>
          Markets
        </h2>
        <div className="grid gap-3 sm:grid-cols-2">
          {d.indices.map((p) => (
            <IndexTile key={p.code} p={p} />
          ))}
        </div>
        <Heatmap sectors={d.sectors} />
      </section>
      <section aria-labelledby="today" className="space-y-3">
        <h2 id="today" className={h2}>
          Today&apos;s verdicts
        </h2>
        <TodayVerdicts d={d} />
        <p className="text-xs text-muted">{DISCLAIMER}</p>
      </section>
      <section aria-labelledby="watchlist" className="space-y-3">
        <h2 id="watchlist" className={h2}>
          Watchlist changes
        </h2>
        <Watchlist d={d} />
      </section>
    </div>
  );
}
