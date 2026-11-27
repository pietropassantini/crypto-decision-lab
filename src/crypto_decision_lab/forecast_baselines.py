"""E06 CP-E06.2: simple baselines on the E06 forecast contract.

Every baseline reads only the context (bars strictly before the cutoff) and has no
fitted state, so it cannot leak information across cutoffs.  Parameters are fixed
by the configuration, never tuned on evaluation data.

* :class:`RandomWalkProvider`: last close for every step (point only).
* :class:`MomentumProvider`: extrapolates the mean hourly log return of the last
  ``window`` hours: ``anchor * exp(drift * h)`` (point only).
* :class:`EmpiricalReturnProvider`: for each step ``h`` the empirical quantiles of the
  overlapping ``h``-hour simple returns observed inside the context; the point is the
  median.  Its quantiles are a model output, not samples.
"""
from __future__ import annotations

from typing import Any

import numpy as np

from .forecast_provider import (
    Capability,
    Context,
    ForecastContractError,
    ForecastResult,
    QUANTILE_METHOD,
    now_utc,
    sha256_json,
    validate_result,
)


def _base(provider_id: str, config: dict, context: Context, point: np.ndarray, kind: str, **extra) -> ForecastResult:
    caps = [Capability.POINT.value] + ([Capability.QUANTILES.value] if extra.get("quantiles") is not None else [])
    return validate_result(ForecastResult(
        request=context.request, provider={"provider_id": provider_id, "model_id": config["model_id"],
                                           "model_revision": config.get("version", "1")},
        config_sha256=sha256_json(config), input_sha256=context.input_sha256, anchor_price=context.anchor_price,
        point=np.asarray(point, dtype=np.float64), point_kind=kind, capabilities=tuple(caps),
        generated_at_utc=now_utc(), **extra))


class RandomWalkProvider:
    provider_id = "random_walk"
    capabilities = (Capability.POINT,)

    def config(self) -> dict[str, Any]:
        return {"provider_id": self.provider_id, "model_id": "last_close", "version": "1"}

    def forecast(self, context: Context) -> ForecastResult:
        H = context.request.horizon
        return _base(self.provider_id, self.config(), context, np.full(H, context.anchor_price), "last_close")


class MomentumProvider:
    provider_id = "momentum"
    capabilities = (Capability.POINT,)

    def __init__(self, window: int = 24) -> None:
        if int(window) < 1:
            raise ForecastContractError("momentum window must be >= 1")
        self.window = int(window)

    def config(self) -> dict[str, Any]:
        return {"provider_id": self.provider_id, "model_id": "log_drift_extrapolation", "version": "1",
                "window": self.window}

    def forecast(self, context: Context) -> ForecastResult:
        close = context.close
        if len(close) < self.window + 1:
            raise ForecastContractError(f"momentum window {self.window} needs lookback >= {self.window + 1}")
        drift = float(np.log(close[-1] / close[-1 - self.window]) / self.window)
        steps = np.arange(1, context.request.horizon + 1, dtype=np.float64)
        return _base(self.provider_id, self.config(), context, context.anchor_price * np.exp(drift * steps),
                     "drift_extrapolation")


class EmpiricalReturnProvider:
    provider_id = "empirical_returns"
    capabilities = (Capability.POINT, Capability.QUANTILES)

    def __init__(self, min_observations: int = 30) -> None:
        self.min_observations = int(min_observations)

    def config(self) -> dict[str, Any]:
        return {"provider_id": self.provider_id, "model_id": "context_empirical_h_step_returns", "version": "1",
                "quantile_method": QUANTILE_METHOD, "min_observations": self.min_observations}

    def forecast(self, context: Context) -> ForecastResult:
        req = context.request
        close = context.close
        levels = req.quantile_levels
        anchor = context.anchor_price
        if 0.5 not in levels:
            raise ForecastContractError("empirical baseline needs the 0.5 level for its point forecast")
        quantiles = np.empty((len(levels), req.horizon))
        counts = []
        for h in range(1, req.horizon + 1):
            returns = close[h:] / close[:-h] - 1.0
            if len(returns) < self.min_observations:
                raise ForecastContractError(f"step {h}: {len(returns)} context returns < {self.min_observations}")
            quantiles[:, h - 1] = anchor * (1.0 + np.quantile(returns, levels, method=QUANTILE_METHOD))
            counts.append(len(returns))
        point = quantiles[list(levels).index(0.5)]
        return _base(self.provider_id, self.config(), context, point, "median", quantiles=quantiles,
                     quantile_levels=tuple(levels), quantile_source="model",
                     diagnostics={"returns_per_step": counts})


__all__ = ["EmpiricalReturnProvider", "MomentumProvider", "RandomWalkProvider"]
