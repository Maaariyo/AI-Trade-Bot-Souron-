"""Round 1 eval (SPEC Phase 4): run the seven agents on a fixed list of stocks and report,
per agent, the scores, the invalid rate, input, output and thinking tokens, searches,
fetches, cost, time and the model that served each call.

The report also draws a seeded sample of valid outputs, spread across the agents, for the
owner's lens spot-check (the done-when asks for 20). The owner reads each one and ticks
whether the agent stayed in its lens; code can't judge that.

This spends real money: 10 stocks x 7 agents on the standard API. The budget caps apply to
every call, and the eval stops after the first stock on which any agent hit a cap, since
the rest would be cut short too.
"""

import random
import statistics
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import psycopg
import yaml
from psycopg.rows import TupleRow

from services.config import Settings
from services.council.agent import COUNCIL, AgentResult, MessagesAPI, run_council
from services.council.schemas import AgentId
from services.llm.costs import Usage

EVAL_STOCKS_PATH = Path(__file__).parent / "eval_stocks.yaml"
NOT_INVALID = ("VALID", "BUDGET")  # BUDGET is the cap's doing, not the agent's
DISCLAIMER = (
    "Personal research output. Not investment advice. Not from a SEBI-registered Research "
    "Analyst or Investment Adviser."
)


def load_symbols(path: Path = EVAL_STOCKS_PATH) -> list[str]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    symbols = [str(s["symbol"]).strip().upper() for s in raw["stocks"]]
    if len(set(symbols)) != len(symbols):
        raise ValueError(f"{path}: duplicate symbols")
    return symbols


def resolve(conn: psycopg.Connection[TupleRow], symbol: str) -> str | None:
    """The ACTIVE ISIN for an NSE symbol, or None."""
    rows = conn.execute(
        "SELECT isin FROM securities WHERE nse_symbol = %s AND status = 'ACTIVE' ORDER BY isin",
        (symbol,),
    ).fetchall()
    return str(rows[0][0]) if len(rows) == 1 else None


@dataclass(frozen=True)
class StockRun:
    symbol: str
    isin: str | None
    run_id: int | None
    wall_s: float
    results: list[AgentResult]
    error: str | None = None

    @property
    def cost_usd(self) -> Decimal:
        return sum((r.cost_usd for r in self.results), Decimal(0))


def run_eval(
    conn: psycopg.Connection[TupleRow],
    api: MessagesAPI,
    settings: Settings,
    symbols: Sequence[str],
    as_of: date,
    *,
    now: Callable[[], datetime],
    agents: Sequence[AgentId] = COUNCIL,
    progress: Callable[[StockRun], None] = lambda run: None,
) -> list[StockRun]:
    runs: list[StockRun] = []
    for symbol in symbols:
        isin = resolve(conn, symbol)
        if isin is None:
            run = StockRun(symbol, None, None, 0.0, [], "no single ACTIVE security has this symbol")
        else:
            started = time.monotonic()
            try:
                council = run_council(conn, api, settings, isin, as_of, agents, now=now)
            except Exception as e:  # one stock's failure is a result; record it and go on
                run = StockRun(
                    symbol, isin, None, time.monotonic() - started, [], f"{type(e).__name__}: {e}"
                )
            else:
                run = StockRun(
                    symbol, isin, council.run_id, time.monotonic() - started, council.results
                )
        runs.append(run)
        progress(run)
        if any(r.status == "BUDGET" for r in run.results):
            break
    return runs


@dataclass
class AgentStats:
    agent_id: str
    statuses: Counter[str] = field(default_factory=Counter)
    scores: dict[str, int] = field(default_factory=dict)  # symbol -> score
    usage: Usage = field(default_factory=Usage)
    cost_usd: Decimal = Decimal(0)
    elapsed_s: list[float] = field(default_factory=list)
    served: Counter[str] = field(default_factory=Counter)  # model -> outputs it served

    @property
    def runs(self) -> int:
        return sum(self.statuses.values())

    @property
    def counted(self) -> int:
        """Runs that weren't stopped by a budget cap."""
        return self.runs - self.statuses["BUDGET"]

    @property
    def invalid_rate(self) -> float | None:
        """INVALID, FAILED and REFUSED over every run the caps let through."""
        if not self.counted:
            return None
        bad = sum(n for s, n in self.statuses.items() if s not in NOT_INVALID)
        return bad / self.counted

    def per_run(self, value: float) -> float:
        return value / self.counted if self.counted else 0.0


def summarise(runs: Sequence[StockRun], agents: Sequence[str] = COUNCIL) -> list[AgentStats]:
    stats = {a: AgentStats(a) for a in agents}
    for run in runs:
        for r in run.results:
            s = stats.setdefault(r.agent_id, AgentStats(r.agent_id))
            s.statuses[r.status] += 1
            if r.opinion is not None:
                s.scores[run.symbol] = r.opinion.score
            s.usage += r.usage
            s.cost_usd += r.cost_usd
            if r.status != "BUDGET":
                s.elapsed_s.append(r.elapsed_s)
            for m in r.models_served:
                s.served[m] += 1
    return list(stats.values())


def lens_sample(
    runs: Sequence[StockRun], n: int = 20, seed: int = 0
) -> list[tuple[str, AgentResult]]:
    """Up to n valid outputs, taken from the agents in turn so each is checked, in an
    order fixed by the seed."""
    rng = random.Random(seed)
    pools: dict[str, list[tuple[str, AgentResult]]] = {}
    for run in runs:
        for r in run.results:
            if r.opinion is not None:
                pools.setdefault(r.agent_id, []).append((run.symbol, r))
    for pool in pools.values():
        rng.shuffle(pool)
    picked: list[tuple[str, AgentResult]] = []
    order = sorted(pools)
    while len(picked) < n and any(pools.values()):
        for agent in order:
            if pools[agent] and len(picked) < n:
                picked.append(pools[agent].pop())
    return picked


# --- The report ----------------------------------------------------------------------------


def _int(x: float) -> str:
    return f"{round(x):,}"


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def render(
    runs: Sequence[StockRun],
    stats: Sequence[AgentStats],
    sample: Sequence[tuple[str, AgentResult]],
    *,
    as_of: date,
    settings: Settings,
    generated_at: datetime,
) -> str:
    council = settings.council
    done = [r for r in runs if r.results]
    lines = [
        f"# Round 1 eval, as of {as_of.isoformat()}",
        "",
        f"Generated {generated_at.isoformat(timespec='seconds')} on the standard API. Setup "
        f"`{council.setup}`; {council.parallel_agents} agents at a time. "
        f"{len(done)} of {len(runs)} stocks ran.",
        "",
        "## Per agent",
        "",
        "Token, search, cost and time columns are means per run. Invalid rate counts "
        "INVALID, FAILED and REFUSED over runs the budget caps let through.",
        "",
        "| Agent | Served by | Valid / runs | Invalid rate | Mean score | Input | Cache read "
        "| Output | of which thinking | Searches | Fetches | Cost $ | Time s (mean / max) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in stats:
        u = s.usage
        rate = "-" if s.invalid_rate is None else f"{s.invalid_rate:.0%}"
        mean = f"{statistics.mean(s.scores.values()):+.1f}" if s.scores else "-"
        served = ", ".join(f"{m} ({n})" for m, n in s.served.most_common()) or "-"
        time_s = (
            f"{statistics.mean(s.elapsed_s):.1f} / {max(s.elapsed_s):.1f}" if s.elapsed_s else "-"
        )
        lines.append(
            f"| {s.agent_id} | {served} | {s.statuses['VALID']} / {s.runs} | {rate} | {mean} "
            f"| {_int(s.per_run(u.input_tokens))} | {_int(s.per_run(u.cache_read_tokens))} "
            f"| {_int(s.per_run(u.output_tokens))} | {_int(s.per_run(u.thinking_tokens))} "
            f"| {s.per_run(u.web_search_requests):.1f} | {s.per_run(u.web_fetch_requests):.1f} "
            f"| {s.per_run(float(s.cost_usd)):.4f} | {time_s} |"
        )
    if done:
        costs = [float(r.cost_usd) for r in done]
        walls = [r.wall_s for r in done]
        lines += [
            "",
            "## Per stock (for SPEC section 12)",
            "",
            f"- Cost per stock, Round 1 only: mean ${statistics.mean(costs):.3f}, "
            f"max ${max(costs):.3f}, total ${sum(costs):.2f}.",
            f"- Wall time per stock with agents in parallel: mean {statistics.mean(walls):.0f} s, "
            f"max {max(walls):.0f} s.",
            "- Round 2, Round 3, the verifier and the Chair are not built yet (Phase 5); "
            "add them when they are.",
        ]
    lines += [
        "",
        "## Stocks",
        "",
        "| Stock | ISIN | Run | Wall s | Cost $ | Statuses |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in runs:
        status = r.error or ", ".join(
            f"{s} {n}" for s, n in sorted(Counter(x.status for x in r.results).items())
        )
        lines.append(
            f"| {r.symbol} | {r.isin or '-'} | {r.run_id or '-'} | {r.wall_s:.0f} "
            f"| {r.cost_usd:.4f} | {_cell(status)} |"
        )
    agents = [s.agent_id for s in stats]
    lines += [
        "",
        "## Scores",
        "",
        "| Stock | " + " | ".join(agents) + " |",
        "| --- |" + " --- |" * len(agents),
    ]
    by_agent = {s.agent_id: s for s in stats}
    for r in done:
        cells = [
            f"{by_agent[a].scores[r.symbol]:+d}" if r.symbol in by_agent[a].scores else "-"
            for a in agents
        ]
        lines.append(f"| {r.symbol} | " + " | ".join(cells) + " |")
    lines += [
        "",
        f"## Lens spot-check ({len(sample)} outputs)",
        "",
        "Read each output against its agent's mandate in services/council/agents/ and tick "
        "the box if it stayed in its lens. The done-when needs every one ticked.",
    ]
    for i, (symbol, picked) in enumerate(sample, 1):
        o = picked.opinion
        assert o is not None
        lines += [
            "",
            f"### {i}. {picked.agent_id} on {symbol}: {o.score:+d} ({o.stance})",
            "",
            f"- [ ] in lens. Thesis: {_cell(o.thesis)}",
            *(f"  - {kp.direction} {_cell(kp.claim)}" for kp in o.key_points),
        ]
    failures = [(run.symbol, a) for run in runs for a in run.results if a.status != "VALID"]
    if failures:
        lines += ["", "## Not valid", ""]
        for symbol, a in failures:
            lines.append(f"- {symbol}, {a.agent_id}: {a.status}. {_cell('; '.join(a.errors))}")
    lines += ["", DISCLAIMER, ""]
    return "\n".join(lines)
