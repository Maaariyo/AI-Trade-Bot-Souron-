import Link from "next/link";
import { connection } from "next/server";
import { Suspense } from "react";

import { apiGet } from "@/lib/api";
import { formatIST } from "@/lib/format";
import {
  type AuditDetail,
  type AuditSummary,
  type Row,
  idParam,
  shortHash,
  statusText,
  statusTone,
  toneClass,
  usd,
} from "@/lib/runs";

type Props = PageProps<"/audit">;

const th = "px-2 py-1 text-left font-normal text-muted";
const td = "px-2 py-1 align-top";

function Status({ value }: { value: string | null | undefined }) {
  return <span className={toneClass(statusTone(value))}>{statusText(value)}</span>;
}

function text(v: unknown): string {
  if (v === null || v === undefined) return "—";
  return typeof v === "string" ? v : JSON.stringify(v);
}

function List({ rows, before }: { rows: AuditSummary[]; before: number | null }) {
  if (rows.length === 0) {
    return <p className="text-sm text-muted">No council runs{before ? " before that one" : " yet"}.</p>;
  }
  const last = rows[rows.length - 1];
  return (
    <div className="space-y-2">
      <div className="overflow-x-auto">
        <table className="w-full min-w-[56rem] text-sm">
          <thead>
            <tr className="border-b border-line">
              <th className={th}>Run</th>
              <th className={th}>Stock · as of</th>
              <th className={th}>Outcome</th>
              <th className={th}>Data pack</th>
              <th className={th}>Models requested → served</th>
              <th className={th}>Calls</th>
              <th className={th}>$</th>
              <th className={th}>Started</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.run_id} className="border-b border-line/50">
                <td className={td}>
                  <Link href={`/audit?run=${r.run_id}`} className="hover:underline">
                    {r.run_id}
                  </Link>
                </td>
                <td className={td}>
                  {r.name ?? r.isin}
                  <div className="text-xs text-muted">
                    <span className="font-mono">{r.isin}</span> · {r.as_of}
                  </div>
                </td>
                <td className={td}>
                  <Status value={r.outcome} />
                  {r.action && <div className="text-xs">{r.action}</div>}
                </td>
                <td className={`${td} font-mono text-xs`}>{shortHash(r.pack_sha256)}</td>
                <td className={`${td} font-mono text-xs`}>
                  {r.models_requested.join(", ")}
                  <div className="text-muted">→ {r.models_served.join(", ") || "none"}</div>
                </td>
                <td className={td}>
                  {r.calls}
                  {r.calls_failed > 0 && <span className="text-down"> ({r.calls_failed} failed)</span>}
                  {r.batched_calls > 0 && <div className="text-xs text-muted">{r.batched_calls} batched</div>}
                </td>
                <td className={td}>{usd(r.cost_usd)}</td>
                <td className={`${td} text-xs text-muted`}>{formatIST(new Date(r.started_at))}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {rows.length === 50 && (
        <Link href={`/audit?before=${last.run_id}`} className="text-sm text-muted hover:text-fg">
          Older runs →
        </Link>
      )}
    </div>
  );
}

function Table({ rows, cols }: { rows: Row[]; cols: string[] }) {
  if (rows.length === 0) return <p className="text-sm text-muted">None.</p>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="border-b border-line">
            {cols.map((c) => (
              <th key={c} className={th}>
                {c.replaceAll("_", " ")}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i} className="border-b border-line/50">
              {cols.map((c) => (
                <td key={c} className={`${td} max-w-96 break-words`}>
                  {c === "label" ? <Status value={text(r[c])} /> : text(r[c])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Detail({ a }: { a: AuditDetail }) {
  return (
    <section aria-labelledby="audit-detail" className="space-y-4 rounded-md border border-line p-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 id="audit-detail" className="font-medium">
          Run {a.run_id} · {a.name ?? a.isin} · as of {a.as_of} · <Status value={a.outcome} />
        </h2>
        <span className="flex gap-3 text-sm">
          <a href={`/audit/export/${a.run_id}`} className="rounded border border-line px-2 py-0.5 hover:text-fg">
            Export JSON
          </a>
          <Link href={`/runs?run=${a.run_id}`} className="text-muted hover:text-fg">
            Runs view
          </Link>
          <Link href="/audit" className="text-muted hover:text-fg">
            Close
          </Link>
        </span>
      </div>
      {a.missing.length === 0 ? (
        <p className="text-sm text-up">▲ Complete: every part CLAUDE.md rule 6 lists is stored.</p>
      ) : (
        <p role="alert" className="text-sm text-down">
          ▼ Incomplete audit. Missing: {a.missing.join("; ")}.
        </p>
      )}
      {a.reason && <p className="text-sm text-muted">Ended: {a.reason}</p>}
      <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-1 text-sm">
        <dt className="text-muted">Data pack SHA-256</dt>
        <dd className="break-all font-mono text-xs">
          {a.pack_sha256}
          {a.pack_tokens !== null && <span className="text-muted"> (about {a.pack_tokens} tokens)</span>}
        </dd>
        <dt className="text-muted">Setup</dt>
        <dd>
          {a.setup} · {a.batch ? "Batches API" : "standard API"}
        </dd>
        <dt className="text-muted">Models requested</dt>
        <dd className="font-mono text-xs">{a.models_requested.join(", ")}</dd>
        <dt className="text-muted">Models served</dt>
        <dd className="font-mono text-xs">{a.models_served.join(", ") || "none"}</dd>
        <dt className="text-muted">Calls · cost</dt>
        <dd>
          {a.calls} ({a.calls_failed} failed, {a.batched_calls} batched) · {usd(a.cost_usd)}
        </dd>
      </dl>
      <div className="space-y-1">
        <h3 className="text-sm font-medium">Prompt hashes</h3>
        <ul className="grid gap-x-6 text-xs md:grid-cols-2">
          {Object.entries(a.prompts).map(([k, sha]) => (
            <li key={k} className="flex gap-2">
              <span className="w-40 shrink-0 text-muted">{k}</span>
              <span className="break-all font-mono">{sha}</span>
            </li>
          ))}
        </ul>
      </div>
      <div className="space-y-1">
        <h3 className="text-sm font-medium">Raw outputs ({a.outputs.length})</h3>
        <ul className="space-y-1">
          {a.outputs.map((o) => (
            <li key={`${text(o.agent_id)}-${text(o.round)}`}>
              <details>
                <summary className="cursor-pointer text-sm">
                  {text(o.agent_id)} · round {text(o.round)} · <Status value={text(o.status)} /> ·{" "}
                  <span className="font-mono text-xs text-muted">{text(o.models_served)}</span>
                </summary>
                {Array.isArray(o.validation_errors) && o.validation_errors.length > 0 && (
                  <p className="text-xs text-down">Validator: {o.validation_errors.join("; ")}</p>
                )}
                <pre className="mt-1 max-h-96 overflow-auto whitespace-pre-wrap rounded border border-line p-2 text-xs">
                  {text(o.raw_output)}
                </pre>
              </details>
            </li>
          ))}
        </ul>
      </div>
      <div className="space-y-1">
        <h3 className="text-sm font-medium">Verifier labels ({a.claim_labels.length})</h3>
        <Table rows={a.claim_labels} cols={["agent_id", "round", "kind", "idx", "claim", "label", "reason", "labelled_by"]} />
      </div>
      <div className="space-y-1">
        <h3 className="text-sm font-medium">Peer labels ({a.peer_labels.length})</h3>
        <Table rows={a.peer_labels} cols={["viewer", "label", "agent_id"]} />
      </div>
      <div className="space-y-1">
        <h3 className="text-sm font-medium">calc calls ({a.calc_calls.length})</h3>
        <Table rows={a.calc_calls} cols={["agent_id", "round", "calc_id", "expression", "inputs", "value", "error"]} />
      </div>
    </section>
  );
}

async function Body({ searchParams }: Props) {
  await connection();
  const query = await searchParams;
  const runId = idParam(query.run);
  const before = idParam(query.before);
  const [rows, detail] = await Promise.all([
    apiGet<AuditSummary[]>(`/audit/runs?limit=50${before ? `&before=${before}` : ""}`),
    runId ? apiGet<AuditDetail>(`/audit/runs/${runId}`) : Promise.resolve(null),
  ]);
  if (rows === null) return <p className="text-sm text-down">▼ The API is unreachable.</p>;
  return (
    <div className="space-y-6">
      {runId && (detail ? <Detail a={detail} /> : <p className="text-sm text-down">▼ No council run {runId}.</p>)}
      <List rows={rows} before={before} />
    </div>
  );
}

export default function AuditPage(props: Props) {
  return (
    <section className="space-y-6">
      <header className="space-y-1">
        <h1 className="text-2xl font-semibold tracking-tight">Audit log</h1>
        <p className="text-muted">
          Read only. Data-pack hash, prompt hashes, requested and served model IDs, raw outputs, verifier labels and
          calc calls for every council run. The database refuses UPDATE and DELETE on these rows.
        </p>
      </header>
      <Suspense fallback={<p className="text-sm text-muted">Loading the audit log…</p>}>
        <Body {...props} />
      </Suspense>
    </section>
  );
}
