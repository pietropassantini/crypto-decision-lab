"""E06 CP-E06.2: KronosForecastProvider.

The fake-model tests need neither torch nor Kronos.  The integration tests run the
pinned Kronos-mini on CPU when the extra ``kronos`` and the weights are available, and
prove that the extracted paths are exactly the ones upstream ``predict`` averages.
"""
from __future__ import annotations

from dataclasses import dataclass
import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_decision_lab import forecast_provider as fp
from crypto_decision_lab.kronos_provider import FEATURES, KronosForecastProvider, calendar_features, kronos_input

from test_forecast_provider import CUTOFF, bars, request

REPO = Path(__file__).resolve().parents[1]


@dataclass
class FakeSpec:
    max_context: int = 512


class FakePredictor:
    """Deterministic stand-in for KronosPredictor.generate (normalised space)."""

    def __init__(self, state):
        self.state, self.calls = state, []

    def generate(self, x, x_stamp, y_stamp, pred_len, T, top_k, top_p, sample_count, verbose):
        self.calls.append(dict(x=x, x_stamp=x_stamp, y_stamp=y_stamp, pred_len=pred_len, sample_count=sample_count))
        rng = np.random.default_rng(self.state["seed"])
        last = x[:, -1:, :]
        return (last + np.cumsum(rng.normal(0, 0.05, (x.shape[0], pred_len, x.shape[2])), axis=1)).astype(np.float32)


class FakeLoaded:
    def __init__(self):
        self.state = {"seed": None}
        self.spec = FakeSpec()
        self.predictor = FakePredictor(self.state)
        self.provenance = {"model": "NeoQuasar/Kronos-fake", "model_revision": "0" * 40,
                           "tokenizer": "NeoQuasar/Kronos-Tokenizer-fake", "tokenizer_revision": "1" * 40,
                           "kronos_commit": "2" * 40, "kronos_tree": "3" * 40, "weights_sha256": {}, "clip": 5.0}


def fake_provider(**kw) -> KronosForecastProvider:
    loaded = FakeLoaded()
    return KronosForecastProvider("small", loaded=loaded, seeder=lambda s: loaded.state.update(seed=s),
                                  device="cpu", **{"sample_count": 16, **kw})


def test_result_shapes_and_capabilities():
    ctx = fp.prepare_context(bars(), request(horizon=8))
    result = fake_provider().forecast(ctx)
    assert result.samples.shape == (16, 8, 6) and result.sample_features == FEATURES
    assert result.quantiles.shape == (len(ctx.request.quantile_levels), 8)
    assert result.quantile_source == "empirical_samples" and result.point_kind == "mean_of_samples"
    assert set(result.capabilities) == {"point", "quantiles", "samples", "multivariate"}
    assert np.allclose(result.point, result.multivariate["close"])
    assert np.allclose(result.point, result.sample_close().mean(axis=0), rtol=1e-6)
    assert result.provider["model_revision"] == "0" * 40 and result.sampling["seed"] == 7


def test_batch_replication_and_timestamps_passed_to_kronos():
    provider = fake_provider()
    ctx = fp.prepare_context(bars(), request(horizon=8))
    provider.forecast(ctx)
    call = provider.loaded.predictor.calls[-1]
    assert call["sample_count"] == 1 and call["x"].shape == (16, 96, 6)
    assert all(np.array_equal(call["x"][0], call["x"][i]) for i in range(16))
    assert np.array_equal(call["y_stamp"][0], calendar_features(ctx.request.target_open_times))
    assert np.array_equal(call["x_stamp"][0, -1], calendar_features(pd.DatetimeIndex([CUTOFF - pd.Timedelta(hours=1)]))[0])


def test_calendar_features_match_upstream_definition():
    times = pd.Series(pd.date_range("2030-02-27 21:00", periods=6, freq="h", tz="UTC"))
    upstream = np.stack([times.dt.minute, times.dt.hour, times.dt.weekday, times.dt.day, times.dt.month], axis=1)
    assert np.array_equal(calendar_features(times), upstream.astype(np.float32))


def test_reproducible_with_seed_and_seed_sensitive():
    ctx = fp.prepare_context(bars(), request(horizon=8))
    provider = fake_provider()
    a, b = provider.forecast(ctx), provider.forecast(ctx)
    assert np.array_equal(a.samples, b.samples)
    other = provider.forecast(fp.prepare_context(bars(), request(horizon=8, seed=8)))
    assert not np.array_equal(a.samples, other.samples)


def test_seed_is_mandatory_and_context_is_never_truncated():
    provider = fake_provider()
    with pytest.raises(fp.ForecastContractError, match="seed"):
        provider.forecast(fp.prepare_context(bars(), request(seed=None)))
    provider.loaded.spec.max_context = 64
    with pytest.raises(fp.ForecastContractError, match="max_context"):
        provider.forecast(fp.prepare_context(bars(), request()))


def test_input_modes():
    ctx = fp.prepare_context(bars(), request())
    x, source = kronos_input(ctx, "ohlcv", "require")
    assert source == "data" and np.allclose(x[:, 5], ctx.frame["amount"].to_numpy(), rtol=1e-6)
    x, source = kronos_input(ctx, "ohlc", "require")
    assert source == "zero" and not x[:, 4:].any()
    x, _ = kronos_input(ctx, "close_only", "require")
    assert all(np.array_equal(x[:, i], x[:, 3]) for i in range(4)) and not x[:, 4:].any()
    no_amount = fp.prepare_context(bars().drop(columns="amount"), request())
    with pytest.raises(fp.ForecastContractError, match="amount"):
        kronos_input(no_amount, "ohlcv", "require")
    x, source = kronos_input(no_amount, "ohlcv", "approximate")
    assert source.startswith("approximate")
    f = no_amount.frame
    assert np.allclose(x[:, 5], f["volume"] * f[["open", "high", "low", "close"]].mean(axis=1), rtol=1e-6)


def test_causality_with_the_provider():
    frame = bars()
    altered = frame.copy()
    altered.loc[altered.index >= CUTOFF, "close"] *= 5
    provider = fake_provider()
    a = provider.forecast(fp.prepare_context(frame, request(horizon=8)))
    b = provider.forecast(fp.prepare_context(altered, request(horizon=8)))
    assert np.array_equal(a.samples, b.samples) and a.input_sha256 == b.input_sha256


def test_invalid_model_output_is_refused():
    provider = fake_provider()
    provider.loaded.predictor.generate = lambda *a, **k: np.full((16, 8, 6), np.nan, dtype=np.float32)
    with pytest.raises(fp.ForecastContractError):
        provider.forecast(fp.prepare_context(bars(), request(horizon=8)))
    provider.loaded.predictor.generate = lambda *a, **k: np.zeros((16, 7, 6), dtype=np.float32)
    with pytest.raises(fp.ForecastContractError, match="shape"):
        provider.forecast(fp.prepare_context(bars(), request(horizon=8)))


def test_record_round_trip_keeps_kronos_provenance():
    result = fake_provider().forecast(fp.prepare_context(bars(), request(horizon=8)))
    back = fp.result_from_record(fp.result_to_record(result), samples=result.samples)
    assert back.provider == result.provider and back.config_sha256 == result.config_sha256


# ----------------------------------------------------------------- real pinned Kronos-mini

def _runtime():
    if importlib.util.find_spec("torch") is None or importlib.util.find_spec("huggingface_hub") is None:
        return None
    import os

    from crypto_decision_lab import kronos_runtime as kr

    os.environ.setdefault("HF_HOME", str(REPO / kr.DEFAULT_HF_HOME))
    try:
        return kr.load_kronos("mini", device="cpu", kronos_root=REPO / kr.DEFAULT_KRONOS_ROOT)
    except Exception:
        return None


@pytest.fixture(scope="module")
def mini():
    loaded = _runtime()
    if loaded is None:
        pytest.skip("pinned Kronos runtime or weights not available (extra 'kronos')")
    return loaded


def test_paths_mean_equals_upstream_predict(mini):
    from crypto_decision_lab.kronos_runtime import seed_everything
    from model.kronos import calc_time_stamps  # upstream, pinned checkout

    frame = bars(200)
    req = request(cutoff=frame.index[64], lookback=64, horizon=6, seed=11)
    ctx = fp.prepare_context(frame, req)
    provider = KronosForecastProvider("mini", loaded=mini, device="cpu", sample_count=4)
    result = provider.forecast(ctx)
    seed_everything(11)
    upstream = mini.predictor.predict(df=ctx.frame[list(FEATURES)].reset_index(drop=True),
                                      x_timestamp=pd.Series(ctx.frame.index), y_timestamp=pd.Series(req.target_open_times),
                                      pred_len=6, T=1.0, top_k=0, top_p=0.9, sample_count=4, verbose=False)
    for i, name in enumerate(FEATURES):
        assert np.allclose(result.multivariate[name], upstream[name].to_numpy(), rtol=1e-6, atol=1e-6), name
    assert np.allclose(result.sample_close().mean(axis=0), upstream["close"].to_numpy(), rtol=1e-5)
    assert np.array_equal(calendar_features(ctx.frame.index), calc_time_stamps(pd.Series(ctx.frame.index)).values
                          .astype(np.float32))


def test_real_model_reproducible_and_causal(mini):
    frame = bars(200)
    req = request(cutoff=frame.index[80], lookback=64, horizon=4, seed=5)
    provider = KronosForecastProvider("mini", loaded=mini, device="cpu", sample_count=3)
    a = provider.forecast(fp.prepare_context(frame, req))
    altered = frame.copy()
    altered.loc[altered.index >= req.cutoff, "close"] *= 2
    b = provider.forecast(fp.prepare_context(altered, req))
    assert np.array_equal(a.samples, b.samples)
    assert a.diagnostics["amount_source"] == "data"
