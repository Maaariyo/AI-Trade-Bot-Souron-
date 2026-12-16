"""`make council ISIN=...` and `make council ARGS="<command> ..."`.

run          one full council run: Round 1, verifier, Round 2, Round 3 if split, verdict,
             Chair (standard API; budget-capped)
round1       Round 1 only (all seven agents, or --agent), no debate and no verdict
eval         Round 1 on the 10 fixed eval stocks; writes a per-agent report (costs money)
pack         build and print a stock's data pack, its hash and size; free, no API call
ir-domain    set a stock's investor-relations domain (added to the search allowlist)
probe-tools  check which web search and web fetch versions each configured model accepts
"""

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import anthropic
import psycopg
from psycopg.rows import TupleRow

from services.config import Settings, get_settings
from services.council import eval as evaluation
from services.council.agent import COUNCIL, MessagesAPI, prompt_text, run_council
from services.council.datapack import build_pack
from services.council.orchestrator import run_full
from services.council.schemas import AGENT_NAMES, DISCLAIMER, AgentId
from services.db import connect
from services.llm.costs import BudgetExceeded, Usage, check_budget, cost_usd, record_usage
from services.money import ist_date

TOOL_VERSIONS = (
    ("web_search", "web_search_20250305"),
    ("web_search", "web_search_20260209"),
    ("web_search", "web_search_20260318"),
    ("web_fetch", "web_fetch_20250910"),
    ("web_fetch", "web_fetch_20260209"),
    ("web_fetch", "web_fetch_20260318"),
)


def _now() -> datetime:
    return datetime.now(UTC)


def client(settings: Settings) -> anthropic.Anthropic:
    key = settings.anthropic_api_key
    if key is None or not key.get_secret_value().strip():
        sys.exit("ANTHROPIC_API_KEY is not set in .env; council runs call the Claude API.")
    return anthropic.Anthropic(
        api_key=key.get_secret_value().strip(), max_retries=settings.council.api_max_retries
    )


def _as_of(a: argparse.Namespace) -> date:
    return date.fromisoformat(a.as_of) if a.as_of else ist_date(_now())


def cmd_pack(conn: psycopg.Connection[TupleRow], a: argparse.Namespace) -> None:
    pack = build_pack(conn, a.isin.upper(), _as_of(a))
    if a.json:
        print(json.dumps(pack.data, indent=2, ensure_ascii=False))
    g = pack.data["mgmt"]["guidance"]
    print(
        f"pack {pack.sha256[:16]}  about {pack.token_estimate:,} tokens "
        f"(cap 60,000)  guidance: {g['hits']} of {g['targets']} targets met "
        f"({g['human_reviewed']} human-reviewed), {g['pending']} pending"
    )


def cmd_run(conn: psycopg.Connection[TupleRow], a: argparse.Namespace) -> None:
    settings = get_settings()
    api = cast(MessagesAPI, client(settings).beta.messages)
    run = run_full(
        conn,
        api,
        settings,
        a.isin.upper(),
        _as_of(a),
        now=_now,
        profile=a.profile,
        max_round=a.max_round,
    )
    print(f"run {run.run_id}  pack {run.pack.sha256[:16]}  rounds {max(run.rounds)}")
    for agent_id in COUNCIL:
        moves = [
            f"R{n} {r.opinion.score:+d}" if r.opinion else f"R{n} {r.status}"
            for n, results in sorted(run.rounds.items())
            for r in results
            if r.agent_id == agent_id
        ]
        print(f"  {AGENT_NAMES[agent_id]:24} {'  ->  '.join(moves)}")
    false = sum(x.label == "false" for x in run.labels)
    print(f"\nverifier: {len(run.labels)} claims labelled, {false} false")
    v = run.verdict
    if run.round2_dispersion is not None:
        print(f"D after Round 2: {run.round2_dispersion:.2f}")
    print(f"\nVERDICT {v.action}  ({v.analysts_counted} of 5 analysts counted)")
    if v.conviction is not None:
        print(
            f"  conviction {v.conviction:+.2f}  dispersion {v.dispersion:.2f}  "
            f"consensus {v.consensus:.3f}  confidence {v.confidence:.3f}  "
            f"max allocation {v.allocation_pct:.2f}%"
        )
    if v.advocate_gap is not None:
        print(f"  advocate gap {v.advocate_gap:+.0f}")
    if run.chair.summary:
        print(f"\nChair: {run.chair.summary}\nDissent: {run.chair.dissent}")
    else:
        print(f"\nChair summary unavailable ({run.chair.status}): {'; '.join(run.chair.errors)}")
    print(f"\ncost ${run.cost_usd:.4f}\n\n{DISCLAIMER}")


def cmd_round1(conn: psycopg.Connection[TupleRow], a: argparse.Namespace) -> None:
    settings = get_settings()
    api = cast(MessagesAPI, client(settings).beta.messages)
    agents = cast(list[AgentId], a.agent or list(COUNCIL))
    run = run_council(conn, api, settings, a.isin.upper(), _as_of(a), agents, now=_now)
    print(f"run {run.run_id}  pack {run.pack.sha256[:16]}")
    for r in run.results:
        u = r.usage
        print(
            f"\n{r.agent_id}: {r.status}  attempts {r.attempts}  calls {r.calls}  "
            f"${r.cost_usd:.4f}  {r.elapsed_s:.0f} s  served by "
            f"{', '.join(r.models_served) or '-'}  mode {r.mode}\n"
            f"  tokens: {u.input_tokens:,} in, {u.cache_read_tokens:,} cache read, "
            f"{u.output_tokens:,} out ({u.thinking_tokens:,} thinking); "
            f"{u.web_search_requests} searches, {u.web_fetch_requests} fetches"
        )
        if r.opinion is not None:
            o = r.opinion
            print(
                f"  score {o.score:+d} ({o.stance}), confidence {o.confidence:.2f}, "
                f"{o.horizon_months} months\n  {o.thesis}"
            )
            for kp in o.key_points:
                print(f"  {kp.direction} {kp.claim}")
        for e in r.errors:
            print(f"  ! {e}")
    print(f"\n{DISCLAIMER}")


def cmd_eval(conn: psycopg.Connection[TupleRow], a: argparse.Namespace) -> None:
    symbols = evaluation.load_symbols(Path(a.stocks))
    as_of = _as_of(a)
    if not a.yes:
        sys.exit(
            f"The eval runs {len(symbols)} stocks x {len(COUNCIL)} agents on the standard API "
            "and costs real money (the budget caps still apply to every call). "
            "Add --yes to run it."
        )
    settings = get_settings()
    api = cast(MessagesAPI, client(settings).beta.messages)

    def progress(run: evaluation.StockRun) -> None:
        statuses = ", ".join(f"{r.agent_id} {r.status}" for r in run.results)
        print(
            f"{run.symbol:12} {run.wall_s:5.0f} s  ${run.cost_usd:.4f}  {run.error or statuses}",
            flush=True,
        )

    runs = evaluation.run_eval(conn, api, settings, symbols, as_of, now=_now, progress=progress)
    stats = evaluation.summarise(runs)
    sample = evaluation.lens_sample(runs, a.sample, a.seed)
    report = evaluation.render(
        runs, stats, sample, as_of=as_of, settings=settings, generated_at=_now()
    )
    out = Path(a.out or f"docs/eval/round1-{as_of.isoformat()}.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")
    if len(runs) < len(symbols):
        print("stopped early: an agent hit a budget cap")
    print(f"report: {out}\n\n{DISCLAIMER}")


def cmd_ir_domain(conn: psycopg.Connection[TupleRow], a: argparse.Namespace) -> None:
    domain = a.domain.lower().removeprefix("https://").removeprefix("www.").strip("/") or None
    cur = conn.execute(
        "UPDATE securities SET ir_domain = %s, updated_at = now() WHERE isin = %s",
        (domain, a.isin.upper()),
    )
    if cur.rowcount != 1:
        sys.exit(f"unknown ISIN {a.isin}")
    print(f"{a.isin.upper()}: ir_domain = {domain}")


def probe(
    api: Any, settings: Settings, conn: psycopg.Connection[TupleRow] | None, *, live: bool
) -> list[tuple[str, str, bool, str]]:
    """(model, tool type, accepted, detail). count_tokens is free; --live sends a tiny
    request per pair (budget-checked and recorded)."""
    out: list[tuple[str, str, bool, str]] = []
    models = list(dict.fromkeys(settings.models.id(t) for t in ("haiku", "sonnet", "opus")))
    for model in models:
        for name, version in TOOL_VERSIONS:
            tool = {"type": version, "name": name, "max_uses": 1}
            msgs = [{"role": "user", "content": "Reply with the word OK. Do not use any tool."}]
            try:
                if live:
                    assert conn is not None
                    est = cost_usd(
                        settings,
                        model,
                        Usage(input_tokens=3000, output_tokens=64, web_search_requests=1),
                        batch=False,
                    )
                    check_budget(conn, settings, est, now=_now())
                    resp = api.messages.create(
                        model=model,
                        max_tokens=64,
                        messages=msgs,
                        tools=[tool],
                        output_config={"effort": "low"},
                    )
                    u = resp.usage
                    record_usage(
                        conn,
                        settings,
                        purpose="council:probe",
                        request_ref=version,
                        model_requested=model,
                        model_served=resp.model,
                        usage=Usage(u.input_tokens or 0, u.output_tokens or 0),
                        batch=False,
                        at=_now(),
                    )
                    detail = f"served by {resp.model}, stop {resp.stop_reason}"
                else:
                    r = api.messages.count_tokens(model=model, messages=msgs, tools=[tool])
                    detail = f"{r.input_tokens} input tokens"
                out.append((model, version, True, detail))
            except anthropic.BadRequestError as e:
                out.append((model, version, False, str(e)[:200]))
    return out


def cmd_probe(conn: psycopg.Connection[TupleRow], a: argparse.Namespace) -> None:
    settings = get_settings()
    try:
        rows = probe(client(settings), settings, conn, live=a.live)
    except BudgetExceeded as e:
        sys.exit(f"stopped: {e}")
    for model, version, ok, detail in rows:
        print(f"{model:20} {version:22} {'accepted' if ok else 'REFUSED':9} {detail}")
    print(
        "\nRecord the result in docs/VENDORS.md, and set council.web_tools in config if "
        "a model needs a different version."
    )


def count_tokens(
    api: Any, settings: Settings, texts: dict[str, str]
) -> list[tuple[str, str, int, int, float, float]]:
    """(model, text, chars, tokens, measured chars per token, configured ratio), counted
    by the API's free token counter for each council model."""
    out: list[tuple[str, str, int, int, float, float]] = []
    models = list(dict.fromkeys(settings.models.id(t) for t in ("haiku", "sonnet", "opus")))
    for model in models:
        for label, text in texts.items():
            r = api.messages.count_tokens(model=model, messages=[{"role": "user", "content": text}])
            tokens = int(r.input_tokens)
            out.append(
                (
                    model,
                    label,
                    len(text),
                    tokens,
                    len(text) / max(tokens, 1),
                    settings.tokens.for_model(model),
                )
            )
    return out


def cmd_count_tokens(conn: psycopg.Connection[TupleRow], a: argparse.Namespace) -> None:
    """Measure characters per token on a real data pack and a real agent prompt, for free,
    and say whether the configured estimate runs high (safe) or low."""
    settings = get_settings()
    as_of = date.fromisoformat(a.as_of) if a.as_of else ist_date(_now())
    pack = build_pack(conn, a.isin.strip().upper(), as_of)
    texts = {
        "data pack (JSON)": f'<data_pack sha256="{pack.sha256}">\n{pack.text}\n</data_pack>',
        "agent prompt (prose)": prompt_text("news_catalyst"),
    }
    rows = count_tokens(client(settings), settings, texts)
    worst: dict[str, float] = {}
    for model, label, chars, tokens, measured, configured in rows:
        flag = "ok, runs high" if configured <= measured else "UNDER-COUNTS"
        print(
            f"{model:20} {label:22} {chars:>8,} chars {tokens:>7,} tokens  "
            f"{measured:4.2f} chars/token (configured {configured:.2f}: {flag})"
        )
        worst[model] = min(worst.get(model, measured), measured)
    low = {m: round(v * 0.95, 2) for m, v in worst.items() if settings.tokens.for_model(m) > v}
    if low:
        print("\nSet a lower ratio so estimates run high again, e.g. in .env:")
        print(f"TOKENS__BY_MODEL='{json.dumps(low)}'")
    else:
        print("\nEvery configured ratio is at or below the measured one: estimates run high.")


def main(argv: Sequence[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="make council",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("run", help="one full council run, with debate and verdict")
    s.add_argument("--isin", required=True)
    s.add_argument("--as-of")
    s.add_argument("--profile", help="a saved Weights Studio profile (default presets.yaml)")
    s.add_argument("--max-round", type=int, choices=[1, 2, 3], default=3)
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("round1", help="Round 1 only, no debate or verdict")
    s.add_argument("--isin", required=True)
    s.add_argument("--as-of")
    s.add_argument(
        "--agent", action="append", choices=list(COUNCIL), help="repeat to pick; default all"
    )
    s.set_defaults(fn=cmd_round1)
    s = sub.add_parser("eval", help="Round 1 on the fixed eval stocks (costs money)")
    s.add_argument("--as-of")
    s.add_argument("--stocks", default=str(evaluation.EVAL_STOCKS_PATH))
    s.add_argument("--out", help="report path (default docs/eval/round1-<as_of>.md)")
    s.add_argument("--sample", type=int, default=20, help="outputs for the lens spot-check")
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--yes", action="store_true", help="confirm the spend")
    s.set_defaults(fn=cmd_eval)
    s = sub.add_parser("pack", help="build a data pack (free)")
    s.add_argument("--isin", required=True)
    s.add_argument("--as-of")
    s.add_argument("--json", action="store_true", help="print the whole pack")
    s.set_defaults(fn=cmd_pack)
    s = sub.add_parser("ir-domain", help="set a stock's investor-relations domain")
    s.add_argument("--isin", required=True)
    s.add_argument("--domain", required=True, help="for example ir.example.com; '' clears it")
    s.set_defaults(fn=cmd_ir_domain)
    s = sub.add_parser("probe-tools", help="which web tool versions each model accepts")
    s.add_argument(
        "--live",
        action="store_true",
        help="send a tiny real request per pair (a fraction of a cent each)",
    )
    s.set_defaults(fn=cmd_probe)
    s = sub.add_parser("count-tokens", help="measure characters per token on a real pack (free)")
    s.add_argument("--isin", required=True)
    s.add_argument("--as-of")
    s.set_defaults(fn=cmd_count_tokens)
    a = p.parse_args(argv)
    settings = get_settings()
    with connect(settings.database_url) as conn:
        conn.autocommit = True
        a.fn(conn, a)


if __name__ == "__main__":
    main()
