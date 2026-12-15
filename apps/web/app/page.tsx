import { Suspense } from "react";

import { Alerts } from "@/components/alerts";
import { ApiStatus } from "@/components/api-status";
import { DashboardPanels } from "@/components/dashboard";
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
      <Suspense fallback={<p className="text-sm text-muted">Loading markets and verdicts…</p>}>
        <DashboardPanels />
      </Suspense>
      <div className="space-y-2">
        <h2 className="text-sm font-medium uppercase tracking-wide text-muted">System</h2>
        <Suspense fallback={<p className="text-sm text-muted">Checking the API…</p>}>
          <ApiStatus />
        </Suspense>
      </div>
    </section>
  );
}
