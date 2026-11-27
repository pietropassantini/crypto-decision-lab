"""E06 CP-E06.2: forecast contract, baselines, serialization and CP08 isolation (no torch)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_decision_lab import forecast_provider as fp
from crypto_decision_lab.forecast_baselines import EmpiricalReturnProvider, MomentumProvider, RandomWalkProvider

REPO = Path(__file__).resolve().parents[1]
CUTOFF = pd.Timestamp("2030-01-10 00:00", tz="UTC")


def bars(n: int = 400, start: str = "2030-01-01 00:00", seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    open_ = np.concatenate([[100.0], close[:-1]])
    spread = np.abs(rng.normal(0, 0.003, n)) * close
    frame = pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + spread,
                          "low": np.minimum(open_, close) - spread, "close": close,
                          "volume": rng.lognormal(5, 0.3, n)},
                         index=pd.date_range(start, periods=n, freq="h", tz="UTC"))
    frame["amount"] = frame["volume"] * frame["close"]
    return frame


def request(**kw) -> fp.ForecastRequest:
    base = dict(symbol="BTCUSDT", cutoff=CUTOFF, lookback=96, horizon=24, seed=7)
    base.update(kw)
    return fp.ForecastRequest(**base)


# ----------------------------------------------------------------- request and temporal semantics

def test_request_targets_follow_repository_semantics():
    req = request()
    assert req.context_start == CUTOFF - pd.Timedelta(hours=96)
    assert req.target_open_times[0] == CUTOFF and req.target_open_times[-1] == CUTOFF + pd.Timedelta(hours=23)
    assert (req.target_observable_times - req.target_open_times == pd.Timedelta(hours=1)).all()
    assert fp.ForecastRequest.from_dict(req.to_dict()) == req


@pytest.mark.parametrize("bad", [dict(cutoff=pd.Timestamp("2030-01-10")),
                                 dict(cutoff=pd.Timestamp("2030-01-10 00:30", tz="UTC")),
                                 dict(quantile_levels=(0.5, 0.1)), dict(quantile_levels=(0.0, 0.5)),
                                 dict(lookback=1), dict(horizon=0), dict(timeframe="4h"), dict(symbol="btc")])
def test_request_rejects_invalid_values(bad):
    with pytest.raises(fp.ForecastContractError):
        request(**bad)


def test_context_is_exactly_the_closed_bars_before_the_cutoff():
    frame = bars()
    ctx = fp.prepare_context(frame, request())
    assert len(ctx.frame) == 96
    assert ctx.frame.index[0] == CUTOFF - pd.Timedelta(hours=96)
    assert ctx.frame.index[-1] == CUTOFF - pd.Timedelta(hours=1)
    assert ctx.anchor_price == frame.loc[CUTOFF - pd.Timedelta(hours=1), "close"]
    assert ctx.amount_source == "column"


def test_causality_future_rows_cannot_change_context_or_forecasts():
    frame = bars()
    altered = frame.copy()
    future = altered.index >= CUTOFF
    altered.loc[future, ["open", "high", "low", "close"]] *= 3.0
    altered.loc[future, "volume"] = np.nan  # even invalid future data is never inspected
    a, b = fp.prepare_context(frame, request()), fp.prepare_context(altered, request())
    assert a.input_sha256 == b.input_sha256
    pd.testing.assert_frame_equal(a.frame, b.frame)
    for provider in (RandomWalkProvider(), MomentumProvider(24), EmpiricalReturnProvider()):
        assert np.array_equal(provider.forecast(a).point, provider.forecast(b).point)


def test_gap_inside_context_is_refused_but_gap_outside_is_irrelevant():
    frame = bars()
    with pytest.raises(fp.ContextGapError, match="missing"):
        fp.prepare_context(frame.drop(CUTOFF - pd.Timedelta(hours=10)), request())
    fp.prepare_context(frame.drop(CUTOFF + pd.Timedelta(hours=3)), request())
    fp.prepare_context(frame.drop(CUTOFF - pd.Timedelta(hours=200)), request())


def test_insufficient_history():
    with pytest.raises(fp.InsufficientContextError):
        fp.prepare_context(bars(), request(cutoff=pd.Timestamp("2030-01-02 00:00", tz="UTC")))


def test_duplicate_timestamps_are_refused():
    frame = bars()
    dup = pd.concat([frame, frame.loc[[CUTOFF - pd.Timedelta(hours=5)]]])
    with pytest.raises(fp.ContextGapError, match="duplicate"):
        fp.prepare_context(dup, request())


def test_anomalous_bars_from_the_snapshot_are_refused():
    flagged = CUTOFF - pd.Timedelta(hours=12)
    with pytest.raises(fp.ContextGapError, match="anomalous"):
        fp.prepare_context(bars(), request(), excluded=[flagged])
    fp.prepare_context(bars(), request(), excluded=[CUTOFF + pd.Timedelta(hours=1)])


def test_bar_not_closed_by_the_cutoff_is_refused():
    frame = bars()
    frame["close_time"] = (frame.index.asi8 // 1_000_000) + 3_600_000 - 1
    fp.prepare_context(frame, request())
    frame.loc[CUTOFF - pd.Timedelta(hours=1), "close_time"] += 10
    with pytest.raises(fp.ContextGapError, match="closes at or after"):
        fp.prepare_context(frame, request())


@pytest.mark.parametrize("mutate,match", [
    (lambda f: f.drop(columns="volume"), "missing OHLCV"),
    (lambda f: f.tz_localize(None), "timezone-aware"),
    (lambda f: f.assign(close=f["close"].where(f.index != CUTOFF - pd.Timedelta(hours=3), np.nan)), "non-finite"),
    (lambda f: f.assign(low=f["low"].where(f.index != CUTOFF - pd.Timedelta(hours=3), -1.0)), "non-positive"),
    (lambda f: f.assign(high=f["high"].where(f.index != CUTOFF - pd.Timedelta(hours=3), 1.0)), "geometry"),
    (lambda f: f.assign(volume=-f["volume"]), "negative volume"),
])
def test_invalid_ohlcv_schema(mutate, match):
    with pytest.raises(fp.ForecastContractError, match=match):
        fp.prepare_context(mutate(bars()), request())


def test_missing_amount_is_declared_not_invented():
    ctx = fp.prepare_context(bars().drop(columns="amount"), request())
    assert ctx.amount_source == "absent" and "amount" not in ctx.frame


# ----------------------------------------------------------------- results and validation

def sample_result(**overrides) -> fp.ForecastResult:
    ctx = fp.prepare_context(bars(), request(horizon=4))
    rng = np.random.default_rng(3)
    close = ctx.anchor_price * (1 + rng.normal(0, 0.01, (50, 4)))
    samples = np.stack([close, close * 1.001, close * 0.999, close, np.ones_like(close)], axis=2)
    levels = ctx.request.quantile_levels
    kwargs = dict(request=ctx.request, provider={"provider_id": "fake", "model_id": "fake-model"},
                  config_sha256="c" * 64, input_sha256=ctx.input_sha256, anchor_price=ctx.anchor_price,
                  point=close.mean(axis=0), point_kind="mean_of_samples",
                  capabilities=("point", "quantiles", "samples"), generated_at_utc=fp.now_utc(),
                  quantiles=fp.empirical_quantiles(close, levels), quantile_levels=levels,
                  quantile_source="empirical_samples", samples=samples,
                  sample_features=("open", "high", "low", "close", "volume"))
    kwargs.update(overrides)
    return fp.ForecastResult(**kwargs)


def test_valid_result_passes():
    fp.validate_result(sample_result())


@pytest.mark.parametrize("overrides,match", [
    (dict(point=np.array([1.0, 2.0])), "point forecast"),
    (dict(point=np.array([1.0, np.nan, 1.0, 1.0])), "point forecast"),
    (dict(point=np.array([1.0, -1.0, 1.0, 1.0])), "point forecast"),
    (dict(capabilities=("quantiles", "samples")), "capabilities"),
    (dict(capabilities=("point", "samples")), "without the quantiles"),
    (dict(quantile_source="guess"), "match the samples|quantile_source"),
    (dict(provider={"provider_id": "fake"}), "model_id"),
    (dict(samples=None), "no samples returned"),
])
def test_invalid_outputs_are_refused(overrides, match):
    with pytest.raises(fp.ForecastContractError, match=match):
        fp.validate_result(sample_result(**overrides))


def test_multivariate_capability_must_match_the_output():
    """R64: symmetric to quantiles and samples."""
    with pytest.raises(fp.ForecastContractError, match="no multivariate output"):
        fp.validate_result(sample_result(capabilities=("point", "quantiles", "samples", "multivariate")))
    with pytest.raises(fp.ForecastContractError, match="no field returned"):
        fp.validate_result(sample_result(capabilities=("point", "quantiles", "samples", "multivariate"),
                                         multivariate={}))
    with pytest.raises(fp.ForecastContractError, match="without the multivariate capability"):
        fp.validate_result(sample_result(multivariate={"close": np.ones(4)}))
    fp.validate_result(sample_result(capabilities=("point", "quantiles", "samples", "multivariate"),
                                     multivariate={"close": np.ones(4)}))


def test_crossing_and_inconsistent_quantiles_are_refused():
    result = sample_result()
    crossed = result.quantiles.copy()
    crossed[[0, -1]] = crossed[[-1, 0]]
    with pytest.raises(fp.ForecastContractError, match="cross"):
        fp.validate_result(sample_result(quantiles=crossed))
    shifted = result.quantiles * 1.0001
    with pytest.raises(fp.ForecastContractError, match="do not match the samples"):
        fp.validate_result(sample_result(quantiles=shifted))


def test_no_distribution_from_a_point_forecast():
    with pytest.raises(fp.ForecastContractError, match="require the samples"):
        fp.validate_result(sample_result(samples=None, capabilities=("point", "quantiles")))


def test_sample_statistics_are_empirical_frequencies():
    result = sample_result()
    stats = fp.sample_statistics(result)
    close = result.sample_close()
    returns = close / result.anchor_price - 1
    assert np.allclose(stats["prob_up_empirical"], (returns > 0).mean(axis=0))
    assert np.allclose(stats["prob_up_empirical"] + stats["prob_down_empirical"], 1.0)  # no ties in continuous data
    assert np.allclose(stats["expected_return"], returns.mean(axis=0))
    assert np.allclose(stats["interval_0.10_0.90_width"], stats["q0.90_return"] - stats["q0.10_return"])
    assert {"interval_0.05_0.95_width", "interval_0.25_0.75_width", "return_std"} <= set(stats)


# ----------------------------------------------------------------- serialization and hashes

def test_record_round_trip_and_tamper_detection():
    result = sample_result()
    record = json.loads(json.dumps(fp.result_to_record(result)))
    back = fp.result_from_record(record, samples=result.samples)
    assert np.array_equal(back.point, result.point) and np.array_equal(back.samples, result.samples)
    assert back.request == result.request and back.quantile_levels == result.quantile_levels
    tampered = dict(record, point=[p * 1.01 for p in record["point"]])
    with pytest.raises(fp.ForecastContractError, match="record_sha256"):
        fp.verify_record(tampered)
    with pytest.raises(fp.ForecastContractError, match="samples_sha256"):
        fp.verify_record(record, samples=result.samples * 1.0001)


def test_record_without_sidecar_samples_is_flagged():
    record = fp.result_to_record(sample_result())
    back = fp.result_from_record(record)
    assert back.diagnostics["samples_not_loaded"] and "samples" not in back.capabilities


def test_inline_samples_round_trip():
    result = sample_result()
    record = json.loads(json.dumps(fp.result_to_record(result, include_samples=True)))
    assert np.allclose(fp.result_from_record(record).samples, result.samples)


def test_context_digest_depends_on_values_and_timestamps():
    frame = bars()
    base = fp.prepare_context(frame, request()).input_sha256
    changed = frame.copy()
    changed.loc[CUTOFF - pd.Timedelta(hours=2), "volume"] += 1
    assert fp.prepare_context(changed, request()).input_sha256 != base
    assert fp.prepare_context(frame, request(cutoff=CUTOFF + pd.Timedelta(hours=1))).input_sha256 != base


# ----------------------------------------------------------------- baselines

def test_baselines_follow_the_contract():
    ctx = fp.prepare_context(bars(), request())
    rw = RandomWalkProvider().forecast(ctx)
    assert np.all(rw.point == ctx.anchor_price) and rw.capabilities == ("point",)
    mom = MomentumProvider(24).forecast(ctx)
    drift = np.log(ctx.close[-1] / ctx.close[-25]) / 24
    assert np.allclose(mom.point, ctx.anchor_price * np.exp(drift * np.arange(1, 25)))
    emp = EmpiricalReturnProvider().forecast(ctx)
    assert emp.quantile_source == "model" and (np.diff(emp.quantiles, axis=0) >= 0).all()
    assert np.array_equal(emp.point, emp.quantiles[list(ctx.request.quantile_levels).index(0.5)])
    assert emp.diagnostics["returns_per_step"][0] == 95
    assert RandomWalkProvider().forecast(ctx).config_sha256 == rw.config_sha256


def test_baseline_parameter_limits():
    ctx = fp.prepare_context(bars(), request(lookback=20))
    with pytest.raises(fp.ForecastContractError, match="lookback"):
        MomentumProvider(24).forecast(ctx)
    with pytest.raises(fp.ForecastContractError, match="context returns"):
        EmpiricalReturnProvider(min_observations=30).forecast(ctx)


# ----------------------------------------------------------------- CP08 isolation

def test_reserved_forward_dataset_is_refused_by_the_only_data_entry_point():
    from crypto_decision_lab.dataset_catalog import CatalogAdmissionError

    with pytest.raises(CatalogAdmissionError, match="reserved-forward|only 'research'"):
        fp.load_research_market("BTCUSDT-1h-forward-v1", repo_root=REPO)


def test_research_entry_pointing_into_the_forward_archive_is_refused(tmp_path):
    from crypto_decision_lab.dataset_catalog import CatalogAdmissionError

    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"schema_version": "cdl.s02.catalog.v1", "reserved_dataset_ids": [
        "BTCUSDT-1h-forward-v1"], "sources": [{"dataset_id": "alias", "path": "data/forward/BTCUSDT-1h-forward-v1",
                                              "kind": "snapshot", "role": "research"}]}))
    with pytest.raises(CatalogAdmissionError):
        fp.load_research_market("alias", catalog_path=catalog, repo_root=tmp_path)


# ----------------------------------------------------------------- D7: verified quote_volume as amount

def _snapshot_repo(root: Path, *, quote=None) -> Path:
    import hashlib

    rows = 72
    index = pd.date_range("2030-03-01", periods=rows, freq="h", tz="UTC")
    open_ = 100 + np.arange(rows, dtype=float)
    chunk = pd.DataFrame({"timestamp": index, "open": open_, "high": open_ + 1, "low": open_ - 1,
                          "close": open_ + 0.5, "volume": np.full(rows, 5.0),
                          "quote_volume": np.full(rows, 512.5) if quote is None else quote})
    path = root / "data" / "chunks" / "TEST" / "c1.parquet"
    path.parent.mkdir(parents=True)
    chunk.to_parquet(path, index=False)
    snap = root / "data" / "snapshots" / "TESTUSDT-1h-raw-v1"
    snap.mkdir(parents=True)
    (snap / "raw-manifest.json").write_text(json.dumps({
        "dataset_id": "TESTUSDT-1h-raw-v1", "source_manifest_sha256": "a" * 64,
        "chunks": [{"file": "chunks/TEST/c1.parquet", "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}],
        "anomalies": []}))
    (root / "config").mkdir()
    (root / "config" / "dataset-catalog.json").write_text(json.dumps({
        "schema_version": "cdl.s02.catalog.v1", "reserved_dataset_ids": ["BTCUSDT-1h-forward-v1"],
        "sources": [{"dataset_id": "TESTUSDT-1h-raw-v1", "path": "data/snapshots/TESTUSDT-1h-raw-v1",
                     "kind": "snapshot", "role": "research"}]}))
    return root


def test_amount_is_the_real_quote_volume_of_the_admitted_chunks(tmp_path):
    root = _snapshot_repo(tmp_path)
    market = fp.load_research_market("TESTUSDT-1h-raw-v1", repo_root=root)
    assert np.all(market.frame["amount"] == 512.5)
    assert market.provenance["amount_source"] == "quote_volume (verified chunks)"
    assert market.provenance["amount_chunks_verified"] == 1
    plain = fp.load_research_market("TESTUSDT-1h-raw-v1", repo_root=root, include_amount=False)
    assert "amount" not in plain.frame and plain.provenance["amount_source"] == "absent"
    cutoff = market.frame.index[60]
    ctx = fp.prepare_context(market.frame, request(cutoff=cutoff, lookback=48))
    assert ctx.amount_source == "column"


def test_loader_cache_is_not_mutated(tmp_path):
    from crypto_decision_lab.dashboard.data_loader import load_market_data

    root = _snapshot_repo(tmp_path)
    fp.load_research_market("TESTUSDT-1h-raw-v1", repo_root=root)
    cached = load_market_data(root / "data", root / "data" / "snapshots" / "TESTUSDT-1h-raw-v1")
    assert "amount" not in cached.frame.columns


def _fake_market(root: Path, **overrides):
    from types import SimpleNamespace

    from crypto_decision_lab.dashboard.data_loader import load_market_data

    real = load_market_data(root / "data", root / "data" / "snapshots" / "TESTUSDT-1h-raw-v1")
    fields = dict(dataset_id=real.dataset_id, frame=real.frame.copy(), data_root=real.data_root,
                  source_manifest_path=real.source_manifest_path, source_manifest_sha256=real.source_manifest_sha256)
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_quote_volume_verification_failures(tmp_path):
    root = _snapshot_repo(tmp_path)
    with pytest.raises(fp.ForecastContractError, match="no snapshot manifest"):
        fp._verified_quote_volume(_fake_market(root, source_manifest_path=None))
    with pytest.raises(fp.ForecastContractError, match="differs from the admitted snapshot"):
        fp._verified_quote_volume(_fake_market(root, source_manifest_sha256="b" * 64))
    shifted = _fake_market(root)
    shifted.frame.iloc[5, shifted.frame.columns.get_loc("close")] += 0.25
    with pytest.raises(fp.ForecastContractError, match="close re-read"):
        fp._verified_quote_volume(shifted)
    fewer = _fake_market(root)
    fewer.frame = fewer.frame.iloc[1:]
    with pytest.raises(fp.ForecastContractError, match="rows do not match"):
        fp._verified_quote_volume(fewer)
    chunk = root / "data" / "chunks" / "TEST" / "c1.parquet"
    tampered = pd.read_parquet(chunk)
    tampered.loc[0, "quote_volume"] = 1.0
    market = _fake_market(root)  # admitted before the tampering
    tampered.to_parquet(chunk, index=False)
    with pytest.raises(fp.ForecastContractError, match="sha256 differs"):
        fp._verified_quote_volume(market)


def test_invalid_quote_volume_is_refused(tmp_path):
    root = _snapshot_repo(tmp_path, quote=np.r_[np.full(71, 1.0), -1.0])
    with pytest.raises(fp.ForecastContractError, match="invalid quote_volume"):
        fp.load_research_market("TESTUSDT-1h-raw-v1", repo_root=root)


def test_quote_volume_chunks_in_the_forward_archive_are_refused(tmp_path):
    from crypto_decision_lab.forward_isolation import ForwardIsolationViolation

    root = _snapshot_repo(tmp_path)
    market = _fake_market(root)
    raw = json.loads(Path(market.source_manifest_path).read_text())
    forward = root / "data" / "forward" / "BTCUSDT-1h-forward-v1" / "c1.parquet"
    forward.parent.mkdir(parents=True)
    forward.write_bytes((root / "data" / "chunks" / "TEST" / "c1.parquet").read_bytes())
    raw["chunks"][0]["file"] = "forward/BTCUSDT-1h-forward-v1/c1.parquet"
    Path(market.source_manifest_path).write_text(json.dumps(raw))
    with pytest.raises(ForwardIsolationViolation):
        fp._verified_quote_volume(market)


@pytest.mark.skipif(not (REPO / "data" / "snapshots" / "BTCUSDT-1h-raw-v1" / "raw-manifest.json").is_file(),
                    reason="research snapshot not present")
def test_real_snapshot_quote_volume():
    market = fp.load_research_market("BTCUSDT-1h-raw-v1", repo_root=REPO)
    assert market.provenance["amount_chunks_verified"] == 70
    assert market.provenance["source_manifest_sha256"].startswith("75663276")
    amount = market.frame["amount"]
    assert amount.notna().all() and (amount >= 0).all() and len(amount) == 50906
    assert len(market.excluded) == 19
