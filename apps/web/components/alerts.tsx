import Link from "next/link";
import { connection } from "next/server";

import { apiGet } from "@/lib/api";
import { formatIST } from "@/lib/format";
import { type Alert, type NightlyRun, type SettingsView, statusText, statusTone, toneClass, usd } from "@/lib/runs";

const LABEL: Record<string, string> = {
  nightly_skipped: "Nightly run skipped",
  nightly_failed: "Nightly run failed",
  cost_cap_hit: "Cost cap hit",
  council_not_configured: "Council not configured",
  kite_not_connected: "Kite not connected",
  rating_flip: "Rating flips",
  no_consensus: "NO CONSENSUS",
  backup_stale: "Backups stopped",
};

/** The dashboard's alerts, the Connect Kite banner and last night's run. Render inside
 * <Suspense>: it reads at request time. */
export async function Alerts() {
  await connection();
  const [alerts, settings, nightly] = await Promise.all([
    apiGet<Alert[]>("/alerts"),
    apiGet<SettingsView>("/settings"),
    apiGet<NightlyRun[]>("/runs/nightly?limit=1"),
  ]);
  if (alerts === null) return <p className="text-sm text-down">▼ The API is unreachable.</p>;
  const kiteMissing = settings?.kite.price_source === "kite" && !settings.kite.connected;
  const last = nightly?.[0];
  return (
    <div className="space-y-3">
      {settings?.kill_switch.on && (
        <p role="alert" className="rounded-md border border-down px-3 py-2 text-sm text-down">
          ▼ The kill switch is on: no council runs until it is turned off in{" "}
          <Link href="/settings" className="underline">
            Settings
          </Link>
          .
        </p>
      )}
      {kiteMissing && (
        <p role="alert" className="rounded-md border border-down px-3 py-2 text-sm">
          <span className="text-down">▼ Kite is not connected today.</span> Tonight&apos;s run is skipped without a
          login.{" "}
          <Link href="/settings" className="underline">
            Connect Kite
          </Link>
        </p>
      )}
      {alerts.length === 0 ? (
        <p className="text-sm text-muted">No open alerts.</p>
      ) : (
        <ul className="space-y-2">
          {alerts.map((a) => (
            <li key={a.kind} className="rounded-md border border-line px-3 py-2 text-sm">
              <span className="font-medium text-down">▼ {LABEL[a.kind] ?? a.kind.replaceAll("_", " ")}</span>{" "}
              <span className="text-xs text-muted">{formatIST(new Date(a.created_at))}</span>
              <div>{a.message}</div>
            </li>
          ))}
        </ul>
      )}
      {last && (
        <p className="text-sm">
          Last nightly run ({last.ist_date}):{" "}
          <span className={toneClass(statusTone(last.status))}>{statusText(last.status)}</span>, {last.done} of{" "}
          {last.selected} stocks, {usd(last.cost_usd)}
          {last.deferred > 0 && <span className="text-down">, {last.deferred} deferred by the cap</span>}.{" "}
          <Link href={`/runs?nightly=${last.id}`} className="text-muted hover:text-fg">
            Details
          </Link>
        </p>
      )}
    </div>
  );
}
