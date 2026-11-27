"""E06 CP-E06.4: runner guards, populations, selection, outcome rules, resume and integrity.

Everything runs on SYNTHETIC data with fake Kronos/Timestral models: no torch, no real
market data, no experimental forecast.  The R56-R63 tests reproduce the attacks and
failures described in docs/REVIEW-INDEP-2026-11-27-gpt-6.2-E06-PRE.md.
"""
from __future__ import annotations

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
TS = lambda s: pd.Timestamp(s, tz="UTC")


# ----------------------------------------------------------------- synthetic world

def synthetic_market(seed: int, sha: str, *, start="2029-12-20", end="2030-04-25", drop=()) -> fp.ResearchMarket:
    idx = pd.date_range(start, end, freq="h", tz="UTC", inclusive="left")
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(idx))))
    open_ = np.concatenate([[100.0], close[:-1]])
    spread = np.abs(rng.normal(0, 0.002, len(idx))) * close
    frame = pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + spread,
                          "low": np.minimum(open_, close) - spread, "close": close,
                          "volume": rng.lognormal(5, 0.3, len(idx))}, index=idx)
    frame["amount"] = frame["volume"] * frame["close"]
    frame = frame.drop([TS(d) for d in drop])
    return fp.ResearchMarket(frame=frame, excluded=frozenset(),
                             provenance={"source_manifest_sha256": sha, "fixture": True})


def synthetic_spec(tmp: Path, *, status="PREREGISTERED", budget=None, replication=None) -> Path:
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
    rc["replication"] = replication or {"minimum_sample": {"validation": 20, "confirmation": 30}, "failure_rate_max": 0.01}
    rc["bootstrap"]["reps"] = 300
    rc["budget"] = budget or {"seconds_per_forecast": {f"{m}-L{L}": 1.0 for m in ("mini", "small") for L in (24, 48)},
                              "timestral_seconds_per_forecast": 0.1, "cap_hours": 72, "pause_factor": 1.5,
                              "min_stage_allowance_s": 600}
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
    def forecast(self, ctx):
        return _timestral_result(ctx, "live")


def _timestral_result(ctx, mode):
    from crypto_decision_lab.timestral_provider import TIMESTRAL_MODEL, TIMESTRAL_REVISION, _result

    a, H = ctx.anchor_price, ctx.request.horizon
    steps = np.arange(1, H + 1)
    cfg = {"provider_id": "timestral", "mode": mode, "model_id": TIMESTRAL_MODEL, "model_revision": TIMESTRAL_REVISION}
    return _result(ctx, cfg, a * (1 - 0.01 * np.sqrt(steps)), a * (1 + 0.0002 * steps), a * (1 + 0.01 * np.sqrt(steps)),
                   runtime={}, diagnostics={}, provider_id="timestral")


class FakeFactory:
    """Real baselines and the real KronosForecastProvider code around a fake Kronos model."""

    def __init__(self, rc, *, fail=None, interrupt_after=None, unpinned=(), runtime=None):
        self.rc, self.fail, self.interrupt_after = rc, fail or {}, interrupt_after
        self.forecasts, self.events = 0, []
        self.archive, self.live = FakeTimestralArchive(unpinned), FakeTimestralLive()
        self.runtime = runtime or {"python": "fixture", "torch": "none", "device": "cpu"}

    def runtime_identity(self):
        return dict(self.runtime)

    def gpu_snapshot(self):
        return {"fixture": True}

    def preflight(self, models):
        self.events.append(("preflight", tuple(models)))
        return {"fixture": True}

    def expected_provider(self, config):
        if config.kind == "kronos":
            return {"provider.provider_id": "kronos", "provider.model_key": config.model,
                    "provider.model_id": "NeoQuasar/Kronos-fake", "sampling.sample_count": int(self.rc.kronos["sample_count"]),
                    "diagnostics.input_mode": config.input_mode}
        return ke.ProviderFactory(self.rc, repo_root=REPO).expected_provider(config)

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
                factory.events.append(("forecast", config.config_id))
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

    def after_configuration(self):
        self.events.append(("after_configuration",))

    def release(self):
        self.events.append(("release",))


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


def markets(**kw):
    return {"BTCUSDT-1h-raw-v1": synthetic_market(1, SHA_BTC, **kw.get("btc", {})),
            "ETHUSDT-1h-raw-v1": synthetic_market(2, SHA_ETH, **kw.get("eth", {}))}


def rc_of(spec: Path):
    obj, _ = ke.load_spec(spec)
    return ke.run_config(obj)


def experiment(tmp: Path, spec: Path, root: Path, factory=None, out="out", world=None, clock=None, **kw):
    world = world or markets()
    return ke.Experiment.fixture(spec, repo_root=root, output_dir=tmp / out, market_loader=lambda ds: world[ds],
                                 factory=factory or FakeFactory(rc_of(spec), **kw), clock=clock)


def commit_selection(root: Path, exp: ke.Experiment) -> None:
    target = root / "reports" / "e06" / "selection.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(exp.out / "selection.json", target)
    git(root, "add", "reports/e06/selection.json")
    git(root, "commit", "-q", "-m", "selection")


def full_run(tmp, spec, root, **kw):
    exp = experiment(tmp, spec, root, **kw)
    exp.develop()
    commit_selection(root, exp)
    return exp, exp.evaluate()


# ----------------------------------------------------------------- R56: admission

def test_draft_spec_is_refused_before_any_data_is_read(tmp_path):
    spec = synthetic_spec(tmp_path, status="DRAFT")

    def loader(_):
        pytest.fail("data must not be read for a DRAFT spec")

    with pytest.raises(ke.ExperimentGuardError, match="only a PREREGISTERED spec"):
        ke.Experiment.fixture(spec, repo_root=tmp_path, output_dir=tmp_path / "out", market_loader=loader,
                              factory=object())
    assert not (tmp_path / "out").exists()
    for phase in ("develop", "evaluate"):
        assert ke.main([phase, "--spec", str(spec), "--output-dir", str(tmp_path / "out")]) == 2
    assert not (tmp_path / "out").exists()


def test_preregistered_status_without_the_official_register_is_refused(tmp_path):
    """R56 reproduction: a DRAFT copy with status flipped and a parameter changed, nothing registered."""
    root = make_repo(tmp_path)
    obj = json.loads(REAL_SPEC.read_text(encoding="utf-8"))
    obj["status"] = "PREREGISTERED"
    obj["run_config"]["acceptance"]["delta"] = 0.0
    spec = root / "config" / "experiments" / "E06-kronos-zero-shot-v1.json"
    spec.parent.mkdir(parents=True)
    spec.write_text(json.dumps(obj), encoding="utf-8")
    with pytest.raises(ke.ExperimentGuardError, match="not committed"):
        ke.Experiment(spec.relative_to(root), repo_root=root, output_dir=tmp_path / "out")
    assert ke.main(["develop", "--spec", str(spec), "--repo-root", str(root), "--output-dir",
                    str(tmp_path / "out")]) == 2
    assert not (tmp_path / "out").exists()


def _registered_repo(tmp_path, *, mutate=None):
    root = make_repo(tmp_path)
    rel = Path("config/experiments/E06-kronos-zero-shot-v1.json")
    obj = json.loads(REAL_SPEC.read_text(encoding="utf-8"))
    obj["status"] = "PREREGISTERED"
    (root / rel).parent.mkdir(parents=True)
    (root / rel).write_text(json.dumps(obj, indent=2), encoding="utf-8")
    reg = ke.build_register(root / rel, approved_by="coordinator", repo_root=root)
    reg["spec_path"] = rel.as_posix()
    if mutate:
        mutate(reg)
    (root / ke.REGISTER_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / ke.REGISTER_PATH).write_text(json.dumps(reg), encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "register")
    return root, rel


def test_committed_register_must_match_spec_and_code(tmp_path, monkeypatch):
    root, rel = _registered_repo(tmp_path)
    loaded = []
    monkeypatch.setattr(ke, "load_research_market", lambda *a, **k: loaded.append(a) or pytest.fail("no data"))
    exp = ke.Experiment(rel, repo_root=root, output_dir=tmp_path / "ok")  # admitted: nothing read yet
    assert exp.register["spec_sha256"] == ke.spec_sha256(root / rel) and not loaded
    # spec changed after registration
    (root / rel).write_text((root / rel).read_text().replace('"delta": 0.02', '"delta": 0.0'), encoding="utf-8")
    with pytest.raises(ke.ExperimentGuardError, match="spec_sha256"):
        ke.Experiment(rel, repo_root=root, output_dir=tmp_path / "x")
    git(root, "checkout", "--", rel.as_posix())
    # register edited without commit
    reg_path = root / ke.REGISTER_PATH
    reg_path.write_text(reg_path.read_text().replace("coordinator", "someone"), encoding="utf-8")
    with pytest.raises(ke.ExperimentGuardError, match="local changes"):
        ke.Experiment(rel, repo_root=root, output_dir=tmp_path / "x")
    git(root, "checkout", "--", ke.REGISTER_PATH.as_posix())
    # executable code differs from the registered one
    monkeypatch.setattr(ke, "executable_digest", lambda: {"files": {}, "sha256": "f" * 64})
    with pytest.raises(ke.ExperimentGuardError, match="executable_sha256"):
        ke.Experiment(rel, repo_root=root, output_dir=tmp_path / "x")


def test_register_for_another_experiment_is_refused(tmp_path):
    root, rel = _registered_repo(tmp_path, mutate=lambda r: r.update(experiment_id="E99"))
    with pytest.raises(ke.ExperimentGuardError, match="experiment_id"):
        ke.Experiment(rel, repo_root=root, output_dir=tmp_path / "x")


def test_spec_bytes_are_read_once(tmp_path, monkeypatch):
    spec = synthetic_spec(tmp_path)
    calls = []
    original = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: calls.append(self) or original(self))
    _, sha = ke.load_spec(spec)
    assert len([c for c in calls if c == spec]) == 1 and sha == ke._lf_sha(original(spec))


def test_fixture_mode_accepts_only_fixture_markets_and_explicit_output(tmp_path):
    spec = synthetic_spec(tmp_path)
    with pytest.raises(ke.ExperimentGuardError, match="explicit output"):
        ke.Experiment.fixture(spec, repo_root=tmp_path, output_dir=None, market_loader=lambda d: None, factory=object())
    real_like = fp.ResearchMarket(frame=synthetic_market(1, SHA_BTC).frame, excluded=frozenset(),
                                  provenance={"source_manifest_sha256": SHA_BTC})
    exp = ke.Experiment.fixture(spec, repo_root=tmp_path, output_dir=tmp_path / "o", market_loader=lambda d: real_like,
                                factory=object())
    with pytest.raises(ke.ExperimentGuardError, match="flagged 'fixture'"):
        exp.market("BTCUSDT-1h-raw-v1")
    assert "fixture" not in ke.main.__code__.co_names  # the CLI has no fixture path


def test_the_real_spec_is_a_draft_and_cannot_run(tmp_path):
    with pytest.raises(ke.ExperimentGuardError, match="DRAFT"):
        ke.Experiment(REAL_SPEC, repo_root=REPO, output_dir=tmp_path / "out")
    st = ke.status(REAL_SPEC, tmp_path / "out", REPO)
    assert st["status"] == "DRAFT" and st["runnable"] is False and st["register_present"] is False


def test_output_inside_the_forward_archive_is_refused(tmp_path):
    from crypto_decision_lab.forward_isolation import ForwardIsolationViolation

    with pytest.raises(ForwardIsolationViolation):
        ke.Experiment.fixture(synthetic_spec(tmp_path), repo_root=tmp_path,
                              output_dir=tmp_path / "data" / "forward" / "x", market_loader=lambda d: None,
                              factory=object())


# ----------------------------------------------------------------- R57: resumption lock

def test_resumption_with_changed_code_or_runtime_is_refused(tmp_path, monkeypatch):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    experiment(tmp_path, spec, root).preregistration()
    other_runtime = FakeFactory(rc_of(spec), runtime={"python": "fixture", "torch": "2.99", "device": "cuda:0"})
    with pytest.raises(ke.ExperimentGuardError, match="runtime identity changed"):
        experiment(tmp_path, spec, root, factory=other_runtime).develop()
    real = ke.executable_digest()
    changed = {"files": {**real["files"], "kronos_provider.py": "0" * 64}, "sha256": "e" * 64}
    monkeypatch.setattr(ke, "executable_digest", lambda: changed)
    factory = FakeFactory(rc_of(spec))
    with pytest.raises(ke.ExperimentGuardError, match=r"executable code changed since the start: \['kronos_provider.py'\]"):
        experiment(tmp_path, spec, root, factory=factory).develop()
    assert factory.forecasts == 0


def test_committing_the_selection_does_not_change_the_executable_lock(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    exp.develop()
    before = json.loads((exp.out / "preregistration.json").read_text())["executable"]["sha256"]
    commit_selection(root, exp)  # HEAD moves, code does not
    exp.evaluate()
    assert ke.executable_digest()["sha256"] == before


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
    bad = fp.ResearchMarket(frame=synthetic_market(1, SHA_BTC).frame, excluded=frozenset(),
                            provenance={"source_manifest_sha256": "c" * 64, "fixture": True})
    exp = ke.Experiment.fixture(spec, repo_root=tmp_path, output_dir=tmp_path / "out", market_loader=lambda ds: bad,
                                factory=object())
    with pytest.raises(ke.ExperimentGuardError, match="differs from the preregistered"):
        exp.market("BTCUSDT-1h-raw-v1")


# ----------------------------------------------------------------- phase order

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
    assert not list((exp.out / "forecasts").glob("*/validation")), "no evaluation forecast before the guard passes"


# ----------------------------------------------------------------- populations, seed

def test_data_valid_cutoffs_apply_the_embargo_and_validity_rule():
    market = synthetic_market(1, SHA_BTC)
    w = ke.Window("w", TS("2030-01-10"), TS("2030-01-20"))
    cut = ke.data_valid_cutoffs(market.frame.index, (), w, max_lookback=48, steps=24)
    assert cut[0] == w.start and cut[-1] == TS("2030-01-19") and len(cut) == 10
    assert all(c + pd.Timedelta(hours=24) <= w.end for c in cut)
    frame = market.frame.drop([TS("2030-01-13 22:00"),   # context of 01-14 (T-2h) and target step 23 of 01-13
                               TS("2030-01-15 10:00"),   # target step 11 of 01-15 only
                               TS("2030-01-19 00:00")])  # exit bar of 01-18 and first target bar of 01-19
    flagged = [TS("2030-01-11 05:00")]                    # anomalous target bar of 01-11
    kept = ke.data_valid_cutoffs(frame.index, flagged, w, max_lookback=2, steps=24)
    assert set(cut) - set(kept) == {TS("2030-01-11"), TS("2030-01-13"), TS("2030-01-14"), TS("2030-01-15"),
                                    TS("2030-01-18"), TS("2030-01-19")}
    bad = {TS("2030-01-13 22:00"), TS("2030-01-15 10:00"), TS("2030-01-19 00:00"), *flagged}
    kept48 = ke.data_valid_cutoffs(frame.index, flagged, w, max_lookback=48, steps=24)
    for c in cut:
        touched = any(c - pd.Timedelta(hours=48) <= b <= c + pd.Timedelta(hours=24) for b in bad)
        assert (c not in kept48) == touched


def test_seed_rule():
    from datetime import datetime, timezone

    assert ke.seed_for(TS("1970-01-02")) == 24
    expected = int(datetime(2025, 3, 1, tzinfo=timezone.utc).timestamp()) // 3600
    assert ke.seed_for(TS("2025-03-01")) == expected == 483_552


def test_real_btc_population_counts_from_timestamps_only():
    if not (REPO / "data" / "snapshots" / "BTCUSDT-1h-raw-v1" / "raw-manifest.json").is_file():
        pytest.skip("research snapshot not present")
    market = fp.load_research_market("BTCUSDT-1h-raw-v1", repo_root=REPO, include_amount=False)
    rc = _rc()
    counts = [len(ke.data_valid_cutoffs(market.frame.index, market.excluded, w, max_lookback=512, steps=24))
              for w in rc.windows]
    assert counts == list(json.loads(REAL_SPEC.read_text())["inputs"]["cutoffs"]["counts_recommended_windows"].values())


# ----------------------------------------------------------------- selection and outcome rules

def test_selection_tie_rule_is_order_independent_and_relative_to_the_best():
    skills = {"base-128": 0.1000, "small-256": 0.0992, "mini-512": 0.0984, "mini-128": 0.05}
    meta = {"base-128": ("base", 128), "small-256": ("small", 256), "mini-512": ("mini", 512), "mini-128": ("mini", 128)}
    results = set()
    for perm in itertools.permutations(skills):
        chosen, tie = ke.select_configuration({k: skills[k] for k in perm}, meta, tolerance=0.001,
                                              model_order=["mini", "small", "base"])
        results.add(chosen)
    assert results == {"small-256"} and tie["tied_set"] == ["small-256", "base-128"]
    chosen, _ = ke.select_configuration({"a": 0.05, "b": 0.05}, {"a": ("small", 128), "b": ("small", 64)},
                                        tolerance=0.001, model_order=["mini", "small", "base"])
    assert chosen == "b"
    with pytest.raises(ke.ExperimentGuardError):
        ke.select_configuration({"a": None}, {"a": ("mini", 1)}, tolerance=0.001, model_order=["mini"])


def _rc():
    spec, _ = ke.load_spec(REAL_SPEC, require_preregistered=False)
    return ke.run_config(spec)


def _win(n, skill, p, upper):
    return {"n": n, "skill": skill, "dm": {"p_value": p}, "bounds": {"upper": upper, "lower": None}}


@pytest.mark.parametrize("val,conf,expected", [
    (_win(245, 0.03, 0.01, 0.05), _win(356, 0.01, 0.02, 0.03), "CANDIDATE"),
    (_win(245, 0.03, 0.01, 0.05), _win(356, 0.01, 0.20, 0.03), "INCONCLUSIVE"),
    (_win(245, 0.015, 0.01, 0.03), _win(356, 0.02, 0.01, 0.04), "INCONCLUSIVE"),
    (_win(245, -0.01, 0.80, 0.015), _win(356, 0.02, 0.01, 0.04), "REJECTED"),
    (_win(245, -0.01, 0.80, 0.025), _win(356, 0.02, 0.01, 0.04), "INCONCLUSIVE"),
    (_win(150, 0.05, 0.001, 0.08), _win(356, 0.05, 0.001, 0.08), "INCONCLUSIVE"),
    (_win(245, None, 1.0, None), _win(356, 0.05, 0.001, 0.08), "INCONCLUSIVE"),
])
def test_outcome_rules(val, conf, expected):
    assert ke.decide_outcome(val, conf, _rc(), integrity=[])[0] == expected


def test_integrity_violation_is_invalid():
    assert ke.decide_outcome(_win(245, 0.5, 0.0, 0.6), _win(356, 0.5, 0.0, 0.6), _rc(), integrity=["x"])[0] == "INVALID"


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
    assert rc["replication"]["minimum_sample"] == {"validation": 200, "confirmation": 300}
    assert set(rc["budget"]["seconds_per_forecast"]) == {f"{m}-L{L}" for m, L in rc.candidates()}
    assert rc["budget"]["cap_hours"] == 72 and "72 GPU hours" in spec["compute_budget"]["caps"]
    assert "best - 0.001" in spec["selection"]["rule"]


# ----------------------------------------------------------------- end to end on synthetic data

def test_full_protocol_on_synthetic_data(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root, unpinned={TS("2030-03-15")})
    selection = exp.develop()
    assert selection["status"] == "SELECTED" and selection["development_population"]["n"] == 31
    assert set(selection["candidates"]) == {"kronos-mini-L24-ohlcv", "kronos-mini-L48-ohlcv",
                                            "kronos-small-L24-ohlcv", "kronos-small-L48-ohlcv"}
    assert not any((exp.out / "forecasts" / "BTCUSDT-1h-raw-v1").glob("validation")), "develop touched validation"
    assert exp.develop() == selection
    commit_selection(root, exp)
    report = exp.evaluate()
    assert report["outcome"] in {"CANDIDATE", "INCONCLUSIVE", "REJECTED", "INVALID"}
    for w in ke.EVAL_WINDOWS:
        primary = report["windows"][w]["primary"]
        assert primary["bounds"]["lower"] <= primary["skill"] <= primary["bounds"]["upper"]
        assert primary["exclusions"]["data_valid"] == primary["exclusions"]["primary_n"]
        fam = report["windows"][w]["secondary"]["families"]
        assert [len(fam[k]) for k in ("S1", "S2", "S3", "S4")] == [15, 4, 2, 16]
        assert all("p_holm" in t for f in fam.values() for t in f.values())
    rec = exp._get("BTCUSDT-1h-raw-v1", "confirmation", ke.baseline_configs(exp.rc)["timestral"], TS("2030-03-15"))
    assert rec["record"]["provider"]["mode"] == "live"
    rec = exp._get("BTCUSDT-1h-raw-v1", "confirmation", ke.baseline_configs(exp.rc)["timestral"], TS("2030-03-16"))
    assert rec["record"]["provider"]["mode"] == "archive"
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
    assert (exp.out / "COMPLETE.json").exists()
    assert exp.evaluate()["sha256"] == report["sha256"]


def test_resume_after_interruption_reproduces_an_uninterrupted_run(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root, factory=FakeFactory(rc_of(spec), interrupt_after=40), out="a")
    with pytest.raises(KeyboardInterrupt):
        exp.develop()
    resumed = FakeFactory(rc_of(spec))
    selection_a = experiment(tmp_path, spec, root, factory=resumed, out="a").develop()
    fresh = FakeFactory(rc_of(spec))
    selection_b = experiment(tmp_path, spec, root, factory=fresh, out="b").develop()
    assert resumed.forecasts + 40 == fresh.forecasts
    strip = lambda s: {k: v for k, v in s.items() if k not in ("created_utc", "sha256", "development_predictions_sha256")}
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
    data["record"]["point"][0] *= 1.01
    record.write_text(json.dumps(data))
    (exp.out / "selection.json").unlink()
    with pytest.raises(ke.ExperimentGuardError, match="sha256 mismatch"):
        experiment(tmp_path, spec, root).develop()
    assert json.loads(record.read_text())["record"]["point"][0] == data["record"]["point"][0]


def test_orphan_samples_from_an_interrupted_write_are_regenerated(tmp_path):
    store = ke.RecordStore(tmp_path)
    rc = rc_of(synthetic_spec(tmp_path))
    cfg = ke.kronos_config("mini", 24, "ohlcv")
    b = ke.binding_for("BTCUSDT-1h-raw-v1", "development", cfg, TS("2030-01-10"), rc, "BTCUSDT")
    _, npy = store._paths(b)
    npy.parent.mkdir(parents=True)
    np.save(npy, np.zeros(3))
    assert store.get(b, {}) is None and not npy.exists()


# ----------------------------------------------------------------- R59: record binding

def test_swapped_records_between_candidates_are_refused(tmp_path):
    """R59 reproduction: JSON + NPY swapped between two candidates at the same cutoff (hashes untouched)."""
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    exp.develop()
    base = exp.out / "forecasts" / "BTCUSDT-1h-raw-v1" / "development"
    a, b = base / "kronos-mini-L24-ohlcv", base / "kronos-small-L24-ohlcv"
    for ext in (".json", ".npy"):
        fa, fb = a / f"20300115T00{ext}", b / f"20300115T00{ext}"
        tmp = fa.read_bytes()
        fa.write_bytes(fb.read_bytes())
        fb.write_bytes(tmp)
    (exp.out / "selection.json").unlink()
    with pytest.raises(ke.ExperimentGuardError, match="bound to"):
        experiment(tmp_path, spec, root).develop()


def test_record_moved_to_another_cutoff_or_failure_moved_is_refused(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root, fail={"kronos-mini-L48-ohlcv": [TS("2030-01-20")]})
    exp.develop()
    d = exp.out / "forecasts" / "BTCUSDT-1h-raw-v1" / "development" / "kronos-mini-L48-ohlcv"
    failure = json.loads((d / "20300120T00.json").read_text())
    assert failure["failure"]["cause"] == "contract_error"
    (d / "20300121T00.json").write_bytes((d / "20300120T00.json").read_bytes())  # failure copied onto another cutoff
    (exp.out / "selection.json").unlink()
    with pytest.raises(ke.ExperimentGuardError, match="bound to"):
        experiment(tmp_path, spec, root).develop()


def test_record_whose_context_digest_does_not_match_the_data_is_refused(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    exp.develop()
    (exp.out / "selection.json").unlink()
    world = markets()
    frame = world["BTCUSDT-1h-raw-v1"].frame
    frame.loc[TS("2030-01-14 20:00"), "volume"] *= 2  # same anchor, different context
    with pytest.raises(ke.ExperimentGuardError, match="input_sha256"):
        experiment(tmp_path, spec, root, world=world).develop()


def test_tampered_or_moved_primary_population_is_refused(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp, _ = full_run(tmp_path, spec, root)
    pops = exp.out / "populations" / "BTCUSDT-1h-raw-v1"
    shutil.copy(pops / "validation" / "primary_population.json", pops / "confirmation" / "primary_population.json")
    with pytest.raises(ke.ExperimentGuardError, match="bound to"):
        exp._freeze("BTCUSDT-1h-raw-v1", "confirmation", ke.kronos_config("mini", 24, "ohlcv"),
                    ke.baseline_configs(exp.rc)["random_walk"], "primary")


# ----------------------------------------------------------------- R58: finalisation

def test_crash_after_the_report_is_recovered_not_reported_as_complete(tmp_path, monkeypatch):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    exp.develop()
    commit_selection(root, exp)
    original = ke._write_json_new

    def crash(path, payload):
        if path.name == "metrics.json":
            raise KeyboardInterrupt("crash after report.json")
        return original(path, payload)

    monkeypatch.setattr(ke, "_write_json_new", crash)
    with pytest.raises(KeyboardInterrupt):
        exp.evaluate()
    assert (exp.out / "report.json").exists() and not (exp.out / "COMPLETE.json").exists()
    monkeypatch.setattr(ke, "_write_json_new", original)
    factory = FakeFactory(rc_of(spec))
    report = experiment(tmp_path, spec, root, factory=factory).evaluate()
    assert (exp.out / "COMPLETE.json").exists() and factory.forecasts == 0  # rebuilt from records only
    events = [json.loads(l) for l in (exp.out / "run-log.jsonl").read_text().splitlines()]
    assert any(e["event"] == "finalisation_restart" for e in events)
    assert json.loads((exp.out / "metrics.json").read_text())["report_sha256"] == report["sha256"]


def test_partial_predictions_parquet_is_never_reused(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    exp.develop()
    commit_selection(root, exp)
    (exp.out / "predictions.parquet").write_bytes(b"PAR1 truncated")
    exp.evaluate()
    pred = pd.read_parquet(exp.out / "predictions.parquet")
    assert len(pred) > 0


def test_altered_completed_run_is_refused(tmp_path):
    root = make_repo(tmp_path)
    exp, _ = full_run(tmp_path, synthetic_spec(tmp_path), root)
    path = exp.out / "statistical_tests.json"
    path.write_text(path.read_text().replace('"p_holm"', '"p_holm" ', 1))
    with pytest.raises(ke.ExperimentGuardError, match="altered"):
        exp.evaluate()


# ----------------------------------------------------------------- R60: outputs

def test_predictions_cover_every_provider_dataset_and_horizon(tmp_path):
    root = make_repo(tmp_path)
    exp, report = full_run(tmp_path, synthetic_spec(tmp_path), root)
    pred = pd.read_parquet(exp.out / "predictions.parquet")
    assert {"q0.05_return", "q0.50_return", "q0.95_return", "record_sha256", "samples_sha256", "anchor",
            "in_primary_population", "tradable_return"} <= set(pred.columns)
    btc = pred[pred.dataset_id == "BTCUSDT-1h-raw-v1"]
    assert {"random_walk", "momentum-6", "empirical_returns-L48", "timestral-L24"} <= set(btc.config_id)
    assert {c for c in btc.config_id if c.startswith("kronos")} >= {"kronos-mini-L24-ohlcv", "kronos-small-L24-ohlcv"}
    selected = json.loads((exp.out / "selection.json").read_text())["selected"]["config_id"]
    assert set(pred[pred.dataset_id == "ETHUSDT-1h-raw-v1"].config_id) == {selected, "random_walk"}
    assert set(pred.horizon) == {1, 4, 8, 24} and pred["record_sha256"].notna().all()
    assert (pred[pred.config_id == "timestral-L24"]["q0.05_return"].isna()).all()  # Timestral has 3 levels only
    dev = pd.read_parquet(exp.out / "development_predictions.parquet")
    assert len(set(dev.config_id)) == 5
    w = report["windows"]["confirmation"]
    per_h = w["diagnostics"]["per_horizon"]
    assert set(per_h) == {"1", "4", "8", "24"}
    assert {"crps_kronos", "brier_up_kronos_empirical", "pit_kronos", "mae_price_kronos",
            "anchor_minus_tradable"} <= set(per_h["24"])
    emp = w["secondary"]["empirical_baseline"]["h24"]
    assert {"crps", "brier_up_context_frequency", "brier_up_constant_0.5"} <= set(emp)
    assert set(w["secondary"]["coverage"]) == {f"h{h}:{c}" for h in (1, 4, 8, 24) for c in ("0.10-0.90", "0.05-0.95")}


# ----------------------------------------------------------------- R62, R63: replication and Holm

def test_replication_with_too_few_cutoffs_is_inconclusive(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path, replication={"minimum_sample": {"validation": 20, "confirmation": 300},
                                                 "failure_rate_max": 0.01})
    _, report = full_run(tmp_path, spec, root)
    assert report["replication_ETHUSDT"]["label"] == "INCONCLUSIVE"


def test_replication_failures_make_it_invalid_secondary(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    selected = exp.develop()["selected"]["config_id"]
    commit_selection(root, exp)

    class EthFailing(FakeFactory):
        def provider(self, config):
            inner = super().provider(config)

            class W:
                def forecast(_s, ctx):
                    if config.config_id == selected and ctx.request.symbol == "ETHUSDT" and ctx.request.cutoff.day == 12:
                        raise fp.ForecastContractError("eth failure")
                    return inner.forecast(ctx)
            return W()

    report = experiment(tmp_path, spec, root, factory=EthFailing(rc_of(spec))).evaluate()
    assert report["replication_ETHUSDT"]["label"] == "INVALID_SECONDARY"
    assert report["outcome"] != "INVALID"  # the BTCUSDT outcome is unaffected


def test_holm_keeps_the_preregistered_family_size():
    tests = {"a": {"skill": 0.1, "dm": {"p_value": 0.01}}}
    full = ke.apply_holm(tests, ["a", "b", "c"])
    assert full["a"]["p_holm"] == pytest.approx(0.03) and full["b"]["status"] == "NOT_RUN"
    assert full["b"]["p_holm"] == 1.0
    with pytest.raises(ke.ExperimentGuardError, match="outside the preregistered family"):
        ke.apply_holm({"z": {"dm": {"p_value": 0.5}}}, ["a"])


def test_invalid_secondary_provider_keeps_family_size_and_primary(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    exp.develop()
    commit_selection(root, exp)
    val_fail = [TS("2030-02-12")]
    report = experiment(tmp_path, spec, root, factory=FakeFactory(rc_of(spec), fail={"momentum-6": val_fail})).evaluate()
    v = report["windows"]["validation"]
    assert v["primary"]["n"] == 28
    assert v["secondary"]["populations"]["S1:momentum-6"]["invalid"] == ["momentum-6"]
    s1 = v["secondary"]["families"]["S1"]
    assert len(s1) == 15 and s1["momentum-6@h24"]["status"] == "NOT_RUN" and s1["momentum-6@h24"]["p_holm"] == 1.0


def test_primary_failures_make_the_run_invalid(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    exp = experiment(tmp_path, spec, root)
    selected = exp.develop()["selected"]["config_id"]
    commit_selection(root, exp)
    conf = [TS("2030-03-12"), TS("2030-03-13")]
    exp2 = experiment(tmp_path, spec, root, factory=FakeFactory(rc_of(spec), fail={selected: conf}))
    report = exp2.evaluate()
    assert report["outcome"] == "INVALID" and "confirmation" in report["reason"]
    assert report["windows"]["confirmation"]["primary"]["exclusions"]["failures"][selected] == {
        c.isoformat(): "contract_error" for c in conf}


# ----------------------------------------------------------------- R61: preflight, budget, GPU

def test_preflight_runs_before_any_forecast_and_cache_is_emptied_per_configuration(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    factory = FakeFactory(rc_of(spec))
    experiment(tmp_path, spec, root, factory=factory).develop()
    first_forecast = next(i for i, e in enumerate(factory.events) if e[0] == "forecast")
    assert factory.events[0][0] == "preflight" and 0 < first_forecast
    assert sum(e[0] == "after_configuration" for e in factory.events) >= 5  # rw + 4 candidates
    events = [json.loads(l) for l in (tmp_path / "out" / "run-log.jsonl").read_text().splitlines()]
    assert any(e["event"] == "preflight" and "gpu" in e for e in events)
    assert (tmp_path / "out" / "timestral_check.json").exists()  # D8 check before development forecasts


def test_missing_dependency_stops_before_forecasting(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)

    class NoTimestral(FakeFactory):
        def preflight(self, models):
            raise ke.ExperimentGuardError("preflight: package 'timestral' is not installed (D8 recompute)")

    factory = NoTimestral(rc_of(spec))
    with pytest.raises(ke.ExperimentGuardError, match="timestral"):
        experiment(tmp_path, spec, root, factory=factory).develop()
    assert factory.forecasts == 0


class FakeClock:
    def __init__(self, step):
        self.t, self.step, self.calls = 0.0, step, 0

    def __call__(self):
        self.calls += 1
        if self.calls % 2 == 0:
            self.t += self.step
        return self.t


def test_budget_pause_and_coordinator_authorisation(tmp_path):
    root = make_repo(tmp_path)
    tiny = {"seconds_per_forecast": {f"{m}-L{L}": 0.01 for m in ("mini", "small") for L in (24, 48)},
            "timestral_seconds_per_forecast": 0.0, "cap_hours": 72, "pause_factor": 1.5, "min_stage_allowance_s": 100}
    spec = synthetic_spec(tmp_path, budget=tiny)
    clock = FakeClock(step=10.0)  # each forecast "takes" 10 s
    with pytest.raises(ke.BudgetPause, match="stage development"):
        experiment(tmp_path, spec, root, clock=clock).develop()
    state = json.loads((tmp_path / "out" / "budget.json").read_text())
    assert state["stages"]["development"]["paused"] is True
    with pytest.raises(ke.BudgetPause):  # still paused on restart
        experiment(tmp_path, spec, root, clock=FakeClock(10.0)).develop()
    assert ke.main(["authorize-budget", "--spec", str(spec), "--output-dir", str(tmp_path / "out"), "--stage",
                    "development", "--extra-hours", "1", "--by", "coordinator", "--reason", "test"]) == 0
    selection = experiment(tmp_path, spec, root, clock=FakeClock(10.0)).develop()
    assert selection["status"] == "SELECTED"
    state = json.loads((tmp_path / "out" / "budget.json").read_text())
    assert state["authorizations"][0]["by"] == "coordinator" and state["stages"]["development"]["paused"] is False


def test_total_cap_pauses_the_run(tmp_path):
    root = make_repo(tmp_path)
    budget = {"seconds_per_forecast": {f"{m}-L{L}": 1000.0 for m in ("mini", "small") for L in (24, 48)},
              "timestral_seconds_per_forecast": 0.0, "cap_hours": 0.01, "pause_factor": 1.5, "min_stage_allowance_s": 0}
    spec = synthetic_spec(tmp_path, budget=budget)
    with pytest.raises(ke.BudgetPause, match="cap"):
        experiment(tmp_path, spec, root, clock=FakeClock(10.0)).develop()


def test_rerunning_develop_after_selection_does_not_recompute(tmp_path):
    root = make_repo(tmp_path)
    spec = synthetic_spec(tmp_path)
    experiment(tmp_path, spec, root).develop()
    factory = FakeFactory(rc_of(spec))
    experiment(tmp_path, spec, root, factory=factory).develop()
    assert factory.forecasts == 0
