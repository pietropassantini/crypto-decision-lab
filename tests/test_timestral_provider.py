"""E06 CP-E06.2: Timestral archive and live adapters."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_decision_lab import forecast_provider as fp
from crypto_decision_lab import timestral_provider as tp
from crypto_decision_lab.sync import digest

from test_forecast_provider import CUTOFF, bars

REPO = Path(__file__).resolve().parents[1]


def req(**kw):
    base = dict(symbol="BTCUSDT", cutoff=CUTOFF, lookback=168, horizon=24, seed=None)
    base.update(kw)
    return fp.ForecastRequest(**base)


def make_archive(root: Path, ctx: fp.Context, *, revision=tp.TIMESTRAL_REVISION, source="new-inference") -> Path:
    archive = root / "S02-CP06A-historical-expansion-v2"
    folder = archive / "window-0000"
    folder.mkdir(parents=True)
    (archive / "config.json").write_text(json.dumps({
        "schema_version": tp.ARCHIVE_SCHEMA, "model": tp.TIMESTRAL_MODEL, "revision": tp.TIMESTRAL_REVISION,
        "lookback": 168, "horizon": 24, "source_manifest_sha256": tp.SNAPSHOT_SOURCE_MANIFEST,
        "windows_sha256": tp.SNAPSHOT_WINDOWS}))
    anchor = ctx.anchor_price
    steps = np.arange(1, 25)
    pd.DataFrame({"timestamp": pd.date_range(CUTOFF, periods=24, freq="h", tz="UTC"),
                  "actual": np.full(24, 1e9), "timestral_p10": anchor * (1 - 0.01 * np.sqrt(steps)),
                  "timestral_p50": anchor * (1 + 0.0001 * steps), "timestral_p90": anchor * (1 + 0.01 * np.sqrt(steps)),
                  "naive": anchor}).to_parquet(folder / "forecast.parquet", index=False)
    (folder / "metrics.json").write_text(json.dumps({
        "source": source, "revision_requested": revision, "last_context_close": float(np.float32(anchor)),
        "forecast_sha256": digest(folder / "forecast.parquet"),
        "provenance": {"forecast_start_utc": CUTOFF.isoformat(), "windows_sha256": tp.SNAPSHOT_WINDOWS,
                       "source_manifest_sha256": tp.SNAPSHOT_SOURCE_MANIFEST}}))
    return archive


@pytest.fixture
def ctx():
    return fp.prepare_context(bars(), req())


def test_archive_forecast_reads_model_quantiles_only(tmp_path, ctx, monkeypatch):
    archive = make_archive(tmp_path, ctx)
    read_columns = []
    original = pd.read_parquet
    monkeypatch.setattr(tp.pd, "read_parquet", lambda p, columns=None, **k: read_columns.append(columns) or
                        original(p, columns=columns, **k))
    result = tp.TimestralArchiveProvider(archive).forecast(ctx)
    assert "actual" not in read_columns[0]
    assert result.quantile_levels == (0.1, 0.5, 0.9) and result.quantile_source == "model"
    assert result.point_kind == "median" and np.array_equal(result.point, result.quantiles[1])
    assert result.capabilities == ("point", "quantiles") and result.samples is None
    assert result.diagnostics["revision_pinned"] is True
    short = tp.TimestralArchiveProvider(archive).forecast(fp.prepare_context(bars(), req(horizon=8)))
    assert short.point.shape == (8,)


def test_archive_refuses_tampering_and_mismatches(tmp_path, ctx):
    archive = make_archive(tmp_path, ctx)
    provider = tp.TimestralArchiveProvider(archive)
    with pytest.raises(fp.ForecastContractError, match="lookback"):
        provider.forecast(fp.prepare_context(bars(), req(lookback=128)))
    with pytest.raises(fp.ForecastContractError, match="no archived"):
        provider.forecast(fp.prepare_context(bars(), req(cutoff=CUTOFF + pd.Timedelta(hours=24))))
    shifted = bars()
    shifted.loc[CUTOFF - pd.Timedelta(hours=1), ["close", "high"]] *= 1.01
    with pytest.raises(fp.ForecastContractError, match="anchor"):
        provider.forecast(fp.prepare_context(shifted, req()))
    parquet = archive / "window-0000" / "forecast.parquet"
    frame = pd.read_parquet(parquet)
    frame.loc[0, "timestral_p50"] *= 2
    frame.to_parquet(parquet, index=False)
    with pytest.raises(fp.ForecastContractError, match="sha256"):
        provider.forecast(ctx)


def test_unpinned_revision_is_refused_unless_allowed(tmp_path, ctx):
    archive = make_archive(tmp_path, ctx, revision=None, source="S02-CP02-reused")
    with pytest.raises(fp.ForecastContractError, match="not the pinned"):
        tp.TimestralArchiveProvider(archive).forecast(ctx)
    result = tp.TimestralArchiveProvider(archive, allow_unpinned_revision=True).forecast(ctx)
    assert result.diagnostics["revision_pinned"] is False


def test_archive_config_must_match_pins(tmp_path, ctx):
    archive = make_archive(tmp_path, ctx)
    config = json.loads((archive / "config.json").read_text())
    config["revision"] = "f" * 40
    (archive / "config.json").write_text(json.dumps(config))
    with pytest.raises(fp.ForecastContractError, match="pinned"):
        tp.TimestralArchiveProvider(archive)


def test_archive_under_forward_path_is_refused(tmp_path):
    from crypto_decision_lab.forward_isolation import ForwardIsolationViolation

    with pytest.raises(ForwardIsolationViolation):
        tp.TimestralArchiveProvider(tmp_path / "data" / "forward" / "x")


class FakePrediction:
    def __init__(self, base):
        self.median = base

    def quantile(self, q):
        return self.median * (1 + (q - 0.5) * 0.1)


class FakeTimestral:
    def forecast(self, context, prediction_length):
        assert context.dtype == np.float32
        return FakePrediction(np.full(prediction_length, float(context[-1])))


def test_live_adapter_with_pinned_revision(ctx):
    provider = tp.TimestralLiveProvider(model=FakeTimestral())
    result = provider.forecast(fp.prepare_context(bars(), req(lookback=128, horizon=8)))
    assert result.provider["model_revision"] == tp.TIMESTRAL_REVISION and result.provider["mode"] == "live"
    assert result.quantiles.shape == (3, 8) and (np.diff(result.quantiles, axis=0) >= 0).all()


def test_live_adapter_rejects_wrong_length(ctx):
    class Bad(FakeTimestral):
        def forecast(self, context, prediction_length):
            return FakePrediction(np.ones(prediction_length + 1))

    with pytest.raises(fp.ForecastContractError, match="expected"):
        tp.TimestralLiveProvider(model=Bad()).forecast(ctx)


REAL_ARCHIVE = REPO / tp.DEFAULT_ARCHIVE


@pytest.mark.skipif(not (REAL_ARCHIVE / "config.json").is_file(), reason="S02-CP06A-v2 archive not present")
def test_real_archive_pins_and_one_early_window():
    """Pins of the real archive and one 2021 window (development-era, pre-cutoff): no target is read."""
    provider = tp.TimestralArchiveProvider(REAL_ARCHIVE)
    cutoffs = provider.cutoffs()
    assert len(cutoffs) == 2053 and all(c.hour == 0 for c in cutoffs)
    market = fp.load_research_market("BTCUSDT-1h-raw-v1", repo_root=REPO)
    cutoff = pd.Timestamp("2021-01-09 00:00", tz="UTC")  # window-0001, new inference at the pinned revision
    ctx = fp.prepare_context(market.frame, req(cutoff=cutoff), excluded=market.excluded)
    result = provider.forecast(ctx)
    assert result.diagnostics["revision_pinned"] is True and result.point.shape == (24,)
    with pytest.raises(fp.ForecastContractError, match="not the pinned"):
        provider.forecast(fp.prepare_context(market.frame, req(cutoff=cutoffs[0]), excluded=market.excluded))
