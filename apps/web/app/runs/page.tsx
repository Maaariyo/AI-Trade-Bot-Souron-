import Link from "next/link";
import { connection } from "next/server";
import { Suspense } from "react";

import { ActionForm } from "@/components/action-form";
import { apiGet } from "@/lib/api";
import { formatIST } from "@/lib/format";
import {
  type CouncilRequest,
  type NightlyDetail,
  type NightlyRun,
  type RunCalls,
  type Totals,
  duration,
  idParam,
  statusText,
  statusTone,
  toneClass,
  tokens,
  usd,
} from "@/lib/runs";

import { rerunAction } from "./actions";

type Props = PageProps<"/runs">;

const th = "px-2 py-1 text-left font-normal text-muted";
const td = "px-2 py-1 align-top";

function Status({ value }: { value: string | null | undefined }) {
  return <span className={toneClass(statusTone(value))}>{statusText(value)}</span>;
}

function when(at: string | null): string {
  return at ? formatIST(new Date(at)) : "—";
}

function TotalsLine({ t }: { t: Totals }) {
  return (
    <span className="text-muted">
      {t.calls} calls{t.failed_calls > 0 && <span className="text-down"> ({t.failed_calls} failed)</span>}
      {" · "}
      {tokens(t.input_tokens)} in / {tokens(t.output_tokens)} out
      {t.cache_read_tokens > 0 && ` · ${tokens(t.cache_read_tokens)} cached`}
      {" · "}
      {t.web_searches} searches, {t.web_fetches} fetches · {usd(t.cost_usd)}
    </span>
  );
}

function Rerun() {
  return (
    <section aria-labelledby="rerun" className="space-y-2">
      <h2 id="rerun" className="text-sm font-medium uppercase tracking-wide text-muted">
        Run the council on one stock
      </h2>
      <ActionForm action={rerunAction} label="Queue a council run">
        <input
          name="isin"
          aria-label="ISIN"
          placeholder="ISIN"
          maxLength={12}
          className="w-40 rounded border border-line bg-transparent px-2 py-1 font-mono text-sm"
        />
        <input
          name="reason"
          aria-label="Reason"
          placeholder="Reason (optional)"
          maxLength={200}
          className="min-w-0 flex-1 rounded border border-line bg-transparent px-2 py-1 text-sm"
        />
        <button className="rounded border border-line px-3 py-1 text-sm disabled:opacity-50">
          Queue a run
        </button>
      </ActionForm>
      <p className="text-xs text-muted">
        Runs from here use the standard API (about twice the batch price) and count against the same
        per-run, per-day and per-month caps.
      </p>
    </section>
  );
}

function Queue({ rows }: { rows: CouncilRequest[] }) {
  if (rows.length === 0) {
    return <p className="text-sm text-muted">Nothing queued or run yet.</p>;
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[56rem] text-sm">
        <thead>
          <tr className="border-b border-line">
            <th className={th}>#</th>
            <th className={th}>Stock</th>
            <th className={th}>Source</th>
            <th className={th}>Status</th>
            <th className={th}>Verdict</th>
            <th className={th}>Calls, tokens, searches, $</th>
            <th className={th}>Served models</th>
            <th className={th}>Requested</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id} className="border-b border-line/50">
              <td className={`${td} text-muted`}>{r.id}</td>
              <td className={td}>
                <Link href={`/stock/${r.isin}`} className="hover:underline">
                  {r.name ?? r.isin}
                </Link>
                <div className="font-mono text-xs text-muted">{r.isin}</div>
              </td>
              <td className={td}>
                {r.source}
                {r.batch === true && <span className="text-muted"> · batch</span>}
                {r.reason && <div className="max-w-48 truncate text-xs text-muted">{r.reason}</div>}
              </td>
              <td className={td}>
                <Status value={r.status} />
                {r.detail && (
                  <div className={`max-w-64 text-xs ${statusTone(r.status) === "down" ? "text-down" : "text-muted"}`}>
                    {r.detail}
                  </div>
                )}
                <div className="text-xs text-muted">{duration(r.started_at, r.finished_at)}</div>
              </td>
              <td className={td}>
                {r.run_id ? (
                  <Link href={`/runs?run=${r.run_id}`} className="hover:underline">
                    {r.action ?? <Status value={r.outcome} />}
                  </Link>
                ) : (
                  "—"
                )}
              </td>
              <td className={`${td} text-xs`}>
                {r.run_id ? <TotalsLine t={r.totals} /> : <span className="text-muted">—</span>}
              </td>
              <td className={`${td} text-xs text-muted`}>{r.totals.models_served.join(", ") || "—"}</td>
              <td className={`${td} text-xs text-muted`}>{when(r.requested_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Nightly({ rows }: { rows: NightlyRun[] }) {
  if (rows.length === 0) {
    return (
      <p className="text-sm text-muted">
        No nightly run yet. The worker starts one at the time in Settings; <code>make nightly ARGS=--dry-run</code>{" "}
        shows what it would pick.
      </p>
    );
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[44rem] text-sm">
        <thead>
          <tr className="border-b border-line">
            <th className={th}>Date (IST)</th>
            <th className={th}>Status</th>
            <th className={th}>Stocks done / picked</th>
            <th className={th}>Deferred by the cap</th>
            <th className={th}>Spent</th>
            <th className={th}>Took</th>
            <th className={th}>Note</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((n) => (
            <tr key={n.id} className="border-b border-line/50">
              <td className={td}>
                <Link href={`/runs?nightly=${n.id}`} className="hover:underline">
                  {n.ist_date}
                </Link>
              </td>
              <td className={td}>
                <Status value={n.status} />
                {n.deadline_hit && <div className="text-xs text-muted">06:00 fallback used</div>}
              </td>
              <td className={td}>
                {n.done} / {n.selected}
              </td>
              <td className={n.deferred > 0 ? `${td} text-down` : td}>{n.deferred}</td>
              <td className={td}>{usd(n.cost_usd)}</td>
              <td className={`${td} text-muted`}>{duration(n.started_at, n.finished_at)}</td>
              <td className={`${td} text-xs text-muted`}>{n.detail ?? ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function NightlyPanel({ n }: { n: NightlyDetail }) {
  return (
    <section aria-labelledby="nightly-detail" className="space-y-3 rounded-md border border-line p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 id="nightly-detail" className="font-medium">
          Nightly run {n.ist_date} · <Status value={n.status} />
        </h2>
        <Link href="/runs" className="text-sm text-muted hover:text-fg">
          Close
        </Link>
      </div>
      <ol className="space-y-1 text-sm">
        {n.steps.map((s, i) => (
          <li key={`${s.step}-${i}`} className="flex flex-wrap gap-2">
            <span className="w-28 shrink-0 text-muted">{s.step}</span>
            <Status value={s.status} />
            {s.detail && <span className="text-muted">{s.detail}</span>}
          </li>
        ))}
      </ol>
      {n.deferred_picks.length > 0 && (
        <p className="text-sm text-down">
          ▼ Deferred by the budget cap: {n.deferred_picks.map((p) => p.isin).join(", ")}
        </p>
      )}
      <Queue rows={n.requests} />
    </section>
  );
}

function RunPanel({ r }: { r: RunCalls }) {
  return (
    <section aria-labelledby="run-detail" className="space-y-3 rounded-md border border-line p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 id="run-detail" className="font-medium">
          Council run {r.run_id} ·{" "}
          <Link href={`/stock/${r.isin}?run=${r.run_id}`} className="font-mono hover:underline">
            {r.isin}
          </Link>{" "}
          · as of {r.as_of} · {r.batch ? "Batches API" : "standard API"} · <Status value={r.outcome} />
        </h2>
        <span className="flex gap-3 text-sm">
          <Link href={`/audit?run=${r.run_id}`} className="text-muted hover:text-fg">
            Audit
          </Link>
          <Link href="/runs" className="text-muted hover:text-fg">
            Close
          </Link>
        </span>
      </div>
      {r.reason && <p className="text-sm text-down">▼ {r.reason}</p>}
      <p className="text-sm">
        <TotalsLine t={r.totals} />
      </p>
      <div className="grid gap-3 md:grid-cols-3">
        {r.rounds.map((round) => (
          <div key={round.round} className="space-y-1 rounded border border-line p-2 text-sm">
            <h3 className="font-medium">Round {round.round}</h3>
            <ul className="space-y-0.5">
              {round.agents.map((a) => (
                <li key={a.agent_id} className="flex justify-between gap-2">
                  <span>{a.agent_id.replaceAll("_", " ")}</span>
                  <span>
                    <Status value={a.status} />
                    <span className="text-muted"> {usd(a.cost_usd)}</span>
                  </span>
                </li>
              ))}
              {round.agents.length === 0 && <li className="text-muted">verifier and chair calls only</li>}
            </ul>
            <p className="text-xs">
              <TotalsLine t={round.totals} />
            </p>
          </div>
        ))}
      </div>
      <details>
        <summary className="cursor-pointer text-sm text-muted">Every call ({r.calls.length})</summary>
        <div className="mt-2 overflow-x-auto">
          <table className="w-full min-w-[60rem] text-xs">
            <thead>
              <tr className="border-b border-line">
                <th className={th}>Agent</th>
                <th className={th}>Round · seq</th>
                <th className={th}>Requested → served</th>
                <th className={th}>Effort</th>
                <th className={th}>Stop</th>
                <th className={th}>Tokens in / out / cached</th>
                <th className={th}>Search / fetch</th>
                <th className={th}>$</th>
                <th className={th}>Batch</th>
                <th className={th}>Error</th>
              </tr>
            </thead>
            <tbody>
              {r.calls.map((c) => (
                <tr key={c.id} className="border-b border-line/50">
                  <td className={td}>{c.agent_id}</td>
                  <td className={td}>
                    {c.round} · {c.seq}
                    {c.attempt > 1 && <span className="text-muted"> (attempt {c.attempt})</span>}
                  </td>
                  <td className={`${td} font-mono`}>
                    {c.model_requested}
                    {c.model_served && c.model_served !== c.model_requested ? (
                      <span className="text-down"> → {c.model_served}</span>
                    ) : (
                      c.model_served && <span className="text-muted"> ✓</span>
                    )}
                  </td>
                  <td className={td}>{c.effort}</td>
                  <td className={td}>{c.stop_reason ?? "—"}</td>
                  <td className={td}>
                    {tokens(c.input_tokens)} / {tokens(c.output_tokens)} / {tokens(c.cache_read_tokens)}
                  </td>
                  <td className={td}>
                    {c.web_searches} / {c.web_fetches}
                  </td>
                  <td className={td}>{usd(c.cost_usd)}</td>
                  <td className={`${td} font-mono text-muted`}>{c.batch_id ? c.batch_id.slice(-8) : "—"}</td>
                  <td className={`${td} max-w-64 text-down`}>{c.error ?? ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </section>
  );
}

async function Body({ searchParams }: Props) {
  await connection();
  const query = await searchParams;
  const runId = idParam(query.run);
  const nightlyId = idParam(query.nightly);
  const [queue, nightly, calls, night] = await Promise.all([
    apiGet<CouncilRequest[]>("/runs/queue?limit=50"),
    apiGet<NightlyRun[]>("/runs/nightly?limit=14"),
    runId ? apiGet<RunCalls>(`/runs/${runId}/calls`) : Promise.resolve(null),
    nightlyId ? apiGet<NightlyDetail>(`/runs/nightly/${nightlyId}`) : Promise.resolve(null),
  ]);
  if (queue === null || nightly === null) {
    return <p className="text-sm text-down">▼ The API is unreachable.</p>;
  }
  return (
    <div className="space-y-8">
      {runId && (calls ? <RunPanel r={calls} /> : <p className="text-sm text-down">▼ No council run {runId}.</p>)}
      {nightlyId &&
        (night ? <NightlyPanel n={night} /> : <p className="text-sm text-down">▼ No nightly run {nightlyId}.</p>)}
      <Rerun />
      <section aria-labelledby="queue" className="space-y-2">
        <h2 id="queue" className="text-sm font-medium uppercase tracking-wide text-muted">
          Queue and recent runs
        </h2>
        <Queue rows={queue} />
      </section>
      <section aria-labelledby="nightly" className="space-y-2">
        <h2 id="nightly" className="text-sm font-medium uppercase tracking-wide text-muted">
          Nightly runs
        </h2>
        <Nightly rows={nightly} />
      </section>
    </div>
  );
}

export default function RunsPage(props: Props) {
  return (
    <section className="space-y-6">
      <header className="space-y-1">
        <h1 className="text-2xl font-semibold tracking-tight">Council runs</h1>
        <p className="text-muted">
          The queue, status per round, tokens, searches and $ per run, the served model per call, and errors.
        </p>
      </header>
      <Suspense fallback={<p className="text-sm text-muted">Loading runs…</p>}>
        <Body {...props} />
      </Suspense>
    </section>
  );
}
