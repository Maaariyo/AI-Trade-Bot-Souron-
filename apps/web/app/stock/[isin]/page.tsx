import Link from "next/link";
import { connection } from "next/server";
import { Suspense } from "react";

import { DISCLAIMER } from "@/components/disclaimer";
import { apiGet } from "@/lib/api";
import { type CouncilView, TABS, tabOf } from "@/lib/council";
import { isValidIsin } from "@/lib/isin";
import type { Analog } from "@/lib/track";

import { CouncilActions } from "./council-actions";
import { TabBody } from "./tabs";
import { AgentStrip, BottomRow, Footer, Header, VerdictCard } from "./verdict";

type Props = PageProps<"/stock/[isin]">;

function one(x: string | string[] | undefined): string | undefined {
  return Array.isArray(x) ? x[0] : x;
}

async function Council({ params, searchParams }: Props) {
  await connection();
  const isin = decodeURIComponent((await params).isin).trim().toUpperCase();
  const query = await searchParams;
  if (!isValidIsin(isin)) {
    return <p className="text-sm text-down">▼ {isin} is not a valid ISIN.</p>;
  }
  const run = one(query.run);
  const [view, watchlist] = await Promise.all([
    apiGet<CouncilView>(run && /^\d+$/.test(run) ? `/council/runs/${run}` : `/council/${isin}/latest`),
    apiGet<{ isin: string }[]>("/watchlist"),
  ]);
  if (view === null || view.isin !== isin) {
    return (
      <div className="space-y-2 text-sm">
        <p className="font-mono">ISIN {isin}</p>
        <p className="text-muted">
          No council verdict for this stock yet, or the API is unreachable. Queue a run here, or run{" "}
          <code>make council ISIN={isin}</code> (docs/DATA.md).
        </p>
        <CouncilActions isin={isin} watched={watchlist?.some((w) => w.isin === isin) ?? false} />
        <p className="text-xs text-muted">{DISCLAIMER}</p>
      </div>
    );
  }
  const analog = await apiGet<Analog>(`/backtest/analog/${isin}?as_of=${view.as_of}`);
  const tab = tabOf(query.tab);
  const base = run ? `?run=${run}&` : "?";
  return (
    <div className="space-y-6">
      <Header view={view} />
      <div className="grid gap-6 md:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <VerdictCard
          view={view}
          watched={watchlist?.some((w) => w.isin === isin) ?? false}
          analog={analog}
        />
        <AgentStrip view={view} />
      </div>
      <nav aria-label="Council tabs" className="overflow-x-auto border-b border-line">
        <ul className="flex gap-1 text-sm">
          {TABS.map((t) => (
            <li key={t.id} className="shrink-0">
              <Link
                href={`/stock/${isin}${base}tab=${t.id}`}
                aria-current={t.id === tab ? "page" : undefined}
                className={`block border-b-2 px-3 py-2 ${
                  t.id === tab ? "border-fg font-medium" : "border-transparent text-muted hover:text-fg"
                }`}
                scroll={false}
              >
                {t.label}
              </Link>
            </li>
          ))}
        </ul>
      </nav>
      <section aria-label={`${tab} tab`} data-testid={`tab-${tab}`}>
        <TabBody view={view} tab={tab} />
      </section>
      <BottomRow view={view} />
      <Footer view={view} />
    </div>
  );
}

export default function StockCouncilPage(props: Props) {
  return (
    <Suspense fallback={<p className="text-sm text-muted">Loading the council verdict…</p>}>
      <Council {...props} />
    </Suspense>
  );
}
