import { connection } from "next/server";
import { Suspense } from "react";

import { ActionForm } from "@/components/action-form";
import { apiGet } from "@/lib/api";
import { formatIST } from "@/lib/format";
import { CAP_FIELDS, type SettingsView, capacityNote, usd } from "@/lib/runs";

import { capsAction, killSwitchAction, nightlyAction } from "./actions";

// The browser opens the Kite login on the API itself (the redirect URL registered with
// Kite points at the API's /kite/callback), so this must be the API as the browser sees it.
const PUBLIC_API_URL = process.env.PUBLIC_API_URL ?? "http://localhost:8000";

const h2 = "text-sm font-medium uppercase tracking-wide text-muted";
const box = "space-y-3 rounded-md border border-line p-3";
const input = "rounded border border-line bg-transparent px-2 py-1 text-sm";
const button = "rounded border border-line px-3 py-1 text-sm disabled:opacity-50";

function Yes({ on, yes = "set", no = "not set" }: { on: boolean; yes?: string; no?: string }) {
  return <span className={on ? "text-up" : "text-down"}>{on ? `▲ ${yes}` : `▼ ${no}`}</span>;
}

function KillSwitch({ s }: { s: SettingsView }) {
  const k = s.kill_switch;
  return (
    <section aria-labelledby="kill" className={`${box} ${k.on ? "border-down" : ""}`}>
      <h2 id="kill" className={h2}>
        Kill switch
      </h2>
      <p className="text-sm">
        {k.on ? (
          <span className="font-medium text-down">
            ▼ ON{k.env ? " (set in .env)" : " (set here)"}. No LLM call starts. The nightly council and the queue
            wait.
          </span>
        ) : (
          <span className="text-up">▲ Off. LLM calls run within the caps below.</span>
        )}
      </p>
      <ActionForm action={killSwitchAction} label="Kill switch">
        <input type="hidden" name="on" value={k.on ? "false" : "true"} />
        <input name="reason" aria-label="Reason" placeholder="Reason (logged)" maxLength={200} className={`${input} min-w-0 flex-1`} />
        <button className={`${button} ${k.on ? "" : "text-down"}`} disabled={k.on && k.env}>
          {k.on ? "Turn off" : "Turn on"}
        </button>
      </ActionForm>
      <p className="text-xs text-muted">
        Turning it on stops new calls at once, and a run in progress aborts at its next call without a verdict. Calls
        already sent, including submitted batches, still finish and are billed.
        {k.env && " The .env switch can only be turned off in .env, followed by a restart of the api and worker."}
      </p>
    </section>
  );
}

function Caps({ s }: { s: SettingsView }) {
  return (
    <section aria-labelledby="caps" className={box}>
      <h2 id="caps" className={h2}>
        Budget caps (USD)
      </h2>
      <p className="text-sm">
        Spent today {usd(s.spend.today_usd)} of {usd(s.caps.effective.per_day_usd)} · this month{" "}
        {usd(s.spend.month_usd)} of {usd(s.caps.effective.per_month_usd)} · held for calls in flight{" "}
        {usd(s.spend.reserved_usd)}
      </p>
      <ActionForm action={capsAction} label="Budget caps" className="space-y-2">
        <table className="text-sm">
          <thead>
            <tr>
              <th className="pr-4 text-left font-normal text-muted">Cap</th>
              <th className="pr-4 text-left font-normal text-muted">.env ceiling</th>
              <th className="pr-4 text-left font-normal text-muted">Lower it to</th>
              <th className="text-left font-normal text-muted">In force</th>
            </tr>
          </thead>
          <tbody>
            {CAP_FIELDS.map(([field, label]) => (
              <tr key={field}>
                <td className="py-1 pr-4">{label}</td>
                <td className="py-1 pr-4">{usd(s.caps.env[field])}</td>
                <td className="py-1 pr-4">
                  <input
                    name={field}
                    aria-label={`${label} cap`}
                    defaultValue={s.caps.override[field] ?? ""}
                    placeholder="no override"
                    inputMode="decimal"
                    className={`${input} w-28`}
                  />
                </td>
                <td className="py-1">{usd(s.caps.effective[field])}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="flex flex-wrap gap-2">
          <input name="reason" aria-label="Reason" placeholder="Reason (logged)" maxLength={200} className={`${input} min-w-0 flex-1`} />
          <button className={button}>Save caps</button>
        </div>
      </ActionForm>
      <p className="text-xs text-muted">
        Every LLM call checks all three caps first, counting spend plus every call in flight; a call that would pass a
        cap aborts its run. Here you can only lower a cap. To raise one, edit BUDGET__* in .env and restart.
      </p>
    </section>
  );
}

function Nightly({ s }: { s: SettingsView }) {
  const n = s.nightly;
  const note = capacityNote(n);
  return (
    <section aria-labelledby="nightly" className={box}>
      <h2 id="nightly" className={h2}>
        Nightly run and schedules
      </h2>
      <p className="text-sm">
        {n.enabled ? <span className="text-up">▲ On</span> : <span className="text-down">▼ Paused</span>}: weekdays at{" "}
        {n.run_at} IST, top {n.top_n} of the screen plus the watchlist and event-triggered stocks, at most{" "}
        {n.max_stocks}. Batches not back by {n.deadline} IST finish on the standard API.
      </p>
      <p className={`text-sm ${note.ok ? "text-muted" : "text-down"}`}>
        {note.ok ? "" : "▼ "}
        {note.text}
      </p>
      <ActionForm action={nightlyAction} label="Nightly run">
        <input type="hidden" name="enabled" value={n.enabled ? "false" : "true"} />
        <input name="reason" aria-label="Reason" placeholder="Reason (logged)" maxLength={200} className={`${input} min-w-0 flex-1`} />
        <button className={button}>{n.enabled ? "Pause the nightly run" : "Resume the nightly run"}</button>
      </ActionForm>
      <ul className="space-y-0.5 text-sm">
        {s.schedules.map((j) => (
          <li key={j.job} className="flex gap-2">
            <span className="w-28 shrink-0 text-muted">{j.job}</span>
            <span>{j.when}</span>
          </li>
        ))}
      </ul>
      <p className="text-xs text-muted">Times and list sizes are set in .env (NIGHTLY__*).</p>
    </section>
  );
}

function Kite({ s }: { s: SettingsView }) {
  const k = s.kite;
  return (
    <section aria-labelledby="kite" className={box}>
      <h2 id="kite" className={h2}>
        Connect Kite
      </h2>
      <p className="text-sm">
        Price source: <span className="font-medium">{k.price_source}</span>.{" "}
        {k.price_source === "upstox"
          ? "Upstox's Analytics Token needs no daily login; Kite is the fallback."
          : "Kite needs a manual login every day; the nightly run is skipped without one."}
      </p>
      <p className="text-sm">
        Kite session:{" "}
        {k.connected && k.expires_at ? (
          <span className="text-up">▲ connected until {formatIST(new Date(k.expires_at))}</span>
        ) : (
          <span className={k.price_source === "kite" ? "text-down" : "text-muted"}>not connected today</span>
        )}
      </p>
      {s.keys.kite ? (
        <a href={`${PUBLIC_API_URL}${k.login_path}`} className={`${button} inline-block`}>
          Log in with Kite
        </a>
      ) : (
        <p className="text-sm text-muted">Set KITE_API_KEY and KITE_API_SECRET in .env to enable the Kite login.</p>
      )}
      <p className="text-xs text-muted">
        You log in yourself on Zerodha&apos;s page; the app never automates it. The token stays on the server.
      </p>
    </section>
  );
}

function Keys({ s }: { s: SettingsView }) {
  return (
    <section aria-labelledby="keys" className={box}>
      <h2 id="keys" className={h2}>
        API keys and mode
      </h2>
      <dl className="grid max-w-md grid-cols-[auto_1fr] gap-x-6 gap-y-1 text-sm">
        <dt className="text-muted">Anthropic</dt>
        <dd>
          <Yes on={s.keys.anthropic} />
        </dd>
        <dt className="text-muted">Upstox Analytics Token</dt>
        <dd>
          <Yes on={s.keys.upstox} />
        </dd>
        <dt className="text-muted">Kite API key and secret</dt>
        <dd>
          <Yes on={s.keys.kite} />
        </dd>
        <dt className="text-muted">Mode</dt>
        <dd>{s.mode === "personal" ? "personal (nothing is published)" : "publish"}</dd>
      </dl>
      <p className="text-xs text-muted">
        Keys live in .env on the server and are never sent to the browser; this page only shows whether each is set.
        Publish mode stays behind the compliance gate.
      </p>
    </section>
  );
}

function Events({ s }: { s: SettingsView }) {
  if (s.events.length === 0) return null;
  return (
    <section aria-labelledby="events" className="space-y-2">
      <h2 id="events" className={h2}>
        Recent changes
      </h2>
      <ul className="space-y-0.5 text-sm">
        {s.events.map((e, i) => (
          <li key={i} className="flex flex-wrap gap-2">
            <span className="text-muted">{formatIST(new Date(e.at))}</span>
            <span>
              {e.field}: {e.old ?? "none"} → {e.new ?? "none"}
            </span>
            {e.reason && <span className="text-muted">({e.reason})</span>}
          </li>
        ))}
      </ul>
    </section>
  );
}

async function Body() {
  await connection();
  const s = await apiGet<SettingsView>("/settings");
  if (s === null) return <p className="text-sm text-down">▼ The API is unreachable.</p>;
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <KillSwitch s={s} />
      <Caps s={s} />
      <Nightly s={s} />
      <Kite s={s} />
      <Keys s={s} />
      <Events s={s} />
    </div>
  );
}

export default function SettingsPage() {
  return (
    <section className="space-y-6">
      <header className="space-y-1">
        <h1 className="text-2xl font-semibold tracking-tight">Settings</h1>
        <p className="text-muted">Connect Kite, schedules, budget caps, the kill switch and the mode.</p>
      </header>
      <Suspense fallback={<p className="text-sm text-muted">Loading settings…</p>}>
        <Body />
      </Suspense>
    </section>
  );
}
