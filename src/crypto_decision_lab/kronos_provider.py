"""E06 CP-E06.2: Kronos zero-shot forecast provider with access to the sampled paths.

Upstream ``KronosPredictor.predict`` averages its ``sample_count`` paths before
returning (``np.mean(preds, axis=1)`` in ``auto_regressive_inference``).  To keep
every path without modifying Kronos, this provider calls the same pipeline with the
normalised context **replicated S times along the batch dimension and
``sample_count=1``**.  Inside ``auto_regressive_inference`` the tensor is then
identical to the one built for ``sample_count=S`` (``x.unsqueeze(1).repeat(1, S, 1, 1)
.reshape(-1, ...)``), so tokenisation, logits and every ``torch.multinomial`` draw are
the same; the final mean runs over an axis of size 1 and is the identity.  The test
``test_paths_mean_equals_upstream_predict`` checks the equivalence on the real model.

Preprocessing replicates ``predict`` exactly (per-column mean/std of the context,
``+1e-5``, clip at ``±clip``; calendar features minute, hour, weekday, day, month) and
is checked against upstream in the same test.

Input modes (for H3, same model and revision):

* ``ohlcv``: open, high, low, close, volume and ``amount``.  ``amount`` must come
  from the data (``amount_policy="require"``) or be computed by the explicit, declared
  approximation ``volume * mean(OHLC)`` (``amount_policy="approximate"``, the same
  formula upstream applies silently);
* ``ohlc``: prices only, volume and amount set to zero (the protocol the Kronos paper
  used for crypto);
* ``close_only``: open = high = low = close = close, volume and amount zero.

The context is never truncated: ``lookback > max_context`` is refused.
"""
from __future__ import annotations

import time
from typing import Any, Callable

import numpy as np
import pandas as pd

from .forecast_provider import (
    Capability,
    Context,
    ForecastContractError,
    ForecastResult,
    empirical_quantiles,
    now_utc,
    sha256_json,
    validate_result,
)

FEATURES = ("open", "high", "low", "close", "volume", "amount")
INPUT_MODES = ("ohlcv", "ohlc", "close_only")
AMOUNT_POLICIES = ("require", "approximate")
NORM_EPS = 1e-5  # upstream constant


def calendar_features(times: pd.DatetimeIndex | pd.Series) -> np.ndarray:
    """Upstream ``calc_time_stamps``: minute, hour, weekday, day, month as float32."""
    t = pd.DatetimeIndex(times)
    return np.stack([t.minute, t.hour, t.weekday, t.day, t.month], axis=1).astype(np.float32)


def kronos_input(context: Context, mode: str, amount_policy: str) -> tuple[np.ndarray, str]:
    """[L, 6] float32 input for Kronos and the declared source of ``amount``."""
    f = context.frame
    if mode == "ohlcv":
        if "amount" in f.columns:
            amount, source = f["amount"].to_numpy(), "data"
        elif amount_policy == "approximate":
            amount, source = (f["volume"] * f[["open", "high", "low", "close"]].mean(axis=1)).to_numpy(), \
                "approximate:volume*mean(OHLC)"
        else:
            raise ForecastContractError("input_mode 'ohlcv' needs an amount column (or amount_policy='approximate')")
        cols = [f[c].to_numpy() for c in ("open", "high", "low", "close", "volume")] + [amount]
    elif mode == "ohlc":
        cols = [f[c].to_numpy() for c in ("open", "high", "low", "close")] + [np.zeros(len(f))] * 2
        source = "zero"
    elif mode == "close_only":
        close = f["close"].to_numpy()
        cols = [close] * 4 + [np.zeros(len(f))] * 2
        source = "zero"
    else:
        raise ForecastContractError(f"unknown input_mode {mode!r}; choose from {INPUT_MODES}")
    return np.stack(cols, axis=1).astype(np.float32), source


def normalise(x: np.ndarray, clip: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """Upstream ``predict`` normalisation; also returns the fraction of clipped values."""
    mean, std = np.mean(x, axis=0), np.std(x, axis=0)
    z = (x - mean) / (std + NORM_EPS)
    clipped = float(np.mean(np.abs(z) > clip))
    return np.clip(z, -clip, clip), mean, std, clipped


class KronosForecastProvider:
    provider_id = "kronos"
    capabilities = (Capability.POINT, Capability.QUANTILES, Capability.SAMPLES, Capability.MULTIVARIATE)

    def __init__(self, model_key: str = "small", *, device: str = "cuda", sample_count: int = 64,
                 temperature: float = 1.0, top_k: int = 0, top_p: float = 0.9, input_mode: str = "ohlcv",
                 amount_policy: str = "require", kronos_root: str | None = None, offline: bool = True,
                 loaded: Any = None, seeder: Callable[[int], None] | None = None) -> None:
        if int(sample_count) < 1:
            raise ForecastContractError("sample_count must be >= 1")
        if input_mode not in INPUT_MODES or amount_policy not in AMOUNT_POLICIES:
            raise ForecastContractError(f"input_mode in {INPUT_MODES}, amount_policy in {AMOUNT_POLICIES}")
        if not temperature > 0 or not 0 < top_p <= 1 or int(top_k) < 0:
            raise ForecastContractError("invalid sampling parameters")
        self.model_key, self.device = model_key, device
        self.sample_count, self.temperature, self.top_k, self.top_p = int(sample_count), float(temperature), \
            int(top_k), float(top_p)
        self.input_mode, self.amount_policy = input_mode, amount_policy
        if loaded is None:
            from . import kronos_runtime as kr

            kwargs = {"device": device, "offline": offline}
            if kronos_root is not None:
                kwargs["kronos_root"] = kronos_root
            loaded = kr.load_kronos(model_key, **kwargs)
        self.loaded = loaded
        if seeder is None:
            from .kronos_runtime import seed_everything as seeder
        self._seed = seeder

    @property
    def max_context(self) -> int:
        return int(self.loaded.spec.max_context)

    def config(self) -> dict[str, Any]:
        prov = dict(self.loaded.provenance)
        return {
            "provider_id": self.provider_id, "model_key": self.model_key,
            "model_id": prov.get("model"), "model_revision": prov.get("model_revision"),
            "tokenizer_id": prov.get("tokenizer"), "tokenizer_revision": prov.get("tokenizer_revision"),
            "kronos_commit": prov.get("kronos_commit"), "kronos_tree": prov.get("kronos_tree"),
            "weights_sha256": prov.get("weights_sha256"), "max_context": self.max_context,
            "clip": prov.get("clip"), "device": self.device,
            "sampling": {"sample_count": self.sample_count, "T": self.temperature, "top_k": self.top_k,
                         "top_p": self.top_p},
            "input_mode": self.input_mode, "amount_policy": self.amount_policy,
            "path_extraction": "batch replication with sample_count=1 (equivalent to upstream sample_count=S)",
        }

    def forecast(self, context: Context) -> ForecastResult:
        req = context.request
        if req.seed is None:
            raise ForecastContractError("Kronos sampling needs an explicit seed in the request")
        if req.lookback > self.max_context:
            raise ForecastContractError(f"lookback {req.lookback} exceeds max_context {self.max_context}; "
                                        "no silent truncation")
        clip = float(self.loaded.provenance.get("clip", 5.0))
        x, amount_source = kronos_input(context, self.input_mode, self.amount_policy)
        z, mean, std, clipped = normalise(x, clip)
        x_stamp = calendar_features(context.frame.index)
        y_stamp = calendar_features(req.target_open_times)
        S, H = self.sample_count, req.horizon
        batch = np.repeat(z[np.newaxis], S, axis=0)
        xs = np.repeat(x_stamp[np.newaxis], S, axis=0)
        ys = np.repeat(y_stamp[np.newaxis], S, axis=0)
        self._seed(int(req.seed))
        started = time.perf_counter()
        preds = self.loaded.predictor.generate(batch, xs, ys, H, self.temperature, self.top_k, self.top_p, 1,
                                               False)
        elapsed = time.perf_counter() - started
        preds = np.asarray(preds)
        if preds.shape != (S, H, len(FEATURES)):
            raise ForecastContractError(f"Kronos returned shape {preds.shape}, expected {(S, H, len(FEATURES))}")
        # Point and per-field means exactly as upstream: mean in normalised space, then denormalise.
        mean_norm = np.mean(preds, axis=0)
        mean_price = (mean_norm * (std + NORM_EPS) + mean).astype(np.float64)
        paths = (preds * (std + NORM_EPS) + mean).astype(np.float64)
        close_paths = paths[:, :, FEATURES.index("close")]
        o, h, lo, c = (paths[:, :, FEATURES.index(k)] for k in ("open", "high", "low", "close"))
        geometry_violation = float(np.mean((h < np.maximum(o, c)) | (lo > np.minimum(o, c))))
        config = self.config()
        result = ForecastResult(
            request=req,
            provider={k: config[k] for k in ("provider_id", "model_key", "model_id", "model_revision",
                                             "tokenizer_id", "tokenizer_revision", "kronos_commit")},
            config_sha256=sha256_json(config),
            input_sha256=context.input_sha256,
            anchor_price=context.anchor_price,
            point=mean_price[:, FEATURES.index("close")].copy(),
            point_kind="mean_of_samples",
            capabilities=tuple(c.value for c in self.capabilities),
            generated_at_utc=now_utc(),
            quantiles=empirical_quantiles(close_paths, req.quantile_levels),
            quantile_levels=req.quantile_levels,
            quantile_source="empirical_samples",
            samples=paths,
            sample_features=FEATURES,
            multivariate={k: mean_price[:, i].copy() for i, k in enumerate(FEATURES)},
            sampling={**config["sampling"], "seed": int(req.seed)},
            runtime={"device": self.device, "seconds": elapsed},
            diagnostics={"amount_source": amount_source, "input_mode": self.input_mode,
                         "context_clipped_fraction": clipped,
                         "path_bar_geometry_violation_rate": geometry_violation},
        )
        return validate_result(result)


__all__ = ["AMOUNT_POLICIES", "FEATURES", "INPUT_MODES", "KronosForecastProvider", "calendar_features",
           "kronos_input", "normalise"]
