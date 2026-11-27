"""E06 CP-E06.2: Timestral adapters for the E06 forecast contract.

Two modes, neither of which modifies earlier experiments:

* :class:`TimestralArchiveProvider` reads the frozen S02-CP06A-v2 archive (2053
  windows, lookback 168, 24 hourly steps, cutoffs at 00:00 UTC).  No inference.  Each
  window is verified (``forecast_sha256`` of its parquet, snapshot and window-index
  digests, cutoff, target timestamps) and the archived anchor is compared with the
  anchor of the E06 context, so the archive and the E06 input must come from the same
  data.  The target column ``actual`` is never read.  The 100 windows reused from
  S02-CP02 carry no model revision: they are refused unless explicitly allowed
  (``allow_unpinned_revision``), and flagged in the diagnostics when allowed.
* :class:`TimestralLiveProvider` runs ``TimestralForecaster`` at a pinned revision on
  the close series, the same call used by S02 (``forecast(context, prediction_length)``
  then ``median`` and ``quantile(0.1/0.9)``).

Both return a point (the median) and the model's quantiles 0.1/0.5/0.9; no samples,
and no distribution is reconstructed beyond what the model returns.
"""
from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

import numpy as np
import pandas as pd

from .forecast_provider import (
    Capability,
    Context,
    ForecastContractError,
    ForecastResult,
    now_utc,
    sha256_json,
    validate_result,
)
from .sync import digest

TIMESTRAL_MODEL = "mistralai/Timestral-209M"
TIMESTRAL_REVISION = "9874d252ab0aae16f7f7c999f98f98d6ad7d8365"  # S02-CP06A
DEFAULT_ARCHIVE = Path("data/experiments/S02-CP06A-historical-expansion-v2")
ARCHIVE_SCHEMA = "cdl.cp06a.expansion.v1"
ARCHIVE_LOOKBACK, ARCHIVE_HORIZON = 168, 24
LEVELS = (0.1, 0.5, 0.9)
SNAPSHOT_SOURCE_MANIFEST = "75663276f48df572ef79e4bda113438d6256c98c714eeb8245f8d6ef4f2fd4d8"
SNAPSHOT_WINDOWS = "21bbe08da031e54960b32e1764fd76df5b12eaf82ebdaa123c1703229c9defa8"
ANCHOR_RTOL = 1e-6  # archive stores the float32 close


def _result(context: Context, config: dict, p10: np.ndarray, p50: np.ndarray, p90: np.ndarray, *,
            runtime: dict, diagnostics: dict, provider_id: str) -> ForecastResult:
    req = context.request
    result = ForecastResult(
        request=req,
        provider={"provider_id": provider_id, "model_id": config["model_id"],
                  "model_revision": config["model_revision"], "mode": config["mode"]},
        config_sha256=sha256_json(config), input_sha256=context.input_sha256, anchor_price=context.anchor_price,
        point=np.asarray(p50, dtype=np.float64), point_kind="median",
        capabilities=(Capability.POINT.value, Capability.QUANTILES.value), generated_at_utc=now_utc(),
        quantiles=np.vstack([p10, p50, p90]).astype(np.float64), quantile_levels=LEVELS, quantile_source="model",
        runtime=runtime, diagnostics=diagnostics)
    return validate_result(result)


class TimestralArchiveProvider:
    provider_id = "timestral"
    capabilities = (Capability.POINT, Capability.QUANTILES)

    def __init__(self, archive_dir: str | Path = DEFAULT_ARCHIVE, *, allow_unpinned_revision: bool = False) -> None:
        from .forward_isolation import guard_research_path

        self.archive = guard_research_path(archive_dir, purpose="Timestral archive")
        config = json.loads((self.archive / "config.json").read_text(encoding="utf-8"))
        expected = {"schema_version": ARCHIVE_SCHEMA, "model": TIMESTRAL_MODEL, "revision": TIMESTRAL_REVISION,
                    "lookback": ARCHIVE_LOOKBACK, "horizon": ARCHIVE_HORIZON,
                    "source_manifest_sha256": SNAPSHOT_SOURCE_MANIFEST, "windows_sha256": SNAPSHOT_WINDOWS}
        wrong = {k: config.get(k) for k, v in expected.items() if config.get(k) != v}
        if wrong:
            raise ForecastContractError(f"Timestral archive config differs from the pinned one: {wrong}")
        self.archive_config_sha256 = digest(self.archive / "config.json")
        self.allow_unpinned_revision = bool(allow_unpinned_revision)
        self._index: dict[pd.Timestamp, Path] | None = None

    def _windows(self) -> dict[pd.Timestamp, Path]:
        if self._index is None:
            index = {}
            for metrics in sorted(self.archive.glob("window-*/metrics.json")):
                cutoff = pd.Timestamp(json.loads(metrics.read_text(encoding="utf-8"))["provenance"]
                                      ["forecast_start_utc"]).tz_convert("UTC")
                if cutoff in index:
                    raise ForecastContractError(f"duplicate archive cutoff {cutoff}")
                index[cutoff] = metrics.parent
            self._index = index
        return self._index

    def cutoffs(self) -> list[pd.Timestamp]:
        return sorted(self._windows())

    def config(self) -> dict[str, Any]:
        return {"provider_id": self.provider_id, "mode": "archive", "model_id": TIMESTRAL_MODEL,
                "model_revision": TIMESTRAL_REVISION, "archive": "S02-CP06A-historical-expansion-v2",
                "archive_config_sha256": self.archive_config_sha256, "lookback": ARCHIVE_LOOKBACK,
                "allow_unpinned_revision": self.allow_unpinned_revision, "device": "cpu (archived)"}

    def forecast(self, context: Context) -> ForecastResult:
        req = context.request
        if req.lookback != ARCHIVE_LOOKBACK or req.horizon > ARCHIVE_HORIZON:
            raise ForecastContractError(f"the archive holds lookback {ARCHIVE_LOOKBACK} and at most "
                                        f"{ARCHIVE_HORIZON} steps, requested {req.lookback}/{req.horizon}")
        folder = self._windows().get(req.cutoff)
        if folder is None:
            raise ForecastContractError(f"no archived Timestral window at cutoff {req.cutoff}")
        metrics = json.loads((folder / "metrics.json").read_text(encoding="utf-8"))
        parquet = folder / "forecast.parquet"
        if digest(parquet) != metrics.get("forecast_sha256"):
            raise ForecastContractError(f"{folder.name}: forecast.parquet sha256 differs from metrics.json")
        prov = metrics.get("provenance", {})
        if prov.get("windows_sha256") != SNAPSHOT_WINDOWS or prov.get("source_manifest_sha256") != \
                SNAPSHOT_SOURCE_MANIFEST:
            raise ForecastContractError(f"{folder.name}: snapshot provenance differs")
        pinned = metrics.get("revision_requested") == TIMESTRAL_REVISION
        if not pinned and not self.allow_unpinned_revision:
            raise ForecastContractError(f"{folder.name}: archived with revision {metrics.get('revision_requested')!r}, "
                                        f"not the pinned {TIMESTRAL_REVISION} (source {metrics.get('source')})")
        if not np.isclose(float(metrics["last_context_close"]), context.anchor_price, rtol=ANCHOR_RTOL, atol=0):
            raise ForecastContractError(f"{folder.name}: archived anchor {metrics['last_context_close']} differs from "
                                        f"the E06 context anchor {context.anchor_price}")
        frame = pd.read_parquet(parquet, columns=["timestamp", "timestral_p10", "timestral_p50", "timestral_p90"])
        times = pd.DatetimeIndex(pd.to_datetime(frame["timestamp"], utc=True))
        if not times[: req.horizon].equals(req.target_open_times):
            raise ForecastContractError(f"{folder.name}: archived target timestamps differ from the request")
        head = frame.iloc[: req.horizon]
        return _result(context, self.config(), head["timestral_p10"].to_numpy(), head["timestral_p50"].to_numpy(),
                       head["timestral_p90"].to_numpy(), provider_id=self.provider_id,
                       runtime={"source": "archive", "window": folder.name},
                       diagnostics={"archive_source": metrics.get("source"), "revision_pinned": pinned,
                                    "forecast_sha256": metrics.get("forecast_sha256")})


class TimestralLiveProvider:
    provider_id = "timestral"
    capabilities = (Capability.POINT, Capability.QUANTILES)

    def __init__(self, *, revision: str = TIMESTRAL_REVISION, device: str = "cpu", model: Any = None) -> None:
        self.revision, self.device = revision, device
        if model is None:
            from timestral import TimestralForecaster

            model = TimestralForecaster.from_pretrained(TIMESTRAL_MODEL, device=device, revision=revision)
        self.model = model

    def config(self) -> dict[str, Any]:
        return {"provider_id": self.provider_id, "mode": "live", "model_id": TIMESTRAL_MODEL,
                "model_revision": self.revision, "device": self.device, "input": "close (float32)"}

    def forecast(self, context: Context) -> ForecastResult:
        H = context.request.horizon
        close = context.close.astype(np.float32)
        started = time.perf_counter()
        try:
            import torch

            with torch.inference_mode():
                pred = self.model.forecast(close, prediction_length=H)
        except ImportError:  # test doubles without torch
            pred = self.model.forecast(close, prediction_length=H)
        elapsed = time.perf_counter() - started

        def flat(value: Any) -> np.ndarray:
            if hasattr(value, "detach"):
                value = value.detach().cpu().numpy()
            out = np.asarray(value, dtype=np.float64).reshape(-1)
            if out.shape != (H,):
                raise ForecastContractError(f"Timestral returned {out.shape}, expected ({H},)")
            return out

        return _result(context, self.config(), flat(pred.quantile(0.1)), flat(pred.median), flat(pred.quantile(0.9)),
                       provider_id=self.provider_id, runtime={"source": "live", "seconds": elapsed},
                       diagnostics={})


__all__ = ["TIMESTRAL_MODEL", "TIMESTRAL_REVISION", "TimestralArchiveProvider", "TimestralLiveProvider"]
