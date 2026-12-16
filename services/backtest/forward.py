"""Forward evaluation: does the council beat the free factor screen? (SPEC "Success test")

The unit is one (ISIN, evaluation date). On each evaluation date (the first trading day
of a month, decision D3) the observation is the stock's latest valid verdict as of the
previous close: C is not null, the verdict's as_of is after the previous evaluation's
decision close and on or before this one (and within `max_verdict_age_days`), and it was
written before the evaluation date's 09:15 IST open. So a verdict counts on at most one
evaluation date, and re-running a stock within the month adds no observation. S is the
factor composite from the latest screen on or before the same close, ranked with
nightly.profile's weights (the screen that built the council list).

Outcomes (services/backtest/returns.py): buy at the evaluation date's open, sell at the
close before the next evaluation date (1 month, the primary horizon) or the one 3 months
on (secondary); net total return after costs, and excess over the Nifty 500 TRI.

Reported:
- per date and pooled, Spearman IC of C and of S on the same names, and the paired t on
  their difference (ordinary t at 1 month; Newey-West with lag 2 at 3 months, since
  monthly 3-month windows overlap);
- equal-weight baskets per date: BUY + ACCUMULATE, the top-N factor names, the TRI;
- hit rate and excess return by action band;
- the Brier score of Q on directional verdicts;
- logistic calibration of hit on stated confidence, pooled over the 5 analysts, and per
  analyst only once it has `calibration_min_per_agent` outcomes;
- ablations: council off (S alone), drop one analyst, advocates voting, Round 1 only;
- the count of dates against the 24-date bar, with the 12-date interim rule.

A hit is a call in the right direction: C (or an analyst's score) and the excess return
have the same sign. HOLD and NO CONSENSUS make no directional call, so they have no hit
rate and are left out of the Brier score. Calibrated confidence is reported, never fed
back into verdicts: that change belongs to aggregate.py and the owner.
"""

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

import psycopg
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from services.backtest.data import load_book, load_index_open_close, load_tri
from services.backtest.factor import costs_of, prune
from services.backtest.returns import (
    Costs,
    StockSeries,
    Window,
    benchmark_return,
    evaluation_dates,
    total_return,
    windows,
)
from services.backtest.stats import (
    TStat,
    brier,
    distribution,
    logistic_fit,
    newey_west,
    reliability,
    spearman,
)
from services.config import Settings, TrackRecordConfig
from services.council.aggregate import AnalystInput, ablation_conviction
from services.council.schemas import ADVOCATES, ANALYSTS
from services.factors.compute import latest_run, load_run
from services.factors.definitions import load_definitions, load_presets
from services.factors.engine import score_universe
from services.factors.profiles import screen_profile
from services.money import IST

log = logging.getLogger(__name__)
Conn = psycopg.Connection[TupleRow]

HORIZONS = (1, 3)
MARKET_OPEN = time(9, 15)
KEEP_RUNS = 30
ACTIONS = ("BUY", "ACCUMULATE", "HOLD", "REDUCE", "AVOID", "NO CONSENSUS")
DIRECTION = {"BUY": 1, "ACCUMULATE": 1, "REDUCE": -1, "AVOID": -1}
VARIANTS = ("council_off", *(f"drop_{a}" for a in ANALYSTS), "advocates_vote", "round1")


@dataclass
class Observation:
    eval_date: date
    isin: str
    verdict_id: int
    council_run_id: int
    verdict_as_of: date
    action: str
    conviction: float
    confidence: float | None
    composite: float | None
    variants: dict[str, float | None] = field(default_factory=dict)
    analysts: list[AnalystInput] = field(default_factory=list)
    ret: dict[int, float | None] = field(default_factory=dict)
    excess: dict[int, float | None] = field(default_factory=dict)
    exit: dict[int, date | None] = field(default_factory=dict)


@dataclass
class Basket:
    """One evaluation date's equal-weight baskets at 1 month (net returns)."""

    eval_date: date
    council: float | None
    council_n: int
    top: float | None
    top_n: int
    tri: float | None


# --- Loading --------------------------------------------------------------------------------


def _analysts(inputs: Mapping[str, Any]) -> list[AnalystInput]:
    """The post-debate analyst inputs exactly as the verdict stored them."""
    out: list[AnalystInput] = []
    for a in ANALYSTS:
        x = inputs.get(a) or {}
        if x.get("valid"):
            out.append(
                AnalystInput(
                    a,
                    float(x["score"]),
                    float(x["confidence"]),
                    valid=True,
                    false_share=float(x.get("false_share", 0.0)),
                )
            )
    return out


def _members(
    conn: Conn, run_ids: Sequence[int]
) -> tuple[dict[tuple[int, str, int], tuple[float, float]], dict[tuple[int, str, int], float]]:
    """Every valid output (score, confidence) and every output's false share f, by
    (council run, agent, round), from the audit tables."""
    outputs = {
        (r, a, n): (float(s), float(c))
        for r, a, n, s, c in conn.execute(
            """
            SELECT run_id, agent_id, round, (opinion->>'score')::float8,
                   (opinion->>'confidence')::float8
            FROM agent_outputs
            WHERE run_id = ANY(%s) AND status = 'VALID' AND opinion IS NOT NULL
            """,
            (list(run_ids),),
        )
    }
    false_share = {
        (r, a, n): f
        for r, a, n, f in conn.execute(
            """
            SELECT run_id, agent_id, round, avg((label = 'false')::int)::float8
            FROM council_claim_labels
            WHERE run_id = ANY(%s) AND kind = 'key_point'
            GROUP BY run_id, agent_id, round
            """,
            (list(run_ids),),
        )
    }
    return outputs, false_share


def _agent_weights(
    conn: Conn, profile: str | None, cache: dict[str | None, dict[str, float]]
) -> dict[str, float]:
    """w for all 7 agents: presets.yaml, overlaid by a saved profile's agent weights."""
    if profile not in cache:
        weights = dict(load_presets().agent_weights)
        if profile is not None:
            row = conn.execute(
                "SELECT agent_weights FROM weight_profiles WHERE name = %s", (profile,)
            ).fetchone()
            if row is not None:
                weights |= {k: float(v) for k, v in row[0].items()}
        cache[profile] = weights
    return cache[profile]


def variant_scores(
    analysts: Sequence[AnalystInput],
    weights: Mapping[str, float],
    advocate_rounds: Mapping[str, int | None],
    agent_weights: Mapping[str, float],
    outputs: Mapping[tuple[int, str, int], tuple[float, float]],
    false_share: Mapping[tuple[int, str, int], float],
    run_id: int,
) -> dict[str, float | None]:
    """The ablation scores for one verdict (council off is filled in from S later)."""
    out: dict[str, float | None] = {}
    for a in ANALYSTS:
        out[f"drop_{a}"] = ablation_conviction([x for x in analysts if x.agent_id != a], weights)
    advocates: list[AnalystInput] = []
    for a in ADVOCATES:
        n = advocate_rounds.get(a)
        if n is not None and (got := outputs.get((run_id, a, n))) is not None:
            advocates.append(
                AnalystInput(a, got[0], got[1], false_share=false_share.get((run_id, a, n), 0.0))
            )
    adv_w: dict[str, float] = dict(weights)
    adv_w.update({a: agent_weights[a] for a in ADVOCATES})
    out["advocates_vote"] = (
        ablation_conviction([*analysts, *advocates], adv_w)
        if len(advocates) == len(ADVOCATES)
        else None
    )
    round1 = [
        AnalystInput(a, got[0], got[1], false_share=false_share.get((run_id, a, 1), 0.0))
        for a in ANALYSTS
        if (got := outputs.get((run_id, a, 1))) is not None
    ]
    out["round1"] = ablation_conviction(round1, weights)
    return out


def verdicts_for(
    conn: Conn,
    eval_date: date,
    decision_day: date,
    max_age_days: int,
    previous_decision: date | None = None,
) -> list[tuple[Any, ...]]:
    """The latest valid verdict per stock issued since the previous evaluation's decision
    close, as of this decision close, and written before the evaluation date's open.

    Without the previous-decision bound, a verdict made on one decision day would still be
    under `max_age_days` old at the next and count twice, repeating the same C on two
    dates and overstating the t-statistics.
    """
    cutoff = datetime.combine(eval_date, MARKET_OPEN, tzinfo=IST)
    lower = decision_day - timedelta(days=max_age_days)
    if previous_decision is not None:
        lower = max(lower, previous_decision)
    return conn.execute(
        """
        SELECT DISTINCT ON (isin) id, run_id, isin, as_of, action, conviction, confidence,
               inputs, weights, advocates, weight_profile
        FROM council_verdicts
        WHERE conviction IS NOT NULL AND as_of <= %s AND as_of > %s AND at < %s
        ORDER BY isin, as_of DESC, at DESC, id DESC
        """,
        (decision_day, lower, cutoff),
    ).fetchall()


@dataclass
class ScreenOn:
    as_of: date
    composite: dict[str, float]
    top: list[str]


def screen_on(conn: Conn, settings: Settings, decision_day: date) -> ScreenOn | None:
    """S for every ranked stock from the latest screen on or before the decision day."""
    cfg = settings.track_record
    run = latest_run(conn, decision_day)
    if run is None or run.as_of < decision_day - timedelta(days=cfg.screen_max_age_days):
        return None
    stocks, values = load_run(conn, run.id)
    weights, gates = screen_profile(conn, settings.nightly.profile)
    presets = load_presets()
    res = score_universe(
        stocks,
        values,
        load_definitions(),
        weights,
        gates,
        coverage_min=presets.coverage_min,
        min_group_size=presets.min_group_size,
    )
    ranked = res.ranked
    return ScreenOn(
        run.as_of,
        {s.isin: float(s.composite) for s in ranked if s.composite is not None},
        [s.isin for s in ranked[: cfg.top_basket]],
    )


# --- Outcomes ---------------------------------------------------------------------------------


def _mean(xs: Iterable[float]) -> float | None:
    v = list(xs)
    return sum(v) / len(v) if v else None


def measure(
    obs: Sequence[Observation],
    tops: Mapping[date, Sequence[str]],
    trading_days: Sequence[date],
    tri: dict[date, float],
    index_oc: dict[date, tuple[float, float]],
    book: Mapping[str, StockSeries],
    costs: Costs,
) -> list[Basket]:
    """Fill each observation's outcomes in place and return the 1-month baskets."""
    wins: dict[int, dict[date, Window]] = {
        h: {w.eval_date: w for w in windows(trading_days, h)} for h in HORIZONS
    }
    bench = {
        h: {e: benchmark_return(tri, index_oc, w) for e, w in wins[h].items()} for h in HORIZONS
    }

    def net(isin: str, w: Window | None) -> tuple[float, date] | None:
        s = book.get(isin)
        if w is None or w.exit_day is None or s is None:
            return None
        t = total_return(s, w.eval_date, w.exit_day)
        return (costs.net(t.gross), t.exit_day) if t else None

    for o in obs:
        for h in HORIZONS:
            o.ret[h] = o.excess[h] = o.exit[h] = None
            got = net(o.isin, wins[h].get(o.eval_date))
            b = bench[h].get(o.eval_date)
            if got is not None and b is not None:
                o.ret[h], o.exit[h] = got
                o.excess[h] = got[0] - b

    dates = sorted({o.eval_date for o in obs} | set(tops))
    baskets: list[Basket] = []
    for e in dates:
        w = wins[1].get(e)
        council = [
            r
            for o in obs
            if o.eval_date == e and o.action in ("BUY", "ACCUMULATE")
            if (r := o.ret[1]) is not None
        ]
        top = [g[0] for i in tops.get(e, []) if (g := net(i, w)) is not None]
        baskets.append(
            Basket(e, _mean(council), len(council), _mean(top), len(top), bench[1].get(e))
        )
    return baskets


# --- The report ----------------------------------------------------------------------------


def _t(x: TStat) -> dict[str, Any]:
    return asdict(x)


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def _ic_pairs(
    obs: Sequence[Observation], h: int, score: Callable[[Observation], float | None]
) -> tuple[list[float], list[float], list[float]] | None:
    """(variant scores, C, excess) on the names where all three exist."""
    rows = [
        (v, o.conviction, x)
        for o in obs
        if (x := o.excess.get(h)) is not None and (v := score(o)) is not None
    ]
    if not rows:
        return None
    return [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows]


def build_report(
    obs: Sequence[Observation],
    baskets: Sequence[Basket],
    cfg: TrackRecordConfig,
) -> dict[str, Any]:
    by_date: dict[date, list[Observation]] = defaultdict(list)
    for o in obs:
        by_date[o.eval_date].append(o)
    dates = sorted(by_date)

    # Per date: IC of C and of S on the same names, at both horizons.
    per_date: list[dict[str, Any]] = []
    counted: dict[int, list[tuple[date, float, float]]] = {h: [] for h in HORIZONS}
    basket_of = {b.eval_date: b for b in baskets}
    for d in dates:
        row: dict[str, Any] = {"eval_date": d.isoformat(), "names": len(by_date[d])}
        for h in HORIZONS:
            pairs = _ic_pairs(by_date[d], h, lambda o: o.composite)
            n = len(pairs[0]) if pairs else 0
            ic_s = spearman(pairs[0], pairs[2]) if pairs else None
            ic_c = spearman(pairs[1], pairs[2]) if pairs else None
            ok = n >= cfg.min_names and ic_c is not None and ic_s is not None
            row[f"{h}m"] = {
                "scored": n,
                "ic_c": ic_c,
                "ic_s": ic_s,
                "diff": ic_c - ic_s if ic_c is not None and ic_s is not None else None,
                "counted": ok,
            }
            if ok:
                assert ic_c is not None and ic_s is not None
                counted[h].append((d, ic_c, ic_s))
        b = basket_of.get(d)
        row["baskets"] = asdict(b) | {"eval_date": d.isoformat()} if b else None
        per_date.append(row)

    primary: dict[str, Any] = {}
    for h in HORIZONS:
        got = counted[h]
        primary[f"{h}m"] = {
            "dates": len(got),
            "mean_ic_c": _mean(c for _, c, _ in got),
            "mean_ic_s": _mean(s for _, _, s in got),
            "diff": _t(newey_west([c - s for _, c, s in got], h - 1)),
        }

    n_dates = len(counted[1])
    diff = primary["1m"]["diff"]
    if n_dates < cfg.interim_at:
        stage, reading = "collecting", "Too few dates for any reading."
    elif n_dates < cfg.date_bar:
        stage = "interim"
        stop = diff["mean"] is not None and diff["mean"] <= 0 and (diff["t"] or 0) <= -1
        reading = (
            "Incremental IC is at or below 0 with t <= -1: move the council to the Lean "
            "setup or stop it."
            if stop
            else "Directional only: no claim that the council works before the bar."
        )
    else:
        stage = "decision"
        passed = diff["mean"] is not None and diff["mean"] > 0 and (diff["t"] or 0) >= 2
        reading = (
            "Passed: the council beats the factor screen on the same names (t >= 2)."
            if passed
            else "Not passed: the council has not beaten the factor screen with t >= 2."
        )
    date_count = {
        "counted": n_dates,
        "bar": cfg.date_bar,
        "interim_at": cfg.interim_at,
        "stage": stage,
        "reading": reading,
        "pending": sum(1 for o in obs if o.excess.get(1) is None),
    }

    # Baskets: dates where the council basket, the top-N basket and the TRI all finished.
    full = [b for b in baskets if b.council is not None and b.top is not None and b.tri is not None]

    def growth(xs: Iterable[float]) -> float:
        g = 1.0
        for x in xs:
            g *= 1 + x
        return g - 1

    basket_report = {
        "dates": len(full),
        "dates_without_council_basket": sum(
            1 for b in baskets if b.council is None and b.tri is not None
        ),
        "mean": {
            "council": _mean(b.council for b in full if b.council is not None),
            "top": _mean(b.top for b in full if b.top is not None),
            "tri": _mean(b.tri for b in full if b.tri is not None),
        },
        "cumulative": {
            "council": growth(b.council for b in full if b.council is not None),
            "top": growth(b.top for b in full if b.top is not None),
            "tri": growth(b.tri for b in full if b.tri is not None),
        },
        "council_minus_tri": _t(
            newey_west(
                [b.council - b.tri for b in full if b.council is not None and b.tri is not None]
            )
        ),
        "council_minus_top": _t(
            newey_west(
                [b.council - b.top for b in full if b.council is not None and b.top is not None]
            )
        ),
        "top_n": cfg.top_basket,
    }

    # Action bands.
    bands: list[dict[str, Any]] = []
    for action in ACTIONS:
        row = {"action": action}
        for h in HORIZONS:
            xs = [x for o in obs if o.action == action and (x := o.excess.get(h)) is not None]
            dist = distribution(xs)
            direction = DIRECTION.get(action)
            hits = [_sign(x) == direction for x in xs if x != 0] if direction else []
            row[f"{h}m"] = {
                "n": dist.n,
                "hit_rate": sum(hits) / len(hits) if hits else None,
                "share_beating_tri": dist.share_positive,
                "mean_excess": dist.mean,
                "median_excess": dist.median,
            }
        bands.append(row)

    # Brier score of Q on directional calls at 1 month.
    q_rows = [
        (o.confidence, float(_sign(x) == _sign(o.conviction)))
        for o in obs
        if o.action in DIRECTION
        and o.confidence is not None
        and (x := o.excess.get(1)) is not None
        and x != 0
    ]
    base = _mean(y for _, y in q_rows)
    brier_report = {
        "n": len(q_rows),
        "brier": brier([p for p, _ in q_rows], [y for _, y in q_rows]),
        "base_rate": base,
        "reference": base * (1 - base) if base is not None else None,
        "bins": [asdict(b) for b in reliability([p for p, _ in q_rows], [y for _, y in q_rows])]
        if q_rows
        else [],
    }

    # Calibration of analysts' stated confidence.
    agent_rows: list[tuple[str, float, float]] = []
    for o in obs:
        x = o.excess.get(1)
        if x is None or x == 0:
            continue
        for a in o.analysts:
            if a.score != 0:
                agent_rows.append((a.agent_id, a.confidence, float(_sign(a.score) == _sign(x))))

    def fit_json(rows: Sequence[tuple[str, float, float]], min_n: int) -> dict[str, Any]:
        fit = (
            logistic_fit([c for _, c, _ in rows], [y for _, _, y in rows], min_n=min_n)
            if len(rows) >= min_n
            else None
        )
        return {
            "n": len(rows),
            "hit_rate": _mean(y for _, _, y in rows),
            "mean_confidence": _mean(c for _, c, _ in rows),
            "fit": asdict(fit) if fit else None,
            "needs": max(0, min_n - len(rows)),
        }

    calibration = {
        "pooled": fit_json(agent_rows, cfg.calibration_min_pooled)
        | {
            "bins": [
                asdict(b)
                for b in reliability([c for _, c, _ in agent_rows], [y for _, _, y in agent_rows])
            ]
            if agent_rows
            else []
        },
        "per_agent": {
            a: fit_json([r for r in agent_rows if r[0] == a], cfg.calibration_min_per_agent)
            for a in ANALYSTS
        },
        "min_per_agent": cfg.calibration_min_per_agent,
    }

    # Ablations on the dates that count, each against the full council on the same names.
    counted_dates = {d for d, _, _ in counted[1]}
    ablations: list[dict[str, Any]] = [
        {
            "variant": "council",
            "dates": n_dates,
            "mean_ic": primary["1m"]["mean_ic_c"],
            "mean_ic_council": primary["1m"]["mean_ic_c"],
            "diff": None,
            "reading": None,
        }
    ]
    for v in VARIANTS:
        ics: list[tuple[float, float]] = []
        for d in sorted(counted_dates):
            pairs = _ic_pairs(by_date[d], 1, _variant(v))
            if pairs is None or len(pairs[0]) < cfg.min_names:
                continue
            ic_v, ic_c = spearman(pairs[0], pairs[2]), spearman(pairs[1], pairs[2])
            if ic_v is not None and ic_c is not None:
                ics.append((ic_v, ic_c))
        t = newey_west([a - b for a, b in ics])
        ablations.append(
            {
                "variant": v,
                "dates": len(ics),
                "mean_ic": _mean(a for a, _ in ics),
                "mean_ic_council": _mean(b for _, b in ics),
                "diff": _t(t),
                "reading": _reading(v, t, cfg.date_bar),
            }
        )

    return {
        "date_count": date_count,
        "primary": primary,
        "per_date": per_date,
        "baskets": basket_report,
        "bands": bands,
        "brier": brier_report,
        "calibration": calibration,
        "ablations": ablations,
        "observations": len(obs),
        "first_date": dates[0].isoformat() if dates else None,
        "last_date": dates[-1].isoformat() if dates else None,
    }


def _variant(name: str) -> Callable[[Observation], float | None]:
    return lambda o: o.variants.get(name)


def _reading(variant: str, t: TStat, bar: int) -> str:
    """What the ablation says, in words, once there are enough dates. The diff is the
    variant's IC minus the full council's, on the same names."""
    if t.n < bar:
        return f"{t.n} of {bar} dates: no reading yet."
    mean, tt = t.mean or 0.0, t.t or 0.0
    if variant == "council_off":
        return (
            "The factor screen alone ranks better than the council."
            if mean > 0
            else "See the primary test."
        )
    if variant.startswith("drop_"):
        agent = variant.removeprefix("drop_")
        return (
            f"{agent} adds IC (t <= -2 when dropped)."
            if tt <= -2
            else f"No evidence {agent} adds IC: a candidate to cut."
        )
    if variant == "advocates_vote":
        return (
            "Letting the advocates vote raises IC: decision D2 could flip."
            if tt >= 2
            else "No evidence the advocates' votes help: keep D2."
        )
    return (
        "The debate adds IC over Round 1 (t <= -2 for Round 1 alone)."
        if tt <= -2
        else "No evidence the debate adds IC over Round 1: a candidate to cut Rounds 2-3."
    )


# --- The run ------------------------------------------------------------------------------


def evaluate(
    conn: Conn, settings: Settings, *, end: date | None = None
) -> tuple[list[Observation], list[Basket], date | None, bool]:
    """Observations and baskets from the stored verdicts, screens and prices. Returns
    (observations, baskets, last trading day, whether the TRI is approximate)."""
    cfg = settings.track_record
    first = conn.execute(
        "SELECT min(as_of) FROM council_verdicts WHERE conviction IS NOT NULL"
    ).fetchone()
    first_verdict: date | None = first[0] if first else None
    tri, approximate = load_tri(conn, None, end)
    days = sorted(tri)
    if not days:
        raise ValueError("no Nifty 500 TRI loaded: run make ingest before the track record")
    if first_verdict is None:
        return [], [], days[-1], approximate
    all_evals = evaluation_dates(days)
    previous = {e: all_evals[i - 1][1] for i, (e, _) in enumerate(all_evals) if i > 0}
    evals = [(e, d) for e, d in all_evals if d >= first_verdict]
    obs: list[Observation] = []
    tops: dict[date, list[str]] = {}
    weight_cache: dict[str | None, dict[str, float]] = {}
    for e, d in evals:
        rows = verdicts_for(conn, e, d, cfg.max_verdict_age_days, previous.get(e))
        screen = screen_on(conn, settings, d)
        if screen is not None:
            tops[e] = screen.top
        if not rows:
            continue
        outputs, false_share = _members(conn, [r[1] for r in rows])
        for vid, run_id, isin, as_of, action, c, q, inputs, weights, advocates, profile in rows:
            analysts = _analysts(inputs)
            o = Observation(
                eval_date=e,
                isin=isin,
                verdict_id=vid,
                council_run_id=run_id,
                verdict_as_of=as_of,
                action=action,
                conviction=float(c),
                confidence=float(q) if q is not None else None,
                composite=screen.composite.get(isin) if screen else None,
                analysts=analysts,
            )
            o.variants = {"council_off": o.composite} | variant_scores(
                analysts,
                {k: float(v) for k, v in weights.items()},
                {a: (advocates.get(a) or {}).get("round") for a in ADVOCATES},
                _agent_weights(conn, profile, weight_cache),
                outputs,
                false_share,
                run_id,
            )
            obs.append(o)
    if obs or tops:
        start = min([o.eval_date for o in obs] + list(tops))
        isins = {o.isin for o in obs} | {i for t in tops.values() for i in t}
        book = load_book(conn, isins, start, days[-1])
        index_oc = load_index_open_close(conn, start, days[-1])
        baskets = measure(obs, tops, days, tri, index_oc, book, costs_of(settings))
    else:
        baskets = []
    return obs, baskets, days[-1], approximate


def run_track_record(
    conn: Conn,
    settings: Settings,
    *,
    now: datetime,
    end: date | None = None,
    progress: Callable[[str], None] = log.info,
) -> int:
    """Evaluate and store a snapshot; returns the track_record_runs id."""
    cfg = settings.track_record
    params = {
        "costs": asdict(costs_of(settings)),
        "profile": settings.nightly.profile,
        "min_names": cfg.min_names,
        "max_verdict_age_days": cfg.max_verdict_age_days,
        "screen_max_age_days": cfg.screen_max_age_days,
        "top_basket": cfg.top_basket,
        "date_bar": cfg.date_bar,
        "interim_at": cfg.interim_at,
    }
    row = conn.execute(
        "INSERT INTO track_record_runs (started_at, status, params) "
        "VALUES (%s, 'running', %s) RETURNING id",
        (now, Jsonb(params)),
    ).fetchone()
    assert row is not None
    run_id = int(row[0])
    try:
        obs, baskets, last_day, approximate = evaluate(conn, settings, end=end)
        report = build_report(obs, baskets, cfg) | {
            "benchmark_approximate": approximate,
            "costs": params["costs"],
        }
        with (
            conn.cursor() as cur,
            cur.copy(
                "COPY track_record_observations (run_id, eval_date, isin, verdict_id, "
                "council_run_id, verdict_as_of, action, conviction, confidence, composite, "
                "variants, ret_1m, excess_1m, exit_1m, ret_3m, excess_3m, exit_3m) FROM STDIN"
            ) as copy,
        ):
            for o in obs:
                copy.write_row(
                    (
                        run_id,
                        o.eval_date,
                        o.isin,
                        o.verdict_id,
                        o.council_run_id,
                        o.verdict_as_of,
                        o.action,
                        o.conviction,
                        o.confidence,
                        o.composite,
                        Jsonb(o.variants),
                        o.ret[1],
                        o.excess[1],
                        o.exit[1],
                        o.ret[3],
                        o.excess[3],
                        o.exit[3],
                    )
                )
        conn.execute(
            "UPDATE track_record_runs SET status = 'done', finished_at = %s, as_of = %s, "
            "report = %s WHERE id = %s",
            (datetime.now(now.tzinfo), last_day, Jsonb(report), run_id),
        )
        progress(
            f"track record {run_id}: {len(obs)} observations, "
            f"{report['date_count']['counted']} of {cfg.date_bar} dates"
        )
    except Exception as exc:
        conn.execute(
            "UPDATE track_record_runs SET status = 'failed', finished_at = %s, error = %s "
            "WHERE id = %s",
            (datetime.now(now.tzinfo), str(exc)[:2000], run_id),
        )
        raise
    prune(conn, "track_record_runs", KEEP_RUNS)
    return run_id
