"""E06 CP-E06.4: runner guards, populations, selection, outcome rules, resume and integrity.

Everything runs on SYNTHETIC data with fake Kronos/Timestral models: no torch, no real
market data, no experimental forecast.
"""
from __future__ import annotations

import copy
import itertools
import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_decision_lab import forecast_provider as fp
from crypto_decision_lab import kronos_experiment as ke
from crypto_decision_lab.kronos_provider import KronosForecastProvider

from test_kronos_provider import FakeLoaded

REPO = Path(__file__).resolve().parents[1]
REAL_SPEC = REPO / "config" / "experiments" / "E06-kronos-zero-shot-v1.json"
SHA_BTC, SHA_ETH = "a" * 64, "b" * 64


# ----------------------------------------------------------------- synthetic world

def synthetic_market(seed: int, sha: str, *, start="2029-12-20", end="2030-04-25") -> fp.ResearchMarket:
    idx = pd.date_range(start, end, freq="h", tz="UTC", inclusive="left")
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx))))
    open_ = np.concatenate([[100.0], close[:-1]])
    spread = np.abs(rng.normal(0, 0.002, len(idx))) * close
    frame = pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + spread,
                          "low": np.minimum(open_, close) - spread, "close": close,
                          "volume": rng.lognormal(5, 0.3, len(idx))}, index=idx)
    frame["amount"] = frame["volume"] * frame["close"]
    return fp.ResearchMarket(frame=frame, excluded=frozenset(), provenance={"source_manifest_sha256": sha})


def synthetic_spec(tmp: Path, *, status="PREREGISTERED", **rc_overrides) -> Path:
    spec = json.loads(REAL_SPEC.read_text(encoding="utf-8"))
    spec["status"] = status
    spec["inputs"]["windows"]["approved"] = {
        "development": {"start": "2030-01-10 00:00", "end": "2030-02-10 00:00"},
        "validation": {"start": "2030-02-10 00:00", "end": "2030-03-10 00:00"},
        "confirmation": {"start": "2030-03-10 00:00", "end": "2030-04-20 00:00"}}
    rc = spec["run_config"]
    rc.update({"source_manifest_sha256": SHA_BTC, "replication_source_manifest_sha256": SHA_ETH, "max_lookback": 48})
    rc["kronos"].update({"models": ["mini", "small"], "lookbacks": [24, 48], "controlled_lookback": 24,
                         "sample_count": 8, "device": "cpu"})
    rc["baselines"].update({"lookback": 48, "momentum_window": 6, "empirical_min_observations": 10})
    rc["timestral"].update({"lookback": 24, "check_windows": 2, "check_year": 2030})
    rc["acceptance"]["minimum_sample"] = {"development": 20, "validation": 20, "confirmation": 30}
    rc["bootstrap"]["reps"] = 300
    for key, value in rc_overrides.items():
        rc[key] = value
    path = tmp / "spec.json"
    path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    return path


class FakeTimestralArchive:
    def __init__(self, unpinned=()):
        self.unpinned = set(unpinned)

    def cutoffs(self):
        return list(pd.date_range("2030-01-05", "2030-04-19", freq="D", tz="UTC"))

    def forecast(self, ctx):
        if ctx.request.cutoff in self.unpinned:
            raise fp.ForecastContractError("window-x: archived with revision None, not the pinned 9874")
        return _timestral_result(ctx, "archive")


class FakeTimestralLive:
    calls = 0

    def forecast(self, ctx):
        FakeTimestralLive.calls += 1
        return _timestral_result(ctx, "live")


def _timestral_result(ctx, mode):
    from crypto_decision_lab.timestral_provider import _result

    a, H = ctx.anchor_price, ctx.request.horizon
    steps = np.arange(1, H + 1)
    cfg = {"provider_id": "timestral", "mode": mode, "model_id": "fake-timestral", "model_revision": "9" * 40}
    return _result(ctx, cfg, a * (1 - 0.01 * np.sqrt(steps)), a * (1 + 0.0002 * steps), a * (1 + 0.01 * np.sqrt(steps)),
                   runtime={}, diagnostics={}, provider_id="timestral")


class FakeFactory:
    """Real baselines and the real KronosForecastProvider code around a fake Kronos model."""

    def __init__(self, rc, *, fail=None, interrupt_after=None, unpinned=()):
        self.rc, self.fail, self.interrupt_after = rc, fail or {}, interrupt_after
        self.forecasts = 0
        self.archive, self.live = FakeTimestralArchive(unpinned), FakeTimestralLive()

    def provider(self, config):
        real = ke.ProviderFactory(self.rc, repo_root=REPO)
        if config.kind == "kronos":
            loaded = FakeLoaded()
            inner = KronosForecastProvider(config.model, loaded=loaded, seeder=lambda s: loaded.state.update(seed=s),
                                           device="cpu", sample_count=int(self.rc.kronos["sample_count"]),
                                           input_mode=config.input_mode, amount_policy="require")
        else:
            inner = real.provider(config)
        factory = self

        class Wrapped:
            def forecast(_self, ctx):
                factory.forecasts += 1
                if factory.interrupt_after is not None and factory.forecasts > factory.interrupt_after:
                    raise KeyboardInterrupt("simulated interruption")
                if ctx.request.cutoff in factory.fail.get(config.config_id, ()):
                    raise fp.ForecastContractError("simulated provider failure")
                return inner.forecast(ctx)

        return Wrapped()

    def timestral_archive(self):
        return self.archive

    def timestral_live(self):
        return self.live

    def release(self):
        pass


def git(root: Path, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def make_repo(tmp: Path) -> Path:
    root = tmp / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "t")
    (root / "README").write_text("x")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


def experiment(tmp: Path, spec: Path, root: Path, factory=None, out="out", **kw):
    markets = {"BTCUSDT-1h-raw-v1": synthetic_market(1, SHA_BTC), "ETHUSDT-1h-raw-v1": synthetic_market(2, SHA_ETH)}
    spec_obj, _ = ke.load_spec(spec)
    rc = ke.run_config(spec_obj)
    return ke.Experiment(spec, repo_root=root, output_dir=tmp / out, market_loader=lambda ds: markets[ds],
                         factory=factory or FakeFactory(rc, **kw))


def commit_selection(root: Path, exp: ke.Experiment) -> None:
    target = root / "reports" / "e06" / "selection.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(exp.out / "selection.json", target)
    git(root, "add", "reports/e06/selection.json")
    git(root, "commit", "-q", "-m", "selection")


# ----------------------------------------------------------------- guards against premature runs

def test_draft_spec_is_refused_before_any_data_is_read(tmp_path):
    spec = synthetic_spec(tmp_path, status="DRAFT")

    def loader(_):
        pytest.fail("data must not be read for a DRAFT spec")

    with pytest.raises(ke.ExperimentGuardError, match="only a PREREGISTERED spec"):
        ke.Experiment(spec, repo_root=tmp_path, output_dir=tmp_path / "out", market_loader=loader)
    assert not (tmp_path / "out").exists()
    assert ke.main(["develop", "--spec", str(spec), "--output-dir", str(tmp_path / "out")]) == 2
    assert ke.main(["evaluate", "--spec", str(spec), "--output-dir", str(tmp_path / "out")]) == 2
    assert not (tmp_path / "out").exists()


def test_the_real_spec_is_a_draft_and_cannot_run(tmp_path):
    with pytest.raises(ke.ExperimentGuardError, match="DRAFT"):
        ke.Experiment(REAL_SPEC, repo_root=REPO, output_dir=tmp_path / "out")
    st = ke.status(REAL_SPEC, tmp_path / "out")
    assert st["status"] == "DRAFT" and st["runnable"] is False


def test_output_inside_the_forward_archive_is_refused(tmp_path):
    from crypto_decision_lab.forward_isolation import ForwardIsolationViolation

    spec = synthetic_spec(tmp_path)
    with pytest.raises(ForwardIsolationViolation):
        ke.Experiment(spec, repo_root=tmp_path, output_dir=tmp_path / "data" / "forward" / "x",
                      market_loader=lambda ds: None, factory=object())


def test_evaluate_requires_a_committed_unchanged_selection(tmp_path):
    root = make_repo(tmp_path)
    exp = experiment(tmp_path, synthetic_spec(tmp_path), root)
    with pytest.raises(ke.ExperimentGuardError, match="requires selection.json"):
        exp.evaluate()
    exp.develop()
    with pytest.raises(ke.ExperimentGuardError, match="not committed"):
        exp.evaluate()
    commit_selection(root, exp)
    (root / "reports/e06/selection.json").write_text("{}")
    with pytest.raises(ke.ExperimentGuardError, match="local changes"):
        exp.evaluate()
    git(root, "checkout", "--", "reports/e06/selection.json")
    assert not list((exp.out / "forecasts").glob("*/validation/*")), "no evaluation forecast before the guard passes"


def test_spec_changed_after_preregistration_is_refused(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    experiment(tmp_path, spec, root).preregistration()
    obj = json.loads(spec.read_text())
    obj["run_config"]["acceptance"]["delta"] = 0.001
    spec.write_text(json.dumps(obj))
    with pytest.raises(ke.ExperimentGuardError, match="spec changed"):
        experiment(tmp_path, spec, root).develop()


def test_manifest_digest_must_match_the_spec(tmp_path):
    spec = synthetic_spec(tmp_path)
    exp = ke.Experiment(spec, repo_root=tmp_path, output_dir=tmp_path / "out",
                        market_loader=lambda ds: synthetic_market(1, "c" * 64), factory=object())
    with pytest.raises(ke.ExperimentGuardError, match="differs from the preregistered"):
        exp.market("BTCUSDT-1h-raw-v1")


# ----------------------------------------------------------------- populations

def test_data_valid_cutoffs_apply_the_embargo_and_validity_rule():
    market = synthetic_market(1, SHA_BTC)
    w = ke.Window("w", pd.Timestamp("2030-01-10", tz="UTC"), pd.Timestamp("2030-01-20", tz="UTC"))
    cut = ke.data_valid_cutoffs(market.frame.index, (), w, max_lookback=48, steps=24)
    assert cut[0] == w.start and cut[-1] == pd.Timestamp("2030-01-19", tz="UTC") and len(cut) == 10
    assert all(c + pd.Timedelta(hours=24) <= w.end for c in cut)
    # Short lookback (2 h) isolates the roles of a bar: context, target, exit bar, anomaly.
    ts = lambda s: pd.Timestamp(s, tz="UTC")
    frame = market.frame.drop([ts("2030-01-13 22:00"),   # context of 01-14 (T-2h) and target step 23 of 01-13
                               ts("2030-01-15 10:00"),   # target step 11 of 01-15 only
                               ts("2030-01-19 00:00")])  # exit bar of 01-18 and first target bar of 01-19
    flagged = [ts("2030-01-11 05:00")]                    # anomalous target bar of 01-11
    kept = ke.data_valid_cutoffs(frame.index, flagged, w, max_lookback=2, steps=24)
    assert set(cut) - set(kept) == {ts("2030-01-11"), ts("2030-01-13"), ts("2030-01-14"), ts("2030-01-15"),
                                    ts("2030-01-18"), ts("2030-01-19")}
    # Brute force with the long lookback: a cutoff is dropped iff its [T-48h, T+24h] range touches a bad bar.
    bad = {ts("2030-01-13 22:00"), ts("2030-01-15 10:00"), ts("2030-01-19 00:00"), *flagged}
    kept48 = ke.data_valid_cutoffs(frame.index, flagged, w, max_lookback=48, steps=24)
    for c in cut:
        touched = any(c - pd.Timedelta(hours=48) <= b <= c + pd.Timedelta(hours=24) for b in bad)
        assert (c not in kept48) == touched


def test_seed_rule():
    assert ke.seed_for(pd.Timestamp("1970-01-02", tz="UTC")) == 24
    from datetime import datetime, timezone

    expected = int(datetime(2025, 3, 1, tzinfo=timezone.utc).timestamp()) // 3600
    assert ke.seed_for(pd.Timestamp("2025-03-01", tz="UTC")) == expected == 483_552


# ----------------------------------------------------------------- selection and outcome rules

def test_selection_tie_rule_is_order_independent_and_relative_to_the_best():
    skills = {"base-128": 0.1000, "small-256": 0.0992, "mini-512": 0.0984, "mini-128": 0.05}
    meta = {"base-128": ("base", 128), "small-256": ("small", 256), "mini-512": ("mini", 512), "mini-128": ("mini", 128)}
    results = set()
    for perm in itertools.permutations(skills):
        chosen, tie = ke.select_configuration({k: skills[k] for k in perm}, meta, tolerance=0.001,
                                              model_order=["mini", "small", "base"])
        results.add(chosen)
    # mini-512 is within 0.001 of small-256 but not of the best: a chained comparison would pick it.
    assert results == {"small-256"} and tie["tied_set"] == ["small-256", "base-128"]
    same = {"a": 0.05, "b": 0.05}
    chosen, _ = ke.select_configuration(same, {"a": ("small", 128), "b": ("small", 64)}, tolerance=0.001,
                                        model_order=["mini", "small", "base"])
    assert chosen == "b"  # same model: shorter lookback
    with pytest.raises(ke.ExperimentGuardError):
        ke.select_configuration({"a": None}, {"a": ("mini", 1)}, tolerance=0.001, model_order=["mini"])


def _rc():
    spec, _ = ke.load_spec(REAL_SPEC, require_preregistered=False)
    return ke.run_config(spec)


def _win(n, skill, p, upper):
    return {"n": n, "skill": skill, "dm": {"p_value": p}, "bounds": {"upper": upper, "lower": None}}


@pytest.mark.parametrize("val,conf,expected", [
    (_win(245, 0.03, 0.01, 0.05), _win(356, 0.01, 0.02, 0.03), "CANDIDATE"),
    (_win(245, 0.03, 0.01, 0.05), _win(356, 0.01, 0.20, 0.03), "INCONCLUSIVE"),   # confirmation fails
    (_win(245, 0.015, 0.01, 0.03), _win(356, 0.02, 0.01, 0.04), "INCONCLUSIVE"),  # significant but below delta
    (_win(245, -0.01, 0.80, 0.015), _win(356, 0.02, 0.01, 0.04), "REJECTED"),     # upper bound excludes delta
    (_win(245, -0.01, 0.80, 0.025), _win(356, 0.02, 0.01, 0.04), "INCONCLUSIVE"), # not excluded
    (_win(150, 0.05, 0.001, 0.08), _win(356, 0.05, 0.001, 0.08), "INCONCLUSIVE"), # sample below minimum
    (_win(245, None, 1.0, None), _win(356, 0.05, 0.001, 0.08), "INCONCLUSIVE"),   # undefined skill
])
def test_outcome_rules(val, conf, expected):
    assert ke.decide_outcome(val, conf, _rc(), integrity=[])[0] == expected


def test_integrity_violation_is_invalid():
    assert ke.decide_outcome(_win(245, 0.5, 0.0, 0.6), _win(356, 0.5, 0.0, 0.6), _rc(),
                             integrity=["x"])[0] == "INVALID"


def test_window_primary_zero_reference_and_insufficient_sample():
    rc = _rc()
    zero = ke.window_primary(np.full(50, 0.01), np.zeros(50), rc)
    assert zero["skill"] is None and zero["dm"]["status"] == "DEGENERATE"
    small = ke.window_primary(np.full(5, 0.01), np.full(5, 0.02), rc)
    assert small["skill"] is None and small["status"].startswith("INSUFFICIENT")


def test_real_spec_run_config_matches_its_prose():
    spec, _ = ke.load_spec(REAL_SPEC, require_preregistered=False)
    rc = ke.run_config(spec)
    k = spec["models"]["kronos"]
    assert rc.kronos["models"] == k["candidates"]["models"] and rc.kronos["lookbacks"] == k["candidates"]["lookbacks"]
    assert rc.kronos["sample_count"] == k["sampling"]["sample_count"] == 128
    assert rc["quantile_levels"] == k["quantile_levels"]
    assert rc["source_manifest_sha256"] == spec["inputs"]["primary_dataset"]["source_manifest_sha256"]
    assert rc["replication_source_manifest_sha256"] == spec["inputs"]["replication_dataset"]["source_manifest_sha256"]
    assert rc["acceptance"]["delta"] == spec["metrics"]["primary"]["practical_threshold_delta"]
    assert rc["horizons"] == spec["inputs"]["temporal_contract"]["horizons_steps"]
    assert rc["timestral"]["lookback"] == spec["models"]["timestral"]["lookback"] == rc.kronos["controlled_lookback"]
    assert rc["acceptance"]["minimum_sample"] == spec["statistics"]["minimum_sample"]
    assert [w.name for w in rc.windows] == list(ke.WINDOWS) and rc.window("development").start == \
        pd.Timestamp("2024-07-01", tz="UTC")
    assert "best - 0.001" in spec["selection"]["rule"]


def test_real_btc_population_counts_from_timestamps_only():
    path = REPO / "data" / "snapshots" / "BTCUSDT-1h-raw-v1" / "raw-manifest.json"
    if not path.is_file():
        pytest.skip("research snapshot not present")
    market = fp.load_research_market("BTCUSDT-1h-raw-v1", repo_root=REPO, include_amount=False)
    rc = _rc()
    counts = [len(ke.data_valid_cutoffs(market.frame.index, market.excluded, w, max_lookback=512, steps=24))
              for w in rc.windows]
    assert counts == list(json.loads(REAL_SPEC.read_text())["inputs"]["cutoffs"]["counts_recommended_windows"].values())


# ----------------------------------------------------------------- end to end on synthetic data

def test_full_protocol_on_synthetic_data(tmp_path):
    root = make_repo(tmp_path)
    exp = experiment(tmp_path, synthetic_spec(tmp_path), root, unpinned={pd.Timestamp("2030-03-15", tz="UTC")})
    selection = exp.develop()
    assert selection["status"] == "SELECTED" and selection["development_population"]["n"] == 31
    assert set(selection["candidates"]) == {"kronos-mini-L24-ohlcv", "kronos-mini-L48-ohlcv",
                                            "kronos-small-L24-ohlcv", "kronos-small-L48-ohlcv"}
    assert not any((exp.out / "forecasts" / "BTCUSDT-1h-raw-v1").glob("validation")), "develop touched validation"
    assert exp.develop() == selection  # idempotent, nothing recomputed
    commit_selection(root, exp)
    report = exp.evaluate()
    assert report["outcome"] in {"CANDIDATE", "INCONCLUSIVE", "REJECTED", "INVALID"}
    assert report["selection_sha256"] == selection["sha256"]
    for w in ke.EVAL_WINDOWS:
        primary = report["windows"][w]["primary"]
        assert {"skill", "bounds", "dm", "n"} <= set(primary)
        assert primary["bounds"]["lower"] <= primary["skill"] <= primary["bounds"]["upper"]
        fam = report["windows"][w]["secondary"]["families"]
        assert len(fam["S1"]) == 15 and len(fam["S2"]) == 4 and len(fam["S3"]) == 2 and len(fam["S4"]) == 16
        assert all("p_holm" in t for f in fam.values() for t in f.values())
    assert report["replication_ETHUSDT"]["label"] in {"REPLICATED", "NOT_REPLICATED"}
    assert report["labels"]["H2"] in {"SUPPORTED", "MIXED", "NOT_SUPPORTED"}
    # Timestral: the unpinned archive window was recomputed live, the others came from the archive.
    rec = exp.store.get("BTCUSDT-1h-raw-v1/confirmation", "timestral-L24", pd.Timestamp("2030-03-15", tz="UTC"))
    assert rec["provider"]["mode"] == "live"
    other = exp.store.get("BTCUSDT-1h-raw-v1/confirmation", "timestral-L24", pd.Timestamp("2030-03-16", tz="UTC"))
    assert other["provider"]["mode"] == "archive"
    # Primary population frozen before any secondary provider of that window ran.
    events = [json.loads(line) for line in (exp.out / "run-log.jsonl").read_text().splitlines()]
    for w in ke.EVAL_WINDOWS:
        scope = f"BTCUSDT-1h-raw-v1/{w}"
        freeze = next(i for i, e in enumerate(events) if e["event"] == "primary_population" and e["scope"] == scope)
        firsts = [i for i, e in enumerate(events) if e["event"] == "forecasts" and e["scope"] == scope
                  and e["config_id"] not in (selection["selected"]["config_id"], "random_walk")]
        assert firsts and freeze < min(firsts)
    manifest = json.loads((exp.out / "manifest.json").read_text())
    assert {"report.json", "predictions.parquet", "metrics.json", "calibration.json", "statistical_tests.json",
            "selection.json", "populations.json", "preregistration.json"} <= set(manifest["files"])
    assert json.loads((exp.out / "metrics.json").read_text())["report_sha256"] == report["sha256"]
    assert exp.evaluate()["sha256"] == report["sha256"]  # report is write-once
    pred = pd.read_parquet(exp.out / "predictions.parquet")
    assert set(pred["window"]) == set(ke.EVAL_WINDOWS) and set(pred["horizon"]) == {1, 4, 8, 24}


def test_resume_after_interruption_reproduces_an_uninterrupted_run(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    spec_obj, _ = ke.load_spec(spec)
    rc = ke.run_config(spec_obj)
    interrupted = FakeFactory(rc, interrupt_after=40)
    exp = experiment(tmp_path, spec, root, factory=interrupted, out="a")
    with pytest.raises(KeyboardInterrupt):
        exp.develop()
    resumed = FakeFactory(rc)
    selection_a = experiment(tmp_path, spec, root, factory=resumed, out="a").develop()
    fresh = FakeFactory(rc)
    selection_b = experiment(tmp_path, spec, root, factory=fresh, out="b").develop()
    assert resumed.forecasts + 40 == fresh.forecasts  # nothing recomputed after the restart
    strip = lambda s: {k: v for k, v in s.items() if k not in ("created_utc", "sha256")}
    assert strip(selection_a) == strip(selection_b)
    a_recs = sorted((tmp_path / "a" / "forecasts").rglob("*.npy"))
    b_recs = sorted((tmp_path / "b" / "forecasts").rglob("*.npy"))
    assert [p.relative_to(tmp_path / "a") for p in a_recs] == [p.relative_to(tmp_path / "b") for p in b_recs]
    assert all(np.array_equal(np.load(x), np.load(y)) for x, y in zip(a_recs, b_recs))


def test_corrupted_record_stops_the_run_and_is_not_overwritten(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    exp.develop()
    record = next((exp.out / "forecasts").rglob("kronos-mini-L24-ohlcv/*.json"))
    data = json.loads(record.read_text())
    data["point"][0] *= 1.01
    record.write_text(json.dumps(data))
    (exp.out / "selection.json").unlink()
    with pytest.raises(ke.ExperimentGuardError, match="corrupted record"):
        experiment(tmp_path, spec, root).develop()
    assert json.loads(record.read_text())["point"][0] == data["point"][0]


def test_orphan_samples_from_an_interrupted_write_are_regenerated(tmp_path):
    store = ke.RecordStore(tmp_path)
    cutoff = pd.Timestamp("2030-01-10", tz="UTC")
    npy = tmp_path / "s" / "c" / "20300110T00.npy"
    npy.parent.mkdir(parents=True)
    np.save(npy, np.zeros(3))
    assert store.get("s", "c", cutoff) is None and not npy.exists()


def test_failures_are_recorded_and_primary_failures_make_the_run_invalid(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    selected = exp.develop()["selected"]["config_id"]
    commit_selection(root, exp)
    val = pd.Timestamp("2030-02-12", tz="UTC")
    conf = [pd.Timestamp("2030-03-12", tz="UTC"), pd.Timestamp("2030-03-13", tz="UTC")]
    spec_obj, _ = ke.load_spec(spec)
    factory = FakeFactory(ke.run_config(spec_obj), fail={selected: conf, "momentum-6": [val]})
    exp2 = experiment(tmp_path, spec, root, factory=factory)
    report = exp2.evaluate()
    failure = exp2.store.get("BTCUSDT-1h-raw-v1/confirmation", selected, conf[0])
    assert failure["status"] == "FAILED" and failure["cause"] == "contract_error"
    # 2 failures of 40 confirmation cutoffs > floor(1% x 40) = 0 -> INVALID; validation unaffected by momentum
    assert report["outcome"] == "INVALID" and "confirmation" in report["reason"]
    v = report["windows"]["validation"]
    assert v["primary"]["n"] == 28  # momentum failure does not remove a primary cutoff
    assert v["secondary"]["populations"]["S1:momentum-6"]["invalid"] == ["momentum-6"]


def test_rerunning_develop_after_selection_does_not_recompute(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    experiment(tmp_path, spec, root).develop()
    spec_obj, _ = ke.load_spec(spec)
    factory = FakeFactory(ke.run_config(spec_obj))
    experiment(tmp_path, spec, root, factory=factory).develop()
    assert factory.forecasts == 0
