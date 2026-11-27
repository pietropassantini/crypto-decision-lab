"""E06: forecast metrics and the preregistered statistical tests (numpy only).

Units: every error is a return relative to the anchor, ``e = forecast/anchor - actual/anchor``.

Edge cases are explicit and never silently turned into a number:

* fewer observations than a test needs -> :class:`InsufficientSample`;
* zero MAE of the reference (skill undefined) -> ``None`` with ``status = "UNDEFINED"``;
* zero HAC variance of the loss differential (degenerate test) -> ``p = 1.0`` with
  ``status = "DEGENERATE"`` (conservative: no evidence is claimed);
* ties in a selection are resolved by the caller's preregistered rule, not here.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Sequence

import numpy as np


class StatisticsError(ValueError):
    pass


class InsufficientSample(StatisticsError):
    pass


# --------------------------------------------------------------------------- distributions

def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta (Numerical Recipes, Lentz)."""
    tiny, eps = 1e-300, 3e-16
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = tiny if abs(d) < tiny else d
    d = 1.0 / d
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = tiny if abs(d) < tiny else d
        c = 1.0 + aa / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = tiny if abs(d) < tiny else d
        c = 1.0 + aa / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            return h
    raise StatisticsError("incomplete beta did not converge")


def betainc(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta I_x(a, b)."""
    if not 0.0 <= x <= 1.0:
        raise StatisticsError("x must be in [0, 1]")
    if x in (0.0, 1.0):
        return x
    lbeta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(lbeta + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_sf(t: float, df: float) -> float:
    """Upper tail P(T > t) of Student's t with ``df`` degrees of freedom."""
    if df <= 0:
        raise StatisticsError("degrees of freedom must be positive")
    x = df / (df + t * t)
    tail = 0.5 * betainc(df / 2.0, 0.5, x)
    return tail if t >= 0 else 1.0 - tail


def norm_ppf(p: float) -> float:
    """Inverse standard normal CDF (Acklam's rational approximation, |error| < 1.2e-9)."""
    if not 0.0 < p < 1.0:
        raise StatisticsError("p must be in (0, 1)")
    a = [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02, 1.383577518672690e02,
         -3.066479806614716e01, 2.506628277459239e00]
    b = [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02, 6.680131188771972e01,
         -1.328068155288572e01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00, -2.549732539343734e00,
         4.374664141464968e00, 2.938163982698783e00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00]
    lo = 0.02425
    if p < lo:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > 1 - lo:
        return -norm_ppf(1 - p)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
        (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


# --------------------------------------------------------------------------- point metrics

def _vec(values, name: str) -> np.ndarray:
    v = np.asarray(values, dtype=np.float64).reshape(-1)
    if not np.isfinite(v).all():
        raise StatisticsError(f"{name} contains non-finite values")
    return v


def mae(errors) -> float:
    e = _vec(errors, "errors")
    if e.size == 0:
        raise InsufficientSample("MAE of an empty sample")
    return float(np.mean(np.abs(e)))


def rmse(errors) -> float:
    e = _vec(errors, "errors")
    if e.size == 0:
        raise InsufficientSample("RMSE of an empty sample")
    return float(np.sqrt(np.mean(e * e)))


def mae_skill(errors_model, errors_reference) -> float | None:
    """1 - MAE_model / MAE_reference; ``None`` when the reference MAE is zero (undefined)."""
    m, r = _vec(errors_model, "model errors"), _vec(errors_reference, "reference errors")
    if m.shape != r.shape:
        raise StatisticsError("paired errors must have the same length")
    ref = mae(r)
    if ref == 0.0:
        return None
    return 1.0 - mae(m) / ref


def directional_accuracy(forecast_return, actual_return) -> dict:
    f, a = _vec(forecast_return, "forecast"), _vec(actual_return, "actual")
    usable = (f != 0) & (a != 0)
    n = int(usable.sum())
    return {"accuracy": float(np.mean(np.sign(f[usable]) == np.sign(a[usable]))) if n else None,
            "n": n, "excluded_zero": int((~usable).sum())}


# --------------------------------------------------------------------------- probabilistic metrics

def pinball(quantiles, actual, levels: Sequence[float]) -> float:
    """Mean pinball loss over levels and observations; ``quantiles`` is [N, Q]."""
    q = np.asarray(quantiles, dtype=np.float64)
    y = _vec(actual, "actual")
    lv = np.asarray(levels, dtype=np.float64)
    if q.shape != (y.size, lv.size):
        raise StatisticsError(f"quantiles must be [N, Q] = {(y.size, lv.size)}, got {q.shape}")
    if y.size == 0:
        raise InsufficientSample("pinball of an empty sample")
    diff = y[:, None] - q
    return float(np.mean(np.maximum(lv * diff, (lv - 1.0) * diff)))


def pinball_per_obs(quantiles, actual, levels: Sequence[float]) -> np.ndarray:
    q = np.asarray(quantiles, dtype=np.float64)
    y = _vec(actual, "actual")
    lv = np.asarray(levels, dtype=np.float64)
    diff = y[:, None] - q
    return np.mean(np.maximum(lv * diff, (lv - 1.0) * diff), axis=1)


def coverage(lower, upper, actual) -> dict:
    lo, hi, y = _vec(lower, "lower"), _vec(upper, "upper"), _vec(actual, "actual")
    if (lo > hi).any():
        raise StatisticsError("interval lower bound above upper bound")
    if y.size == 0:
        raise InsufficientSample("coverage of an empty sample")
    return {"coverage": float(np.mean((y >= lo) & (y <= hi))), "mean_width": float(np.mean(hi - lo)), "n": int(y.size)}


def brier(probabilities, outcomes) -> float:
    p, o = _vec(probabilities, "probabilities"), _vec(outcomes, "outcomes")
    if ((p < 0) | (p > 1)).any() or not np.isin(o, (0.0, 1.0)).all():
        raise StatisticsError("Brier needs probabilities in [0, 1] and binary outcomes")
    if p.size == 0:
        raise InsufficientSample("Brier of an empty sample")
    return float(np.mean((p - o) ** 2))


def crps_samples(samples, actual) -> np.ndarray:
    """Fair (unbiased) energy-form CRPS per observation; ``samples`` is [N, S] with S >= 2."""
    x = np.sort(np.asarray(samples, dtype=np.float64), axis=1)
    y = _vec(actual, "actual")
    n, s = x.shape
    if n != y.size or s < 2:
        raise StatisticsError("samples must be [N, S >= 2] matching actual")
    term1 = np.mean(np.abs(x - y[:, None]), axis=1)
    i = np.arange(1, s + 1)
    pair_sum = 2.0 * np.sum((2 * i - s - 1) * x, axis=1)  # sum_i sum_j |x_i - x_j|
    return term1 - pair_sum / (2.0 * s * (s - 1))


def pit_histogram(samples, actual, bins: int = 10) -> dict:
    x = np.asarray(samples, dtype=np.float64)
    y = _vec(actual, "actual")
    pit = np.mean(x < y[:, None], axis=1)
    counts, _ = np.histogram(pit, bins=bins, range=(0.0, 1.0))
    return {"bins": bins, "counts": counts.tolist(), "n": int(y.size)}


def reliability(probabilities, outcomes, bins: int = 10) -> dict:
    p, o = _vec(probabilities, "probabilities"), _vec(outcomes, "outcomes")
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(p, edges[1:-1]), 0, bins - 1)
    rows = []
    for b in range(bins):
        m = idx == b
        rows.append({"bin": b, "n": int(m.sum()), "mean_forecast": float(p[m].mean()) if m.any() else None,
                     "observed_frequency": float(o[m].mean()) if m.any() else None})
    return {"bins": rows}


# --------------------------------------------------------------------------- tests

def newey_west_lag(n: int) -> int:
    return int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)))


def hac_variance(d, lag: int | None = None) -> float:
    """Newey-West (Bartlett) long-run variance of ``d`` (variance of the sum / n)."""
    x = _vec(d, "d")
    n = x.size
    if n < 2:
        raise InsufficientSample("HAC variance needs at least 2 observations")
    L = newey_west_lag(n) if lag is None else int(lag)
    L = max(0, min(L, n - 1))
    u = x - x.mean()
    var = float(u @ u) / n
    for k in range(1, L + 1):
        var += 2.0 * (1.0 - k / (L + 1.0)) * float(u[k:] @ u[:-k]) / n
    return max(var, 0.0)


@dataclass(frozen=True)
class DMResult:
    n: int
    mean_d: float
    hac_variance: float
    lag: int
    statistic: float | None
    p_value: float
    alternative: str
    status: str  # OK | DEGENERATE

    def to_dict(self) -> dict:
        return asdict(self)


def diebold_mariano(loss_reference, loss_model, *, alternative: str = "greater", horizon_steps: int = 1,
                    min_n: int = 10) -> DMResult:
    """DM test on d = loss_reference - loss_model with Newey-West HAC and the HLN correction.

    ``alternative="greater"``: H1 E[d] > 0 (the model has the smaller loss), one-sided.
    ``alternative="two-sided"``.  ``horizon_steps`` is the overlap of consecutive targets
    in units of the cutoff spacing (1 = no overlap, E06 daily cutoffs).
    """
    r, m = _vec(loss_reference, "reference loss"), _vec(loss_model, "model loss")
    if r.shape != m.shape:
        raise StatisticsError("paired losses must have the same length")
    d = r - m
    n = d.size
    if n < min_n:
        raise InsufficientSample(f"Diebold-Mariano needs at least {min_n} paired observations, got {n}")
    lag = newey_west_lag(n)
    var = hac_variance(d, lag)
    mean = float(d.mean())
    scale = float(np.max(np.abs(d)))
    # Degenerate: zero (or round-off level) long-run variance, e.g. identical or constant differentials.
    if not np.isfinite(var) or scale == 0.0 or math.sqrt(var) <= 1e-9 * scale:
        return DMResult(n, mean, var, lag, None, 1.0, alternative, "DEGENERATE")
    h = int(horizon_steps)
    stat = mean / math.sqrt(var / n)
    hln = math.sqrt((n + 1 - 2 * h + h * (h - 1) / n) / n)
    stat *= hln
    if alternative == "greater":
        p = t_sf(stat, n - 1)
    elif alternative == "two-sided":
        p = min(1.0, 2.0 * t_sf(abs(stat), n - 1))
    else:
        raise StatisticsError(f"unknown alternative {alternative!r}")
    return DMResult(n, mean, var, lag, stat, float(p), alternative, "OK")


def stationary_bootstrap_indices(n: int, mean_block: float, reps: int, seed: int) -> np.ndarray:
    """[reps, n] indices of the Politis-Romano stationary bootstrap (wrap-around)."""
    if n < 2:
        raise InsufficientSample("bootstrap needs at least 2 observations")
    rng = np.random.default_rng(seed)
    p = 1.0 / float(mean_block)
    idx = np.empty((reps, n), dtype=np.int64)
    idx[:, 0] = rng.integers(0, n, reps)
    restart = rng.random((reps, n)) < p
    fresh = rng.integers(0, n, (reps, n))
    for t in range(1, n):
        idx[:, t] = np.where(restart[:, t], fresh[:, t], (idx[:, t - 1] + 1) % n)
    return idx


def bootstrap_skill_bounds(errors_model, errors_reference, *, mean_block: float = 7.0, reps: int = 10_000,
                           seed: int = 20261127, level: float = 0.95) -> dict:
    """One-sided ``level`` lower and upper bounds of the MAE skill (percentile method).

    Together they form a two-sided interval at 2*level - 1 (0.90 for level 0.95).
    """
    m, r = np.abs(_vec(errors_model, "model errors")), np.abs(_vec(errors_reference, "reference errors"))
    if m.shape != r.shape:
        raise StatisticsError("paired errors must have the same length")
    idx = stationary_bootstrap_indices(m.size, mean_block, reps, seed)
    ref = r[idx].mean(axis=1)
    valid = ref > 0
    if not valid.any():
        return {"lower": None, "upper": None, "status": "UNDEFINED", "reps": reps, "valid_reps": 0}
    skill = 1.0 - m[idx].mean(axis=1)[valid] / ref[valid]
    return {"lower": float(np.quantile(skill, 1 - level)), "upper": float(np.quantile(skill, level)),
            "status": "OK", "reps": reps, "valid_reps": int(valid.sum()), "mean_block": mean_block, "seed": seed,
            "level_one_sided": level}


def holm(p_values: dict[str, float]) -> dict[str, float]:
    """Holm-Bonferroni adjusted p-values (monotone, capped at 1)."""
    items = sorted(p_values.items(), key=lambda kv: (kv[1], kv[0]))
    m = len(items)
    adjusted, running = {}, 0.0
    for rank, (key, p) in enumerate(items):
        running = max(running, min(1.0, (m - rank) * float(p)))
        adjusted[key] = running
    return adjusted


def minimum_detectable_skill(d_dev, reference_mae_dev: float, n_target: int, *, alpha: float = 0.05,
                             power: float = 0.8) -> float | None:
    """Smallest skill detectable at ``power`` with a one-sided ``alpha`` test on ``n_target``
    observations, from the HAC variance of the development loss differential."""
    if reference_mae_dev <= 0:
        return None
    var = hac_variance(d_dev)
    z = norm_ppf(1 - alpha) + norm_ppf(power)
    return float(z * math.sqrt(var / n_target) / reference_mae_dev)


__all__ = [
    "DMResult", "InsufficientSample", "StatisticsError", "betainc", "bootstrap_skill_bounds", "brier", "coverage",
    "crps_samples", "diebold_mariano", "directional_accuracy", "hac_variance", "holm", "mae", "mae_skill",
    "minimum_detectable_skill", "newey_west_lag", "norm_ppf", "pinball", "pinball_per_obs", "pit_histogram",
    "reliability", "rmse", "stationary_bootstrap_indices", "t_sf",
]
