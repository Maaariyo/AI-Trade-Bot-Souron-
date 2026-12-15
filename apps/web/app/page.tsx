import { Suspense } from "react";

import { Alerts } from "@/components/alerts";
import { ApiStatus } from "@/components/api-status";
import { screenFor } from "@/lib/routes";

export default function DashboardPage() {
  const screen = screenFor("/");
  return (
    <section className="space-y-6">
      <header className="space-y-1">
        <h1 className="text-2xl font-semibold tracking-tight">{screen.label}</h1>
        <p className="text-muted">{screen.summary}</p>
      </header>
      <div className="space-y-2">
        <h2 className="text-sm font-medium uppercase tracking-wide text-muted">Alerts</h2>
        <Suspense fallback={<p className="text-sm text-muted">Checking alerts…</p>}>
          <Alerts />
        </Suspense>
      </div>
      <div className="space-y-2">
        <h2 className="text-sm font-medium uppercase tracking-wide text-muted">System</h2>
        <Suspense fallback={<p className="text-sm text-muted">Checking the API…</p>}>
          <ApiStatus />
        </Suspense>
      </div>
      <p className="rounded-md border border-line px-3 py-2 text-sm text-muted">
        The Nifty 50 and Nifty 500 panels, the sector heatmap, today&apos;s verdicts by conviction and watchlist
        changes are not built yet.
      </p>
    </section>
  );
}
