"""Statistics for the track record (SPEC "Success test", section 13). Pure numpy, no I/O.

- Spearman rank IC with tied values sharing their average rank.
- The paired t-statistic on per-date differences. Monthly 1-month windows don't overlap,
  so this is the ordinary one-sample t.
- Newey-West t for overlapping windows: 3-month returns measured every month overlap by
  2 months, so their errors are correlated and the ordinary t overstates significance.
  Bartlett weights with lag = horizon - 1 and the n/(n-1) small-sample factor, so lag 0
  gives exactly the ordinary t.
- A two-parameter logistic fit of hit (0/1) on stated confidence, for calibration.
- The Brier score, and summaries of a return distribution.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

FloatArray = npt.NDArray[np.float64]


def _arr(x: Sequence[float] | FloatArray) -> FloatArray:
    return np.asarray(x, dtype=np.float64)


def average_ranks(x: Sequence[float] | FloatArray) -> FloatArray:
    """Ranks 1..n; tied values share their average rank."""
    a = _arr(x)
    order = np.argsort(a, kind="mergesort")
    ranks = np.empty(a.size, dtype=np.float64)
    sorted_a = a[order]
    i = 0
    while i < a.size:
        j = i
        while j + 1 < a.size and sorted_a[j + 1] == sorted_a[i]:
            j += 1
        ranks[order[i : j + 1]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(x: Sequence[float] | FloatArray, y: Sequence[float] | FloatArray) -> float | None:
    """Spearman rank correlation, or None with fewer than 3 pairs or a constant side."""
    a, b = _arr(x), _arr(y)
    if a.size != b.size:
        raise ValueError("spearman needs paired values")
    if a.size < 3:
        return None
    ra, rb = average_ranks(a), average_ranks(b)
    ra -= ra.mean()
    rb -= rb.mean()
    denom = math.sqrt(float((ra**2).sum() * (rb**2).sum()))
    if denom == 0:
        return None
    return float((ra * rb).sum() / denom)


@dataclass(frozen=True)
class TStat:
    n: int
    mean: float | None
    se: float | None
    t: float | None
    lag: int = 0  # Newey-West lag; 0 is the ordinary t


def newey_west(x: Sequence[float] | FloatArray, lag: int = 0) -> TStat:
    """Mean of x and its t-statistic with a Newey-West standard error.

    se^2 = (gamma_0 + 2 sum_{l=1..L} (1 - l/(L+1)) gamma_l) / n * n/(n-1), where
    gamma_l = sum_t (x_t - mean)(x_{t-l} - mean) / n. The lag is capped at n - 1.
    """
    if lag < 0:
        raise ValueError("lag must be >= 0")
    a = _arr(x)
    n = int(a.size)
    if n == 0:
        return TStat(0, None, None, None, lag)
    mean = float(a.mean())
    if n < 2:
        return TStat(n, mean, None, None, lag)
    if float(a.max() - a.min()) == 0:  # constant: no spread, no t
        return TStat(n, mean, 0.0, None, lag)
    d = a - mean
    lag_used = min(lag, n - 1)
    var = float(d @ d) / n
    for el in range(1, lag_used + 1):
        var += 2 * (1 - el / (lag_used + 1)) * float(d[el:] @ d[:-el]) / n
    var = var / n * n / (n - 1)
    if var <= 0:  # pragma: no cover - Bartlett weights keep it non-negative
        return TStat(n, mean, None, None, lag)
    se = math.sqrt(var)
    return TStat(n, mean, se, mean / se, lag)


def paired_t(diffs: Sequence[float] | FloatArray) -> TStat:
    """The ordinary paired t-statistic on per-date differences (Newey-West with lag 0)."""
    return newey_west(diffs, 0)


@dataclass(frozen=True)
class LogisticFit:
    """P(hit) = 1 / (1 + exp(-(a + b * confidence)))."""

    a: float
    b: float
    n: int
    converged: bool

    def predict(self, confidence: float) -> float:
        z = self.a + self.b * confidence
        return 1 / (1 + math.exp(-z)) if z >= 0 else math.exp(z) / (1 + math.exp(z))


def logistic_fit(
    x: Sequence[float] | FloatArray,
    y: Sequence[float] | FloatArray,
    *,
    min_n: int = 10,
    ridge: float = 1e-6,
    max_iter: int = 50,
) -> LogisticFit | None:
    """Two-parameter logistic regression by Newton-Raphson (IRLS).

    None with fewer than `min_n` outcomes, or when every outcome is the same (there is
    nothing to fit). A tiny ridge keeps a perfectly separated sample from diverging;
    `converged` is False when the steps never settled.
    """
    xs, ys = _arr(x), _arr(y)
    if xs.size != ys.size:
        raise ValueError("logistic_fit needs paired values")
    if xs.size < min_n or ys.min() == ys.max():
        return None
    if not np.isin(ys, (0.0, 1.0)).all():
        raise ValueError("outcomes must be 0 or 1")
    design = np.column_stack([np.ones_like(xs), xs])
    beta = np.zeros(2)
    converged = False
    for _ in range(max_iter):
        z = np.clip(design @ beta, -30, 30)
        p = 1 / (1 + np.exp(-z))
        w = p * (1 - p)
        grad = design.T @ (ys - p) - ridge * beta
        hess = design.T @ (design * w[:, None]) + ridge * np.eye(2)
        step = np.linalg.solve(hess, grad)
        beta = beta + step
        if float(np.abs(step).max()) < 1e-9:
            converged = True
            break
    return LogisticFit(float(beta[0]), float(beta[1]), int(xs.size), converged)


def brier(p: Sequence[float] | FloatArray, y: Sequence[float] | FloatArray) -> float | None:
    """Mean squared gap between forecast probability and the 0/1 outcome."""
    ps, ys = _arr(p), _arr(y)
    if ps.size != ys.size:
        raise ValueError("brier needs paired values")
    if ps.size == 0:
        return None
    return float(((ps - ys) ** 2).mean())


@dataclass(frozen=True)
class Bin:
    lo: float
    hi: float
    n: int
    mean_forecast: float | None
    hit_rate: float | None


def reliability(
    p: Sequence[float] | FloatArray, y: Sequence[float] | FloatArray, bins: int = 5
) -> list[Bin]:
    """Equal-width forecast bins over 0..1: mean forecast against the observed hit rate."""
    ps, ys = _arr(p), _arr(y)
    edges = np.linspace(0, 1, bins + 1)
    out: list[Bin] = []
    for i in range(bins):
        lo, hi = float(edges[i]), float(edges[i + 1])
        mask = (ps >= lo) & ((ps < hi) if i < bins - 1 else (ps <= hi))
        n = int(mask.sum())
        out.append(
            Bin(
                lo,
                hi,
                n,
                float(ps[mask].mean()) if n else None,
                float(ys[mask].mean()) if n else None,
            )
        )
    return out


@dataclass(frozen=True)
class Distribution:
    n: int
    mean: float | None
    median: float | None
    p25: float | None
    p75: float | None
    share_positive: float | None


def distribution(x: Sequence[float] | FloatArray) -> Distribution:
    a = _arr(x)
    if a.size == 0:
        return Distribution(0, None, None, None, None, None)
    p25, med, p75 = (float(v) for v in np.percentile(a, [25, 50, 75]))
    return Distribution(int(a.size), float(a.mean()), med, p25, p75, float((a > 0).mean()))
