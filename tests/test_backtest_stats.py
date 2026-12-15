"""Pure track-record maths: rank IC, t-statistics, calibration, costs, the evaluation
calendar and total returns. Expected values are worked by hand in the comments."""

import math
from datetime import date

import numpy as np
import pytest

from services.backtest.returns import (
    Action,
    Costs,
    StockSeries,
    Window,
    adjusted_dividends,
    benchmark_return,
    decile_of,
    evaluation_dates,
    total_return,
    windows,
)
from services.backtest.stats import (
    average_ranks,
    brier,
    distribution,
    logistic_fit,
    newey_west,
    paired_t,
    reliability,
    spearman,
)

# --- stats ------------------------------------------------------------------------------


def test_average_ranks_share_ties() -> None:
    assert average_ranks([10, 30, 20, 30]).tolist() == [1.0, 3.5, 2.0, 3.5]


def test_spearman_by_hand() -> None:
    # y ranks [1, 2, 3.5, 5, 3.5]; centred dx.dy = 8, dx^2 = 10, dy^2 = 9.5.
    assert spearman([1, 2, 3, 4, 5], [5, 6, 7, 8, 7]) == pytest.approx(8 / math.sqrt(95))
    assert spearman([1, 2, 3], [3, 2, 1]) == pytest.approx(-1.0)
    assert spearman([1, 2], [1, 2]) is None
    assert spearman([1, 1, 1], [1, 2, 3]) is None
    with pytest.raises(ValueError):
        spearman([1, 2, 3], [1, 2])


def test_paired_t_is_the_ordinary_t() -> None:
    # mean 2.5, sample sd sqrt(5/3), se = sd / 2.
    t = paired_t([1, 2, 3, 4])
    assert t.mean == 2.5
    assert t.se == pytest.approx(math.sqrt(5 / 3) / 2)
    assert t.t == pytest.approx(2.5 / (math.sqrt(5 / 3) / 2))
    assert newey_west([1, 2, 3, 4], 0) == t


def test_newey_west_lag_one_by_hand() -> None:
    # d = [-1.5, -0.5, 0.5, 1.5]; gamma0 = 1.25, gamma1 = 1.25 / 4; Bartlett weight 1/2.
    # var = (1.25 + 2 * 0.5 * 0.3125) / 4 * 4/3.
    t = newey_west([1, 2, 3, 4], 1)
    assert t.se == pytest.approx(math.sqrt(1.5625 / 3))
    assert t.t == pytest.approx(2.5 / math.sqrt(1.5625 / 3))
    assert t.lag == 1


def test_newey_west_edges() -> None:
    assert newey_west([]).mean is None
    one = newey_west([0.3])
    assert one.mean == 0.3 and one.t is None
    flat = newey_west([0.1, 0.1, 0.1])
    assert flat.se == 0.0 and flat.t is None
    assert newey_west([1, 2, 3], 10).t == newey_west([1, 2, 3], 2).t  # lag capped at n - 1
    with pytest.raises(ValueError):
        newey_west([1, 2], -1)


def test_logistic_fit_recovers_two_groups() -> None:
    # 2 of 10 hits at 0.2 and 8 of 10 at 0.8: the fit passes through both rates, so
    # b = 2 logit(0.8) / 0.6 and a = -logit(0.8) - 0.2 b.
    x = [0.2] * 10 + [0.8] * 10
    y = [1] * 2 + [0] * 8 + [1] * 8 + [0] * 2
    fit = logistic_fit(x, y)
    assert fit is not None and fit.converged
    lg = math.log(4)
    assert fit.b == pytest.approx(2 * lg / 0.6, abs=1e-4)
    assert fit.a == pytest.approx(-lg - 0.2 * 2 * lg / 0.6, abs=1e-4)
    assert fit.predict(0.2) == pytest.approx(0.2, abs=1e-5)
    assert fit.predict(0.8) == pytest.approx(0.8, abs=1e-5)
    assert fit.predict(-50) < 1e-6  # the stable branch for large negative z


def test_logistic_fit_refuses_what_it_cannot_fit() -> None:
    assert logistic_fit([0.5] * 5, [1, 0, 1, 0, 1]) is None  # too few
    assert logistic_fit([0.1 * i for i in range(12)], [1] * 12) is None  # one outcome
    with pytest.raises(ValueError, match="0 or 1"):
        logistic_fit([0.1 * i for i in range(12)], [0.5] * 6 + [1] * 6)
    with pytest.raises(ValueError):
        logistic_fit([0.1, 0.2], [1])
    # Perfect separation: the ridge keeps it finite and it reports no convergence.
    sep = logistic_fit([0.1] * 10 + [0.9] * 10, [0] * 10 + [1] * 10, max_iter=5)
    assert sep is not None and not sep.converged and math.isfinite(sep.b)


def test_brier_and_reliability() -> None:
    assert brier([0.8, 0.3], [1, 0]) == pytest.approx((0.04 + 0.09) / 2)
    assert brier([], []) is None
    with pytest.raises(ValueError):
        brier([0.5], [])
    bins = reliability([0.1, 0.15, 0.9, 1.0], [0, 1, 1, 1], bins=2)
    assert [(b.n, b.hit_rate) for b in bins] == [(2, 0.5), (2, 1.0)]
    assert bins[0].mean_forecast == pytest.approx(0.125)
    empty = reliability([0.9], [1], bins=4)
    assert empty[0].n == 0 and empty[0].hit_rate is None


def test_distribution() -> None:
    d = distribution([-0.1, 0.0, 0.1, 0.2, 0.3])
    assert (d.n, d.median, d.p25, d.p75) == (5, 0.1, 0.0, 0.2)
    assert d.share_positive == pytest.approx(0.6)
    assert distribution([]).median is None


# --- returns ----------------------------------------------------------------------------

D = [date(2026, 1, 29), date(2026, 1, 30), date(2026, 2, 2), date(2026, 2, 3), date(2026, 3, 2)]


def test_evaluation_dates_are_first_trading_days() -> None:
    assert evaluation_dates(D) == [(D[2], D[1]), (D[4], D[3])]
    # The first day of the series is never one: its previous trading day is unknown.
    assert evaluation_dates(D[2:]) == [(D[4], D[3])]


def test_windows_exit_before_the_next_evaluation_date() -> None:
    w = windows(D, 1)
    assert w == [Window(D[2], D[1], D[3]), Window(D[4], D[3], None)]
    assert windows(D, 2)[0].exit_day is None  # March + 1 month is not in the series
    with pytest.raises(ValueError):
        windows(D, 0)
    with pytest.raises(ValueError, match="increasing"):
        windows([D[1], D[0]], 1)


def test_decile_of() -> None:
    assert [decile_of(r, 100) for r in (1, 10, 11, 50, 51, 100)] == [10, 10, 9, 6, 5, 1]
    assert [decile_of(r, 5) for r in range(1, 6)] == [10, 8, 6, 4, 2]
    with pytest.raises(ValueError):
        decile_of(0, 10)
    with pytest.raises(ValueError):
        decile_of(11, 10)


def test_costs_round_trip() -> None:
    c = Costs(brokerage_pct=0.0, stt_pct=0.1, slippage_pct=0.2)
    assert c.per_side == pytest.approx(0.003)
    assert c.net(0.10) == pytest.approx(1.1 * 0.997 / 1.003 - 1)
    assert c.net(0.0) < 0  # a flat price still loses the costs
    with pytest.raises(ValueError):
        Costs(-0.1, 0.1, 0.2)
    with pytest.raises(ValueError):
        Costs(50, 50, 0)


def test_adjusted_dividends_divide_by_later_splits() -> None:
    acts = [
        Action("DIVIDEND", date(2026, 1, 10), cash_paise=1000),
        Action("SPLIT", date(2026, 3, 1), shares_before=1, shares_after=5),
        Action("DIVIDEND", date(2026, 3, 1), cash_paise=500),  # same day: per pre-split share
        Action("DIVIDEND", date(2026, 6, 1), cash_paise=300),
        Action("DIVIDEND", date(2026, 7, 1), cash_paise=0),  # ignored
        Action("BONUS", date(2026, 8, 1)),  # no ratio: factor 1
    ]
    assert adjusted_dividends(acts) == [
        (date(2026, 1, 10), 200.0),
        (date(2026, 3, 1), 100.0),
        (date(2026, 6, 1), 300.0),
    ]


def _series(divs: list[tuple[date, float]] | None = None) -> StockSeries:
    days = [date(2026, 2, 2), date(2026, 2, 3), date(2026, 2, 5), date(2026, 2, 6)]
    return StockSeries(
        days,
        np.array([100.0, 103.0, 101.0, 108.0]),
        np.array([102.0, 104.0, 100.0, 110.0]),
        divs or [],
    )


def test_total_return_reinvests_dividends_at_the_ex_date_close() -> None:
    # Ex-date Feb 4 is a holiday, so it lands on Feb 5 (close 100): 110/100 x 1.05.
    s = _series([(date(2026, 2, 4), 5.0)])
    t = total_return(s, date(2026, 2, 2), date(2026, 2, 6))
    assert t is not None
    assert t.gross == pytest.approx(110 / 100 * 1.05 - 1)
    assert t.exit_day == date(2026, 2, 6)
    # Bought at the open of the ex-date: no dividend.
    on_ex = total_return(s, date(2026, 2, 5), date(2026, 2, 6))
    assert on_ex is not None and on_ex.gross == pytest.approx(110 / 101 - 1)


def test_total_return_edges() -> None:
    s = _series([(date(2026, 3, 1), 5.0)])  # ex-date after the series: ignored
    assert total_return(s, date(2026, 2, 4), date(2026, 2, 6)) is None  # no trade on entry
    late = total_return(s, date(2026, 2, 2), date(2026, 2, 28))  # trading stopped: last close
    assert late is not None and late.exit_day == date(2026, 2, 6)
    assert total_return(s, date(2026, 2, 3), date(2026, 2, 2)) is None  # exit before entry
    with pytest.raises(ValueError):
        StockSeries([date(2026, 2, 2)], np.array([1.0, 2.0]), np.array([1.0]))


def test_benchmark_return_from_the_open_or_the_previous_close() -> None:
    w = Window(date(2026, 2, 2), date(2026, 1, 30), date(2026, 2, 27))
    tri = {date(2026, 1, 30): 100.0, date(2026, 2, 2): 102.0, date(2026, 2, 27): 107.1}
    oc = {date(2026, 2, 2): (101.0, 102.0)}
    assert benchmark_return(tri, oc, w) == pytest.approx(107.1 / 102 * 102 / 101 - 1)
    assert benchmark_return(tri, {}, w) == pytest.approx(0.071)
    assert benchmark_return(tri, oc, Window(w.eval_date, w.decision_day, None)) is None
    assert benchmark_return({date(2026, 2, 27): 1.0}, {}, w) is None
