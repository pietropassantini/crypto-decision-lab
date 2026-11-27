"""E06 CP-E06.2: common contract for forecast providers (numpy/pandas only, no torch).

Temporal semantics (identical to S02 ``freeze``/``canonical`` and ``decision_contract``)
----------------------------------------------------------------------------------------
Bars are indexed by their **open time** in UTC.  For a cutoff ``T`` (hour-aligned):

* the context is the ``lookback`` bars with open time in ``[T - lookback h, T)``; the
  last one opens at ``T - 1h`` and closes at ``T``.  Its close is the *anchor*;
* forecast step ``h`` (1-indexed) targets the **close of the bar opening at
  ``T + (h-1)h``**, which becomes observable at ``T + h``;
* nothing at or after ``T`` is read: :func:`prepare_context` slices the frame before
  any check, so future rows cannot influence the context or its digest.

Rules enforced here (hard failures, never warnings): UTC hour-aligned timestamps, no
duplicates, exactly ``lookback`` contiguous bars (a gap is never filled or
interpolated), no bar flagged as anomalous by the snapshot, finite positive prices,
valid bar geometry, non-negative volume.

What a provider declares
------------------------
:class:`Capability` lists what a provider *can* return.  A point-only provider returns
``point``; a quantile provider adds ``quantiles``; a sampling provider adds the raw
``samples`` (and the empirical quantiles derived from them); a multivariate provider
adds per-field means.  Nothing is imposed on a provider that does not support it, and
no distribution is ever reconstructed from a point forecast.

Statistics computed from samples are **empirical frequencies**
(``prob_up_empirical``), not calibrated probabilities; calibration is a separate,
preregistered step of the experiment.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence

import numpy as np
import pandas as pd

SCHEMA = "cdl.e06.forecast.v1"
CONTEXT_SCHEMA = "cdl.e06.context.v1"
HOUR = pd.Timedelta(3600, unit="s")  # not hours=1: pandas 2.3 + numpy 2.5 emits a DeprecationWarning
PRICE_COLUMNS = ("open", "high", "low", "close")
REQUIRED_COLUMNS = (*PRICE_COLUMNS, "volume")
OPTIONAL_COLUMNS = ("amount",)
QUANTILE_METHOD = "linear"  # numpy default (Hyndman-Fan type 7), recorded with every empirical quantile
DEFAULT_QUANTILES = (0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95)


class ForecastContractError(ValueError):
    """Input or output violates the E06 forecast contract."""


class InsufficientContextError(ForecastContractError):
    """Not enough history before the cutoff."""


class ContextGapError(ForecastContractError):
    """A missing, duplicated or anomalous bar inside the context window."""


class Capability(str, Enum):
    POINT = "point"
    QUANTILES = "quantiles"
    SAMPLES = "samples"
    MULTIVARIATE = "multivariate"


# --------------------------------------------------------------------------- helpers

def canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_json(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def sha256_array(array: np.ndarray) -> str:
    data = np.ascontiguousarray(np.asarray(array, dtype=np.float64))
    h = hashlib.sha256()
    h.update(repr(data.shape).encode())
    h.update(data.tobytes())
    return h.hexdigest()


def utc_hour(value: Any, label: str = "timestamp") -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        raise ForecastContractError(f"{label} must be timezone-aware UTC, got naive {ts}")
    ts = ts.tz_convert("UTC")
    if ts != ts.floor("h"):
        raise ForecastContractError(f"{label} must be aligned to the hour: {ts}")
    return ts


def _iso(ts: pd.Timestamp | datetime) -> str:
    return pd.Timestamp(ts).tz_convert("UTC").isoformat()


# --------------------------------------------------------------------------- request

@dataclass(frozen=True)
class ForecastRequest:
    symbol: str
    cutoff: pd.Timestamp
    lookback: int
    horizon: int  # number of hourly steps; step h targets the close of bar T + (h-1)h
    seed: int | None = None
    quantile_levels: tuple[float, ...] = DEFAULT_QUANTILES
    timeframe: str = "1h"

    def __post_init__(self) -> None:
        if not self.symbol or not self.symbol.isalnum() or self.symbol.upper() != self.symbol:
            raise ForecastContractError(f"symbol must be uppercase alphanumeric: {self.symbol!r}")
        if self.timeframe != "1h":
            raise ForecastContractError(f"only the 1h timeframe is supported, got {self.timeframe!r}")
        object.__setattr__(self, "cutoff", utc_hour(self.cutoff, "cutoff"))
        if int(self.lookback) < 2 or int(self.horizon) < 1:
            raise ForecastContractError("lookback must be >= 2 and horizon >= 1")
        levels = tuple(float(q) for q in self.quantile_levels)
        if any(not 0.0 < q < 1.0 for q in levels) or any(b <= a for a, b in zip(levels, levels[1:])):
            raise ForecastContractError(f"quantile levels must be strictly increasing in (0, 1): {levels}")
        object.__setattr__(self, "quantile_levels", levels)
        object.__setattr__(self, "lookback", int(self.lookback))
        object.__setattr__(self, "horizon", int(self.horizon))

    @property
    def context_start(self) -> pd.Timestamp:
        return self.cutoff - self.lookback * HOUR

    @property
    def target_open_times(self) -> pd.DatetimeIndex:
        """Open time of the bar whose close is the target of steps 1..H."""
        return pd.date_range(self.cutoff, periods=self.horizon, freq="h")

    @property
    def target_observable_times(self) -> pd.DatetimeIndex:
        """When the target of steps 1..H becomes known (bar close)."""
        return self.target_open_times + HOUR

    def to_dict(self) -> dict[str, Any]:
        return {"symbol": self.symbol, "timeframe": self.timeframe, "cutoff": _iso(self.cutoff),
                "lookback": self.lookback, "horizon": self.horizon, "seed": self.seed,
                "quantile_levels": list(self.quantile_levels)}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ForecastRequest":
        return cls(symbol=payload["symbol"], cutoff=pd.Timestamp(payload["cutoff"]), lookback=payload["lookback"],
                   horizon=payload["horizon"], seed=payload.get("seed"),
                   quantile_levels=tuple(payload["quantile_levels"]), timeframe=payload.get("timeframe", "1h"))


# --------------------------------------------------------------------------- context

@dataclass(frozen=True)
class Context:
    request: ForecastRequest
    frame: pd.DataFrame  # lookback rows, index = bar open time UTC, REQUIRED_COLUMNS (+ amount if supplied)
    anchor_price: float
    input_sha256: str
    amount_source: str  # "column" or "absent"

    @property
    def close(self) -> np.ndarray:
        return self.frame["close"].to_numpy(dtype=np.float64)


def context_digest(frame: pd.DataFrame) -> str:
    columns = list(frame.columns)
    h = hashlib.sha256()
    h.update(CONTEXT_SCHEMA.encode())
    h.update(canonical_json(columns).encode())
    h.update(frame.index.asi8.astype(np.int64).tobytes())
    h.update(np.ascontiguousarray(frame.to_numpy(dtype=np.float64)).tobytes())
    return h.hexdigest()


def prepare_context(frame: pd.DataFrame, request: ForecastRequest, *,
                    excluded: Iterable[Any] = ()) -> Context:
    """Admit exactly the ``lookback`` closed bars before the cutoff, or fail."""

    if not isinstance(frame, pd.DataFrame) or not isinstance(frame.index, pd.DatetimeIndex):
        raise ForecastContractError("frame must be a DataFrame indexed by bar open time (DatetimeIndex)")
    if frame.index.tz is None:
        raise ForecastContractError("frame index must be timezone-aware UTC")
    missing = [c for c in REQUIRED_COLUMNS if c not in frame.columns]
    if missing:
        raise ForecastContractError(f"frame is missing OHLCV columns {missing}")
    # Slice first: rows at or after the cutoff are never inspected.
    index = frame.index.tz_convert("UTC")
    start, cutoff = request.context_start, request.cutoff
    mask = (index >= start) & (index < cutoff)
    window = frame.loc[mask].copy()
    window.index = index[mask]
    if window.index.has_duplicates:
        raise ContextGapError(f"duplicate bar timestamps in the context before {cutoff}")
    if len(window) and (window.index != window.index.floor("h")).any():
        raise ForecastContractError("bar open times must be aligned to the hour")
    window = window.sort_index(kind="stable")
    expected = pd.date_range(start, periods=request.lookback, freq="h")
    if len(window) < request.lookback:
        earlier = index[index < cutoff]
        if len(earlier) == 0 or earlier.min() > start:
            raise InsufficientContextError(
                f"need {request.lookback} bars from {start}; history before {cutoff} starts at "
                f"{earlier.min() if len(earlier) else 'nothing'}")
        absent = expected.difference(window.index)
        raise ContextGapError(f"{len(absent)} missing bar(s) in the context, first {absent[0]}; no fill is applied")
    if not window.index.equals(expected):
        raise ContextGapError("context bars are not the contiguous hourly sequence expected")
    bad = set()
    for value in excluded:
        ts = pd.Timestamp(value)
        bad.add(ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC"))
    flagged = sorted(bad.intersection(window.index))
    if flagged:
        raise ContextGapError(f"context contains {len(flagged)} bar(s) flagged as anomalous, first {flagged[0]}")
    if "close_time" in window.columns:
        close_time = pd.to_datetime(window["close_time"], unit="ms", utc=True) \
            if np.issubdtype(window["close_time"].dtype, np.number) else pd.to_datetime(window["close_time"], utc=True)
        if (close_time >= cutoff).any():
            raise ContextGapError("a context bar closes at or after the cutoff")
    columns = list(REQUIRED_COLUMNS) + [c for c in OPTIONAL_COLUMNS if c in window.columns]
    data = window[columns].astype(np.float64)
    values = data.to_numpy()
    if not np.isfinite(values).all():
        raise ForecastContractError("non-finite OHLCV values in the context")
    o, h, l, c = (data[col].to_numpy() for col in PRICE_COLUMNS)
    if (l <= 0).any():
        raise ForecastContractError("non-positive prices in the context")
    if (h < np.maximum(o, c)).any() or (l > np.minimum(o, c)).any() or (h < l).any():
        raise ForecastContractError("invalid bar geometry (high/low inconsistent with open/close)")
    if (data["volume"] < 0).any() or ("amount" in data and (data["amount"] < 0).any()):
        raise ForecastContractError("negative volume or amount in the context")
    data.index.name = "open_time"
    return Context(request=request, frame=data, anchor_price=float(c[-1]), input_sha256=context_digest(data),
                   amount_source="column" if "amount" in data else "absent")


# --------------------------------------------------------------------------- result

@dataclass
class ForecastResult:
    request: ForecastRequest
    provider: dict[str, Any]          # provider_id, model_id, model_revision, tokenizer_*, ...
    config_sha256: str
    input_sha256: str
    anchor_price: float
    point: np.ndarray                 # [H] close price
    point_kind: str                   # e.g. "mean_of_samples", "median", "last_close"
    capabilities: tuple[str, ...]
    generated_at_utc: str
    quantiles: np.ndarray | None = None        # [Q, H] close price at ``quantile_levels``
    quantile_levels: tuple[float, ...] = ()    # levels the provider returns (may differ from the request)
    quantile_source: str | None = None         # "empirical_samples" | "model"
    samples: np.ndarray | None = None          # [S, H, F]
    sample_features: tuple[str, ...] = ()
    multivariate: dict[str, np.ndarray] | None = None  # field -> [H]
    sampling: dict[str, Any] = field(default_factory=dict)
    runtime: dict[str, Any] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA

    @property
    def data_available_at_utc(self) -> str:
        """Earliest instant at which every input existed (the cutoff)."""
        return _iso(self.request.cutoff)

    @property
    def available_at_utc(self) -> str:
        """When the forecast itself existed: max(cutoff, generation time)."""
        return _iso(max(self.request.cutoff, pd.Timestamp(self.generated_at_utc)))

    def sample_close(self) -> np.ndarray:
        if self.samples is None:
            raise ForecastContractError("this result carries no samples")
        return self.samples[:, :, self.sample_features.index("close")]


def empirical_quantiles(paths: np.ndarray, levels: Sequence[float]) -> np.ndarray:
    """[S, H] -> [Q, H] empirical quantiles (``QUANTILE_METHOD``)."""
    return np.quantile(np.asarray(paths, dtype=np.float64), list(levels), axis=0, method=QUANTILE_METHOD)


def validate_result(result: ForecastResult) -> ForecastResult:
    """Shape, finiteness, positivity and quantile coherence; returns the result unchanged."""

    req = result.request
    H = req.horizon
    if result.schema_version != SCHEMA:
        raise ForecastContractError(f"unexpected schema {result.schema_version}")
    for key in ("provider_id", "model_id"):
        if not result.provider.get(key):
            raise ForecastContractError(f"provider metadata requires {key}")
    caps = set(result.capabilities)
    unknown = caps - {c.value for c in Capability}
    if unknown or Capability.POINT.value not in caps:
        raise ForecastContractError(f"invalid capabilities {sorted(caps)}")
    point = np.asarray(result.point, dtype=np.float64)
    if point.shape != (H,) or not np.isfinite(point).all() or (point <= 0).any():
        raise ForecastContractError(f"point forecast must be {H} finite positive prices")
    if not np.isfinite(result.anchor_price) or result.anchor_price <= 0:
        raise ForecastContractError("anchor price must be finite and positive")
    if result.quantiles is not None:
        if Capability.QUANTILES.value not in caps:
            raise ForecastContractError("quantiles present without the quantiles capability")
        levels = tuple(result.quantile_levels)
        if not levels or any(not 0 < v < 1 for v in levels) or any(b <= a for a, b in zip(levels, levels[1:])):
            raise ForecastContractError(f"result quantile levels must be strictly increasing in (0, 1): {levels}")
        q = np.asarray(result.quantiles, dtype=np.float64)
        if q.shape != (len(levels), H) or not np.isfinite(q).all() or (q <= 0).any():
            raise ForecastContractError("quantiles must be [levels, horizon] finite positive prices")
        if (np.diff(q, axis=0) < 0).any():
            raise ForecastContractError("quantiles cross: values must be non-decreasing across levels")
        if result.quantile_source not in ("empirical_samples", "model"):
            raise ForecastContractError("quantile_source must be 'empirical_samples' or 'model'")
    elif Capability.QUANTILES.value in caps:
        raise ForecastContractError("quantiles capability declared but no quantiles returned")
    if result.samples is not None:
        if Capability.SAMPLES.value not in caps:
            raise ForecastContractError("samples present without the samples capability")
        s = np.asarray(result.samples, dtype=np.float64)
        if s.ndim != 3 or s.shape[1] != H or s.shape[2] != len(result.sample_features) or s.shape[0] < 1:
            raise ForecastContractError("samples must be [S, horizon, features] matching sample_features")
        if "close" not in result.sample_features:
            raise ForecastContractError("samples must include the close")
        if not np.isfinite(s).all():
            raise ForecastContractError("non-finite sampled values")
        close = result.sample_close()
        if (close <= 0).any():
            raise ForecastContractError("non-positive sampled close")
        if result.quantile_source == "empirical_samples":
            if not np.allclose(result.quantiles, empirical_quantiles(close, result.quantile_levels), rtol=0,
                               atol=1e-9):
                raise ForecastContractError("empirical quantiles do not match the samples")
    elif Capability.SAMPLES.value in caps:
        raise ForecastContractError("samples capability declared but no samples returned")
    elif result.quantile_source == "empirical_samples" and not result.diagnostics.get("samples_not_loaded"):
        raise ForecastContractError("empirical quantiles require the samples they were computed from")
    if result.multivariate is not None:
        if Capability.MULTIVARIATE.value not in caps:
            raise ForecastContractError("multivariate output without the multivariate capability")
        for name, values in result.multivariate.items():
            v = np.asarray(values, dtype=np.float64)
            if v.shape != (H,) or not np.isfinite(v).all():
                raise ForecastContractError(f"multivariate field {name} must be {H} finite values")
        if not result.multivariate:
            raise ForecastContractError("multivariate capability declared but no field returned")
    elif Capability.MULTIVARIATE.value in caps:
        raise ForecastContractError("multivariate capability declared but no multivariate output returned")
    pd.Timestamp(result.generated_at_utc)  # parseable
    return result


def sample_statistics(result: ForecastResult) -> dict[str, np.ndarray]:
    """Per-horizon statistics of simple returns vs the anchor, computed from the samples.

    ``prob_*_empirical`` are frequencies among the samples, NOT calibrated probabilities.
    """
    close = result.sample_close()
    anchor = float(result.anchor_price)
    returns = close / anchor - 1.0
    levels = result.request.quantile_levels
    q = empirical_quantiles(returns, levels)
    out = {
        "n_samples": np.full(result.request.horizon, close.shape[0], dtype=np.int64),
        "mean_price": close.mean(axis=0),
        "median_price": np.median(close, axis=0),
        "expected_return": returns.mean(axis=0),
        "median_return": np.median(returns, axis=0),
        "return_std": returns.std(axis=0, ddof=1) if close.shape[0] > 1 else np.full(result.request.horizon, np.nan),
        "prob_up_empirical": (returns > 0).mean(axis=0),
        "prob_down_empirical": (returns < 0).mean(axis=0),
    }
    for level, row in zip(levels, q):
        out[f"q{level:.2f}_return"] = row
    # Central intervals from symmetric level pairs (e.g. 0.05/0.95, 0.10/0.90, 0.25/0.75).
    for i, lo in enumerate(levels):
        j = len(levels) - 1 - i
        if j <= i:
            break
        if abs(lo + levels[j] - 1.0) < 1e-9:
            out[f"interval_{lo:.2f}_{levels[j]:.2f}_width"] = q[j] - q[i]
    return out


# --------------------------------------------------------------------------- provider protocol

class ForecastProvider(Protocol):
    provider_id: str
    capabilities: tuple[Capability, ...]

    def config(self) -> dict[str, Any]:
        """Everything that can change a forecast except the request (no seed, no cutoff)."""

    def forecast(self, context: Context) -> ForecastResult:
        """Forecast steps 1..H after ``context.request.cutoff``; must call :func:`validate_result`."""


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- serialization

def _arr(value: np.ndarray | None) -> list | None:
    return None if value is None else np.asarray(value, dtype=np.float64).tolist()


def result_to_record(result: ForecastResult, *, include_samples: bool = False) -> dict[str, Any]:
    """JSON-serializable record with a self-digest (``record_sha256``).

    Samples are referenced by ``samples_sha256`` and stored inline only on request
    (large; the runner stores them in a sidecar file verified by that digest).
    """
    record = {
        "schema_version": result.schema_version,
        "request": result.request.to_dict(),
        "provider": result.provider,
        "config_sha256": result.config_sha256,
        "input_sha256": result.input_sha256,
        "anchor_price": float(result.anchor_price),
        "capabilities": list(result.capabilities),
        "generated_at_utc": result.generated_at_utc,
        "data_available_at_utc": result.data_available_at_utc,
        "available_at_utc": result.available_at_utc,
        "target_open_times": [_iso(t) for t in result.request.target_open_times],
        "point": _arr(result.point),
        "point_kind": result.point_kind,
        "quantiles": _arr(result.quantiles),
        "quantile_levels": list(result.quantile_levels),
        "quantile_source": result.quantile_source,
        "quantile_method": QUANTILE_METHOD if result.quantile_source == "empirical_samples" else None,
        "sample_features": list(result.sample_features),
        "samples_shape": None if result.samples is None else list(np.shape(result.samples)),
        "samples_sha256": None if result.samples is None else sha256_array(result.samples),
        "samples": _arr(result.samples) if include_samples else None,
        "multivariate": None if result.multivariate is None else {k: _arr(v) for k, v in result.multivariate.items()},
        "sampling": result.sampling,
        "runtime": result.runtime,
        "diagnostics": result.diagnostics,
    }
    record["record_sha256"] = sha256_json(record)
    return record


def verify_record(record: Mapping[str, Any], *, samples: np.ndarray | None = None) -> None:
    """Recompute the self-digest and, if given, the digest of the sidecar samples."""
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    if sha256_json(body) != record.get("record_sha256"):
        raise ForecastContractError("record_sha256 mismatch: the record was altered")
    inline = record.get("samples")
    candidate = samples if samples is not None else (None if inline is None else np.asarray(inline))
    if candidate is not None and sha256_array(candidate) != record.get("samples_sha256"):
        raise ForecastContractError("samples_sha256 mismatch: samples differ from the record")


def result_from_record(record: Mapping[str, Any], *, samples: np.ndarray | None = None) -> ForecastResult:
    verify_record(record, samples=samples)
    inline = record.get("samples")
    array = samples if samples is not None else (None if inline is None else np.asarray(inline, dtype=np.float64))

    def opt(value):
        return None if value is None else np.asarray(value, dtype=np.float64)

    result = ForecastResult(
        request=ForecastRequest.from_dict(record["request"]), provider=dict(record["provider"]),
        config_sha256=record["config_sha256"], input_sha256=record["input_sha256"],
        anchor_price=float(record["anchor_price"]), point=np.asarray(record["point"], dtype=np.float64),
        point_kind=record["point_kind"], capabilities=tuple(record["capabilities"]),
        generated_at_utc=record["generated_at_utc"], quantiles=opt(record.get("quantiles")),
        quantile_levels=tuple(record.get("quantile_levels") or ()),
        quantile_source=record.get("quantile_source"), samples=array,
        sample_features=tuple(record.get("sample_features") or ()),
        multivariate=None if record.get("multivariate") is None else {k: np.asarray(v, dtype=np.float64)
                                                                     for k, v in record["multivariate"].items()},
        sampling=dict(record.get("sampling") or {}), runtime=dict(record.get("runtime") or {}),
        diagnostics=dict(record.get("diagnostics") or {}), schema_version=record["schema_version"])
    if array is None and record.get("samples_sha256") is not None:
        # Samples referenced but not supplied: usable for point/quantile metrics only, flagged as such.
        result.capabilities = tuple(c for c in result.capabilities if c != Capability.SAMPLES.value)
        result.diagnostics = {**result.diagnostics, "samples_not_loaded": True}
    return validate_result(result)


# --------------------------------------------------------------------------- data access (CP08 isolation)

@dataclass(frozen=True)
class ResearchMarket:
    frame: pd.DataFrame
    excluded: frozenset[pd.Timestamp]
    provenance: dict[str, Any]


AMOUNT_SOURCE_COLUMN = "quote_volume"  # Binance quote-asset volume (USDT) = Kronos "amount"


def _verified_quote_volume(market: Any) -> tuple[pd.Series, dict[str, Any]]:
    """Read ``quote_volume`` from the same chunks ``load_market`` admitted (D7, option B).

    Same manifest (its ``source_manifest_sha256`` must equal the admitted one), every
    chunk path checked by the CP08 guard and the loader's path-safety rule, every
    chunk sha256 verified (mandatory), and the OHLCV re-read from those bytes must be
    identical to the admitted frame row by row.  Otherwise: hard failure.
    """
    from .dashboard.data_loader import _safe_chunk_path, digest_file, read_table
    from .forward_isolation import guard_research_path

    if market.source_manifest_path is None:
        raise ForecastContractError(f"{market.dataset_id}: no snapshot manifest, quote_volume cannot be verified")
    raw = json.loads(Path(market.source_manifest_path).read_text(encoding="utf-8"))
    if raw.get("source_manifest_sha256") != market.source_manifest_sha256:
        raise ForecastContractError(f"{market.dataset_id}: manifest differs from the admitted snapshot")
    frames = []
    for chunk in raw.get("chunks") or []:
        path = guard_research_path(_safe_chunk_path(Path(market.data_root), chunk["file"]),
                                   purpose=f"quote_volume of {market.dataset_id}")
        expected = chunk.get("sha256")
        if not expected or digest_file(path) != expected:
            raise ForecastContractError(f"{market.dataset_id}: chunk {chunk['file']} sha256 differs from the manifest")
        frames.append(read_table(path, columns=["timestamp", *REQUIRED_COLUMNS, AMOUNT_SOURCE_COLUMN]))
    if not frames:
        raise ForecastContractError(f"{market.dataset_id}: manifest lists no chunks")
    data = pd.concat(frames, ignore_index=True)
    data.index = pd.DatetimeIndex(pd.to_datetime(data.pop("timestamp"), utc=True))
    data = data.sort_index(kind="stable")
    if data.index.has_duplicates:
        raise ForecastContractError(f"{market.dataset_id}: duplicate timestamps while reading quote_volume")
    admitted = market.frame
    if not data.index.equals(admitted.index):
        raise ForecastContractError(f"{market.dataset_id}: quote_volume rows do not match the admitted frame")
    for column in REQUIRED_COLUMNS:
        if not np.array_equal(data[column].to_numpy(dtype=np.float64), admitted[column].to_numpy(dtype=np.float64)):
            raise ForecastContractError(f"{market.dataset_id}: {column} re-read from the chunks differs from the "
                                        "admitted frame")
    amount = data[AMOUNT_SOURCE_COLUMN].astype(np.float64)
    if not np.isfinite(amount.to_numpy()).all() or (amount < 0).any():
        raise ForecastContractError(f"{market.dataset_id}: invalid quote_volume values")
    return amount, {"amount_source": f"{AMOUNT_SOURCE_COLUMN} (verified chunks)",
                    "amount_chunks_verified": len(frames)}


def load_research_market(dataset_id: str, *, catalog_path: str | Path | None = None,
                         repo_root: str | Path = ".", include_amount: bool = True) -> ResearchMarket:
    """The only E06 entry point to market data: catalog admission (role, forward path,
    provenance and alias guards of CP08) and the checksum-verifying loader.

    With ``include_amount`` the frame gains ``amount`` = the real ``quote_volume`` of the
    same verified chunks (:func:`_verified_quote_volume`); the admitted OHLCV is unchanged.
    """
    from .dataset_catalog import DEFAULT_CATALOG_PATH, Catalog, load_market

    root = Path(repo_root)
    path = Path(catalog_path) if catalog_path is not None else root / DEFAULT_CATALOG_PATH
    market = load_market(Catalog.load(path), dataset_id, repo_root=root)
    excluded = frozenset(pd.Timestamp(int(a["timestamp_ms"]), unit="ms", tz="UTC")
                         for a in market.source_anomalies if "timestamp_ms" in a)
    frame = market.frame.copy()  # the loader caches its frame: never mutate it
    provenance = {"dataset_id": market.dataset_id, "source_manifest_sha256": market.source_manifest_sha256,
                  "anomalies": len(market.source_anomalies), "missing_hours": len(market.missing_hours),
                  "amount_source": "absent"}
    if include_amount:
        amount, extra = _verified_quote_volume(market)
        frame["amount"] = amount.to_numpy()
        provenance.update(extra)
    return ResearchMarket(frame=frame, excluded=excluded, provenance=provenance)


__all__ = [
    "Capability", "Context", "ContextGapError", "DEFAULT_QUANTILES", "ForecastContractError", "ForecastProvider",
    "ForecastRequest", "ForecastResult", "InsufficientContextError", "QUANTILE_METHOD", "ResearchMarket", "SCHEMA",
    "canonical_json", "context_digest", "empirical_quantiles", "load_research_market", "now_utc", "prepare_context",
    "result_from_record", "result_to_record", "sample_statistics", "sha256_array", "sha256_json", "validate_result",
    "verify_record",
]
