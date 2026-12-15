"""Trade maths for the backtest and the forward evaluation. Pure, no I/O.

Conventions (SPEC "Success test"):
- Evaluation dates are the first trading day of each month (decision D3). The decision
  uses data up to the previous trading day's close; the position opens at the
  evaluation date's open and closes at the close of the trading day before the
  evaluation date `horizon` months later. Monthly 1-month windows therefore don't
  overlap; 3- and 6-month windows do.
- Stock returns are total returns: prices are split-adjusted by the vendors, and each
  dividend is reinvested at the close of its ex-date (the first trading day on or after
  it), the same convention as services/ingest/corporate_actions.total_return_index.
  A position bought at the open of an ex-date does not get that dividend.
- Costs per side are brokerage + STT + slippage, as a share of the trade value: buy
  at open x (1 + side), sell at close x (1 - side).
- If a stock stops trading inside the window (suspended or delisted), the position is
  valued at its last close. That is optimistic for a stock that never trades again.
"""

import bisect
import itertools
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import numpy.typing as npt

FloatArray = npt.NDArray[np.float64]


@dataclass(frozen=True)
class Costs:
    """Per side, in percent of trade value."""

    brokerage_pct: float
    stt_pct: float
    slippage_pct: float

    def __post_init__(self) -> None:
        if min(self.brokerage_pct, self.stt_pct, self.slippage_pct) < 0:
            raise ValueError("costs cannot be negative")
        if self.per_side >= 1:
            raise ValueError("costs per side must be under 100%")

    @property
    def per_side(self) -> float:
        return (self.brokerage_pct + self.stt_pct + self.slippage_pct) / 100

    def net(self, gross: float) -> float:
        """A gross return after buying and selling once."""
        s = self.per_side
        return (1 + gross) * (1 - s) / (1 + s) - 1


# --- Calendar ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Window:
    eval_date: date  # entry at this day's open
    decision_day: date  # data up to this close
    exit_day: date | None  # None: the horizon has not finished yet


def evaluation_dates(trading_days: Sequence[date]) -> list[tuple[date, date]]:
    """(evaluation date, decision day): each trading day that starts a new month, with
    the trading day before it. The first day of the series is never one, because its
    previous trading day is unknown."""
    out: list[tuple[date, date]] = []
    for prev, day in itertools.pairwise(trading_days):
        if (day.year, day.month) != (prev.year, prev.month):
            out.append((day, prev))
    return out


def windows(trading_days: Sequence[date], horizon_months: int) -> list[Window]:
    """One window per evaluation date. The exit is the trading day before the evaluation
    date `horizon_months` later, so it is known only once that date is in the series."""
    if horizon_months < 1:
        raise ValueError("horizon must be at least one month")
    days = list(trading_days)
    if any(b <= a for a, b in itertools.pairwise(days)):
        raise ValueError("trading days must be strictly increasing")
    evals = evaluation_dates(days)
    out: list[Window] = []
    for i, (e, d) in enumerate(evals):
        exit_day = evals[i + horizon_months][1] if i + horizon_months < len(evals) else None
        out.append(Window(e, d, exit_day))
    return out


def decile_of(rank: int, ranked: int) -> int:
    """10 for the best-ranked tenth of the ranked universe, 1 for the worst."""
    if not 1 <= rank <= ranked:
        raise ValueError(f"rank {rank} outside 1..{ranked}")
    return 10 - (rank - 1) * 10 // ranked


# --- Total returns ----------------------------------------------------------------------


@dataclass(frozen=True)
class Action:
    """A corporate action as stored: share ratio for splits and bonuses, cash for dividends."""

    action_type: str
    ex_date: date
    cash_paise: int | None = None
    shares_before: int | None = None
    shares_after: int | None = None

    @property
    def share_factor(self) -> float:
        if self.action_type in ("SPLIT", "BONUS") and self.shares_before and self.shares_after:
            return self.shares_after / self.shares_before
        return 1.0


def adjusted_dividends(actions: Iterable[Action]) -> list[tuple[date, float]]:
    """(ex-date, cash in paise per current share) for split-adjusted prices.

    A dividend is per share held on its ex-date, so it is divided by every later split or
    bonus factor, and by one on the same day (the cash is per pre-split share while the
    price is post-split), matching total_return_index.
    """
    acts = sorted(actions, key=lambda a: a.ex_date)
    splits = [a for a in acts if a.share_factor != 1]
    out: list[tuple[date, float]] = []
    for a in acts:
        if a.action_type != "DIVIDEND" or not a.cash_paise:
            continue
        cash = float(a.cash_paise)
        for s in splits:
            if s.ex_date >= a.ex_date:
                cash /= s.share_factor
        out.append((a.ex_date, cash))
    return out


@dataclass
class StockSeries:
    """One stock's daily opens and closes (paise, split-adjusted) and its dividends."""

    dates: list[date]
    opens: FloatArray
    closes: FloatArray
    dividends: list[tuple[date, float]] = field(default_factory=list)
    _div_idx: list[tuple[int, float]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not (len(self.dates) == self.opens.size == self.closes.size):
            raise ValueError("dates, opens and closes must line up")
        idx: list[tuple[int, float]] = []
        for ex, cash in self.dividends:
            k = bisect.bisect_left(self.dates, ex)  # first trading day on or after the ex-date
            if k < len(self.dates):
                idx.append((k, cash))
        self._div_idx = idx


@dataclass(frozen=True)
class Trade:
    gross: float  # total return, before costs
    exit_day: date  # the last close used: earlier than the window exit if trading stopped


def total_return(s: StockSeries, entry: date, exit_day: date) -> Trade | None:
    """Buy at `entry`'s open, hold to the last close on or before `exit_day`.

    None when the stock did not trade on the entry day (it could not be bought).
    """
    i = bisect.bisect_left(s.dates, entry)
    if i == len(s.dates) or s.dates[i] != entry:
        return None
    j = bisect.bisect_right(s.dates, exit_day) - 1
    if j < i:
        return None
    growth = float(s.closes[j] / s.opens[i])
    for k, cash in s._div_idx:
        if i < k <= j:
            growth *= 1 + cash / float(s.closes[k])
    return Trade(growth - 1, s.dates[j])


def benchmark_return(
    tri: dict[date, float],
    index_open_close: dict[date, tuple[float, float]],
    w: Window,
) -> float | None:
    """The benchmark over the same window as a stock bought at the open.

    The TRI has closes only. When the price index's open and close exist for the entry
    day, the entry-day return from the open is taken from the price index; otherwise the
    window starts at the decision day's close, which adds the overnight gap.
    """
    if w.exit_day is None or w.exit_day not in tri:
        return None
    oc = index_open_close.get(w.eval_date)
    if w.eval_date in tri and oc is not None and oc[0] > 0:
        return tri[w.exit_day] / tri[w.eval_date] * (oc[1] / oc[0]) - 1
    if w.decision_day in tri:
        return tri[w.exit_day] / tri[w.decision_day] - 1
    return None
