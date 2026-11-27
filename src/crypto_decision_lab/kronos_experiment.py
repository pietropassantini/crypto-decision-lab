"""E06 CP-E06.4: runner of the preregistered Kronos zero-shot experiment.

Phases (``python -m crypto_decision_lab.kronos_experiment develop|evaluate|status --spec ...``):

``develop``
    spec must be PREREGISTERED (checked before any data is read); ``preregistration.json``
    pins the spec sha256 (LF) and the runner commit; ``populations.json`` fixes the
    data-valid cutoffs of every window from timestamps and anomalies only; random walk and
    the 12 Kronos candidates are forecast on DEVELOPMENT cutoffs only; then targets are
    joined, the preregistered selection rule is applied and ``selection.json`` is written
    once.  It must be copied to ``reports/e06/selection.json`` and committed.
``evaluate``
    refuses unless ``selection.json`` exists, matches the spec digest and is committed in
    Git unchanged.  For validation and confirmation: the primary providers (selected
    configuration and random walk) run first and the primary population is frozen in
    ``primary_population.json`` before any secondary provider runs; then the secondary
    providers; then targets are joined and ``metrics.json``, ``statistical_tests.json``,
    ``calibration.json``, ``predictions.parquet``, ``report.json`` and ``manifest.json``
    are written.

Every forecast is a write-once record (``forecast_provider.result_to_record``) with its
samples in a sidecar ``.npy`` verified by digest.  Re-running a phase verifies and reuses
existing records (resume after interruption); a corrupted record stops the run and is
never overwritten.  Failures are write-once records with their cause; nothing is retried
with another seed or imputed.  Providers come from a factory so that synthetic tests can
exercise the full protocol without torch, Kronos or real data.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Iterable

import numpy as np
import pandas as pd

from . import forecast_metrics as fm
from .forecast_provider import (
    ForecastContractError,
    ForecastRequest,
    ResearchMarket,
    canonical_json,
    load_research_market,
    prepare_context,
    result_from_record,
    result_to_record,
    sha256_array,
    sha256_json,
)
from .forward_isolation import guard_research_output

SPEC_SCHEMA = "cdl.e06.experiment.v1"
EXPERIMENT_ID = "E06-kronos-zero-shot-v1"
REPORT_SCHEMA = "cdl.e06.report.v1"
WINDOWS = ("development", "validation", "confirmation")
EVAL_WINDOWS = ("validation", "confirmation")
HOUR_NS = 3_600_000_000_000
DEFAULT_OUTPUT = Path("data/experiments/E06-kronos-zero-shot-v1")
COMMITTED_SELECTION = Path("reports/e06/selection.json")


class ExperimentGuardError(RuntimeError):
    """The protocol forbids this action (status, digest, order of phases, integrity)."""


# =========================================================================== spec

def spec_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def load_spec(path: str | Path, *, require_preregistered: bool = True) -> tuple[dict, str]:
    """Read the spec; refuse anything but PREREGISTERED before any data is touched."""
    spec = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if spec.get("schema_version") != SPEC_SCHEMA:
        raise ExperimentGuardError(f"unsupported spec schema {spec.get('schema_version')!r}")
    if require_preregistered and spec.get("status") != "PREREGISTERED":
        raise ExperimentGuardError(f"spec status is {spec.get('status')!r}: only a PREREGISTERED spec can run")
    if "run_config" not in spec:
        raise ExperimentGuardError("spec has no run_config")
    return spec, spec_sha256(path)


@dataclass(frozen=True)
class Window:
    name: str
    start: pd.Timestamp
    end: pd.Timestamp


@dataclass(frozen=True)
class RunConfig:
    raw: dict
    windows: tuple[Window, ...]

    def __getitem__(self, key):
        return self.raw[key]

    @property
    def kronos(self) -> dict:
        return self.raw["kronos"]

    def window(self, name: str) -> Window:
        return next(w for w in self.windows if w.name == name)

    def candidates(self) -> list[tuple[str, int]]:
        return [(m, int(L)) for m in self.kronos["models"] for L in self.kronos["lookbacks"]]


def run_config(spec: dict) -> RunConfig:
    rc = spec["run_config"]
    approved = spec["inputs"]["windows"]["approved"]
    if tuple(approved) != WINDOWS:
        raise ExperimentGuardError(f"windows must be exactly {WINDOWS}")
    wins = tuple(Window(n, pd.Timestamp(approved[n]["start"], tz="UTC"), pd.Timestamp(approved[n]["end"], tz="UTC"))
                 for n in WINDOWS)
    if any(w.start >= w.end for w in wins) or any(a.end > b.start for a, b in zip(wins, wins[1:])):
        raise ExperimentGuardError("windows must be non-empty, ordered and non-overlapping")
    levels = [float(q) for q in rc["quantile_levels"]]
    if 0.5 not in levels or rc["primary_horizon"] not in rc["horizons"] or max(rc["horizons"]) > rc["forecast_steps"]:
        raise ExperimentGuardError("run_config: quantiles need 0.5 and horizons must fit forecast_steps")
    lookbacks = list(rc["kronos"]["lookbacks"]) + [rc["baselines"]["lookback"], rc["timestral"]["lookback"]]
    if max(lookbacks) > rc["max_lookback"]:
        raise ExperimentGuardError("a lookback exceeds max_lookback")
    return RunConfig(rc, wins)


# =========================================================================== small IO helpers

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_new(path: Path, payload: Any) -> None:
    """Write a new file atomically; refuse to overwrite."""
    if path.exists():
        raise ExperimentGuardError(f"refusing to overwrite {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _sealed(payload: dict) -> dict:
    body = {k: v for k, v in payload.items() if k != "sha256"}
    return {**body, "sha256": sha256_json(body)}


def _check_sealed(payload: dict, what: str) -> dict:
    body = {k: v for k, v in payload.items() if k != "sha256"}
    if sha256_json(body) != payload.get("sha256"):
        raise ExperimentGuardError(f"{what}: sha256 mismatch (file altered)")
    return payload


def git_head(repo_root: Path) -> str | None:
    try:
        return subprocess.run(["git", "-C", str(repo_root), "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def assert_committed_unchanged(repo_root: Path, relpath: Path, expected: dict) -> str:
    """``relpath`` must be tracked, without local changes, and equal (as JSON) to ``expected``."""
    root, rel = str(repo_root), relpath.as_posix()
    try:
        subprocess.run(["git", "-C", root, "ls-files", "--error-unmatch", rel], check=True, capture_output=True)
        dirty = subprocess.run(["git", "-C", root, "status", "--porcelain", "--", rel], check=True,
                               capture_output=True, text=True).stdout.strip()
        committed = subprocess.run(["git", "-C", root, "show", f"HEAD:{rel}"], check=True, capture_output=True,
                                   text=True).stdout
        commit = subprocess.run(["git", "-C", root, "log", "-1", "--format=%H", "--", rel], check=True,
                                capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ExperimentGuardError(f"{rel} is not committed in Git: commit selection.json before evaluate") from exc
    if dirty:
        raise ExperimentGuardError(f"{rel} has local changes: {dirty}")
    if json.loads(committed) != expected:
        raise ExperimentGuardError(f"{rel} committed content differs from the run's selection.json")
    return commit


# =========================================================================== populations

def data_valid_cutoffs(frame_index: pd.DatetimeIndex, excluded: Iterable[pd.Timestamp], window: Window, *,
                       max_lookback: int, steps: int, hour: int = 0, spacing_hours: int = 24) -> list[pd.Timestamp]:
    """Cutoffs of ``window`` whose context, targets and exit bar are real and normal.

    Membership (embargo): ``start <= T`` and ``T + steps h <= end``.  Uses timestamps only.
    """
    present = set(frame_index.asi8.tolist())
    bad = {pd.Timestamp(t).value for t in excluded}
    first = window.start.normalize() + pd.Timedelta(hours=hour)
    if first < window.start:
        first += pd.Timedelta(hours=spacing_hours)
    out = []
    t = first
    while t + pd.Timedelta(hours=steps) <= window.end:
        needed = range(t.value - max_lookback * HOUR_NS, t.value + (steps + 1) * HOUR_NS, HOUR_NS)
        if all(v in present and v not in bad for v in needed):
            out.append(t)
        t += pd.Timedelta(hours=spacing_hours)
    return out


def seed_for(cutoff: pd.Timestamp) -> int:
    """Approved seed rule: hours since the Unix epoch of the cutoff."""
    return int(pd.Timestamp(cutoff).value // HOUR_NS)


def _cutoff_key(cutoff: pd.Timestamp) -> str:
    return pd.Timestamp(cutoff).strftime("%Y%m%dT%H")


# =========================================================================== configurations and providers

@dataclass(frozen=True)
class Config:
    config_id: str
    kind: str              # kronos | random_walk | momentum | empirical_returns | timestral
    lookback: int
    model: str | None = None
    input_mode: str | None = None


def kronos_config(model: str, lookback: int, mode: str) -> Config:
    return Config(f"kronos-{model}-L{lookback}-{mode}", "kronos", int(lookback), model, mode)


def baseline_configs(rc: RunConfig) -> dict[str, Config]:
    L = int(rc["baselines"]["lookback"])
    return {"random_walk": Config("random_walk", "random_walk", L),
            "momentum": Config(f"momentum-{rc['baselines']['momentum_window']}", "momentum", L),
            "empirical_returns": Config(f"empirical_returns-L{L}", "empirical_returns", L),
            "timestral": Config(f"timestral-L{rc['timestral']['lookback']}", "timestral", int(rc["timestral"]["lookback"]))}


class ProviderFactory:
    """Builds providers lazily; one Kronos model loaded at a time (released between models)."""

    def __init__(self, rc: RunConfig, *, repo_root: Path):
        self.rc, self.repo_root = rc, repo_root
        self._loaded_key, self._loaded = None, None
        self._timestral: dict[str, Any] = {}

    def _kronos_loaded(self, model: str):
        if self._loaded_key != model:
            self.release()
            from . import kronos_runtime as kr

            k = self.rc.kronos
            if str(k["device"]).startswith("cuda"):
                import torch

                torch.cuda.set_per_process_memory_fraction(float(k["per_process_memory_fraction"]))
            self._loaded = kr.load_kronos(model, device=k["device"], kronos_root=self.repo_root / kr.DEFAULT_KRONOS_ROOT)
            self._loaded_key = model
        return self._loaded

    def release(self) -> None:
        if self._loaded is not None:
            self._loaded, self._loaded_key = None, None
            try:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except ImportError:
                pass

    def provider(self, config: Config):
        from .forecast_baselines import EmpiricalReturnProvider, MomentumProvider, RandomWalkProvider

        b = self.rc["baselines"]
        if config.kind == "random_walk":
            return RandomWalkProvider()
        if config.kind == "momentum":
            return MomentumProvider(int(b["momentum_window"]))
        if config.kind == "empirical_returns":
            return EmpiricalReturnProvider(int(b["empirical_min_observations"]))
        if config.kind == "kronos":
            from .kronos_provider import KronosForecastProvider

            k = self.rc.kronos
            return KronosForecastProvider(config.model, loaded=self._kronos_loaded(config.model), device=k["device"],
                                          sample_count=int(k["sample_count"]), temperature=float(k["T"]),
                                          top_k=int(k["top_k"]), top_p=float(k["top_p"]), input_mode=config.input_mode,
                                          amount_policy=k["amount_policy"])
        raise ExperimentGuardError(f"no provider for {config.kind}")

    def timestral_archive(self):
        if "archive" not in self._timestral:
            from .timestral_provider import TimestralArchiveProvider

            self._timestral["archive"] = TimestralArchiveProvider(self.repo_root / self.rc["timestral"]["archive"])
        return self._timestral["archive"]

    def timestral_live(self):
        if "live" not in self._timestral:
            from .timestral_provider import TimestralLiveProvider

            self._timestral["live"] = TimestralLiveProvider(device=self.rc["timestral"]["device"])
        return self._timestral["live"]


# =========================================================================== record store

class RecordStore:
    """Write-once forecast and failure records: ``<root>/<scope>/<config_id>/<cutoff>.json`` (+ ``.npy``)."""

    def __init__(self, root: Path):
        self.root = root

    def _paths(self, scope: str, config_id: str, cutoff: pd.Timestamp) -> tuple[Path, Path]:
        base = self.root / scope / config_id / _cutoff_key(cutoff)
        return base.with_suffix(".json"), base.with_suffix(".npy")

    def get(self, scope: str, config_id: str, cutoff: pd.Timestamp) -> dict | None:
        """Verified record or None; a corrupted record raises (never overwritten)."""
        rec_path, npy = self._paths(scope, config_id, cutoff)
        if not rec_path.exists():
            # The JSON record is the commit marker: samples without it are an interrupted write, not a
            # forecast. They are removed and regenerated (same seed, bit-identical on the same device).
            for leftover in (npy, npy.with_name(npy.stem + ".tmp.npy"), rec_path.with_suffix(".json.tmp")):
                if leftover.exists():
                    leftover.unlink()
            return None
        try:
            record = _read_json(rec_path)
        except json.JSONDecodeError as exc:
            raise ExperimentGuardError(f"corrupted record {rec_path}") from exc
        if record.get("status") == "FAILED":
            return _check_sealed(record, str(rec_path))
        samples = None
        if record.get("samples_sha256") is not None:
            if not npy.exists():
                raise ExperimentGuardError(f"record {rec_path} references missing samples {npy}")
            samples = np.load(npy, allow_pickle=False)
        try:
            from .forecast_provider import verify_record

            verify_record(record, samples=samples)
        except ForecastContractError as exc:
            raise ExperimentGuardError(f"corrupted record {rec_path}: {exc}") from exc
        return record

    def load_result(self, scope: str, config_id: str, cutoff: pd.Timestamp):
        rec_path, npy = self._paths(scope, config_id, cutoff)
        record = self.get(scope, config_id, cutoff)
        if record is None or record.get("status") == "FAILED":
            return None
        samples = np.load(npy, allow_pickle=False) if record.get("samples_sha256") else None
        return result_from_record(record, samples=samples)

    def put_result(self, scope: str, config_id: str, cutoff: pd.Timestamp, result) -> dict:
        rec_path, npy = self._paths(scope, config_id, cutoff)
        if rec_path.exists() or npy.exists():
            raise ExperimentGuardError(f"refusing to overwrite {rec_path}")
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        record = result_to_record(result)
        if result.samples is not None:
            tmp = npy.with_name(npy.stem + ".tmp.npy")
            np.save(tmp, np.asarray(result.samples, dtype=np.float64), allow_pickle=False)
            os.replace(tmp, npy)
        _write_json_new(rec_path, record)
        return record

    def put_failure(self, scope: str, config_id: str, cutoff: pd.Timestamp, cause: str, detail: str) -> dict:
        rec_path, _ = self._paths(scope, config_id, cutoff)
        record = _sealed({"status": "FAILED", "config_id": config_id, "cutoff": pd.Timestamp(cutoff).isoformat(),
                          "cause": cause, "detail": detail[:2000], "written_at_utc": _now()})
        _write_json_new(rec_path, record)
        return record


def _is_oom(exc: BaseException) -> bool:
    return "out of memory" in str(exc).lower() or type(exc).__name__ == "OutOfMemoryError"


def run_forecasts(store: RecordStore, scope: str, config: Config, provider_fn: Callable[[], Any],
                  market: ResearchMarket, cutoffs: list[pd.Timestamp], rc: RunConfig, symbol: str,
                  log: Callable[[dict], None]) -> dict:
    """Forecast every cutoff not yet recorded; returns counts.  Unexpected exceptions stop the run."""
    done = reused = failed = 0
    provider = None
    for cutoff in cutoffs:
        if store.get(scope, config.config_id, cutoff) is not None:
            reused += 1
            continue
        if provider is None:
            provider = provider_fn()
        req = ForecastRequest(symbol=symbol, cutoff=cutoff, lookback=config.lookback, horizon=int(rc["forecast_steps"]),
                              seed=seed_for(cutoff), quantile_levels=tuple(rc["quantile_levels"]))
        attempt = 0
        while True:
            try:
                ctx = prepare_context(market.frame, req, excluded=market.excluded)
                result = provider.forecast(ctx)
                store.put_result(scope, config.config_id, cutoff, result)
                done += 1
                break
            except ForecastContractError as exc:
                store.put_failure(scope, config.config_id, cutoff, "contract_error", repr(exc))
                failed += 1
                break
            except RuntimeError as exc:
                if not _is_oom(exc):
                    raise
                attempt += 1
                try:
                    import torch

                    torch.cuda.empty_cache()
                except ImportError:
                    pass
                if attempt > 1:
                    store.put_failure(scope, config.config_id, cutoff, "cuda_oom", repr(exc))
                    failed += 1
                    break
    summary = {"scope": scope, "config_id": config.config_id, "new": done, "reused": reused, "failed_new": failed}
    log({"event": "forecasts", **summary})
    return summary


# =========================================================================== targets and scoring

def targets(frame: pd.DataFrame, cutoff: pd.Timestamp, steps: int) -> dict:
    """Anchor, target closes (steps 1..H) and tradable returns. Called only after forecasting."""
    idx = pd.date_range(cutoff - pd.Timedelta(hours=1), periods=steps + 2, freq="h")
    rows = frame.reindex(idx)
    if rows[["open", "close"]].isna().any().any():
        raise ExperimentGuardError(f"target bars missing at cutoff {cutoff} (cutoff should not be data_valid)")
    anchor = float(rows["close"].iloc[0])
    closes = rows["close"].iloc[1:steps + 1].to_numpy(dtype=np.float64)
    opens = rows["open"].iloc[1:].to_numpy(dtype=np.float64)  # open(T) .. open(T+steps h)
    return {"anchor": anchor, "close": closes, "r_anchor": closes / anchor - 1.0,
            "r_trade": opens[1:] / opens[0] - 1.0}


@dataclass
class Scored:
    cutoffs: list[pd.Timestamp]
    point_return: dict[int, np.ndarray]            # horizon -> forecast return vs anchor
    actual_return: dict[int, np.ndarray]
    trade_return: dict[int, np.ndarray]
    quantile_return: dict[int, np.ndarray] | None  # horizon -> [N, Q]
    levels: tuple[float, ...]
    samples_return: dict[int, np.ndarray] | None = None  # horizon -> [N, S]
    diagnostics: list[dict] = field(default_factory=list)

    def errors(self, h: int) -> np.ndarray:
        return self.point_return[h] - self.actual_return[h]


def score(store: RecordStore, scope: str, config: Config, cutoffs: list[pd.Timestamp], frame: pd.DataFrame,
          rc: RunConfig, *, with_samples: bool = False) -> Scored:
    """Join targets to the stored forecasts of ``cutoffs`` (all must be valid forecasts)."""
    H = rc["horizons"]
    steps = int(rc["forecast_steps"])
    pts = {h: [] for h in H}
    act = {h: [] for h in H}
    trd = {h: [] for h in H}
    qs = {h: [] for h in H}
    smp = {h: [] for h in H}
    levels: tuple[float, ...] = ()
    diags = []
    for cutoff in cutoffs:
        res = store.load_result(scope, config.config_id, cutoff)
        if res is None:
            raise ExperimentGuardError(f"{config.config_id}: no valid forecast at {cutoff} in the scored population")
        tg = targets(frame, cutoff, steps)
        if not np.isclose(tg["anchor"], res.anchor_price, rtol=0, atol=1e-9 * tg["anchor"]):
            raise ExperimentGuardError(f"{config.config_id}: anchor mismatch at {cutoff}")
        if res.quantiles is not None and 0.5 in res.quantile_levels:
            point = res.quantiles[list(res.quantile_levels).index(0.5)]  # median vs median
        else:
            point = res.point
        levels = tuple(res.quantile_levels)
        for h in H:
            pts[h].append(point[h - 1] / res.anchor_price - 1.0)
            act[h].append(tg["r_anchor"][h - 1])
            trd[h].append(tg["r_trade"][h - 1])
            if res.quantiles is not None:
                qs[h].append(res.quantiles[:, h - 1] / res.anchor_price - 1.0)
            if with_samples and res.samples is not None:
                smp[h].append(res.sample_close()[:, h - 1] / res.anchor_price - 1.0)
        diags.append({"cutoff": cutoff.isoformat(), **{k: v for k, v in res.diagnostics.items()
                                                      if isinstance(v, (int, float, str, bool))}})
    has_q = all(len(qs[h]) == len(cutoffs) for h in H) and len(cutoffs) > 0
    has_s = with_samples and all(len(smp[h]) == len(cutoffs) for h in H) and len(cutoffs) > 0
    return Scored(list(cutoffs), {h: np.asarray(pts[h]) for h in H}, {h: np.asarray(act[h]) for h in H},
                  {h: np.asarray(trd[h]) for h in H}, {h: np.asarray(qs[h]) for h in H} if has_q else None,
                  levels, {h: np.asarray(smp[h]) for h in H} if has_s else None, diags)


def valid_cutoffs_of(store: RecordStore, scope: str, config: Config, cutoffs: list[pd.Timestamp]) -> tuple[list, list]:
    ok, failed = [], []
    for c in cutoffs:
        rec = store.get(scope, config.config_id, c)
        if rec is None:
            raise ExperimentGuardError(f"{config.config_id}: forecast missing at {c} (phase not complete)")
        (failed if rec.get("status") == "FAILED" else ok).append(c)
    return ok, failed


# =========================================================================== selection and outcome rules

def select_configuration(skills: dict[str, float | None], meta: dict[str, tuple[str, int]], *, tolerance: float,
                         model_order: list[str]) -> tuple[str, dict]:
    """Preregistered rule: tied set = skill >= best - tolerance; smallest model, then shortest lookback.

    Order-independent: the result depends only on the (skill, model, lookback) values.
    """
    defined = {c: s for c, s in skills.items() if s is not None}
    if not defined:
        raise ExperimentGuardError("no eligible candidate with a defined development skill")
    best = max(defined.values())
    tied = sorted((c for c, s in defined.items() if s >= best - tolerance),
                  key=lambda c: (model_order.index(meta[c][0]), meta[c][1], c))
    return tied[0], {"best_skill": best, "tied_set": tied, "tolerance": tolerance}


def window_primary(errors_model: np.ndarray, errors_rw: np.ndarray, rc: RunConfig) -> dict:
    acc, boot = rc["acceptance"], rc["bootstrap"]
    n = int(errors_model.size)
    out: dict[str, Any] = {"n": n}
    try:
        out["skill"] = fm.mae_skill(errors_model, errors_rw)
        dm = fm.diebold_mariano(np.abs(errors_rw), np.abs(errors_model), alternative="greater",
                                min_n=int(acc["min_test_observations"]))
        out["dm"] = dm.to_dict()
        out["bounds"] = fm.bootstrap_skill_bounds(errors_model, errors_rw, mean_block=float(boot["mean_block"]),
                                                  reps=int(boot["reps"]), seed=int(boot["seed"]),
                                                  level=float(boot["level_one_sided"]))
        out["mae_model"], out["mae_rw"] = fm.mae(errors_model), fm.mae(errors_rw)
    except fm.InsufficientSample as exc:
        out.update({"skill": None, "dm": None, "bounds": None, "status": f"INSUFFICIENT: {exc}"})
    return out


def decide_outcome(val: dict, conf: dict, rc: RunConfig, *, integrity: list[str]) -> tuple[str, str]:
    acc = rc["acceptance"]
    delta, alpha, minimum = float(acc["delta"]), float(acc["alpha"]), acc["minimum_sample"]
    if integrity:
        return "INVALID", "; ".join(integrity)
    if val["n"] < minimum["validation"] or conf["n"] < minimum["confirmation"]:
        return "INCONCLUSIVE", "a window is below its minimum sample"
    if val.get("skill") is None or conf.get("skill") is None:
        return "INCONCLUSIVE", "skill undefined in a window (zero reference MAE or insufficient sample)"
    v_pass = val["dm"]["p_value"] < alpha and val["skill"] >= delta
    c_pass = conf["dm"]["p_value"] < alpha and conf["skill"] > 0
    if v_pass and c_pass:
        return "CANDIDATE", "validation and confirmation passed"
    if v_pass:
        return "INCONCLUSIVE", "validation passed, confirmation not passed"
    upper = (val.get("bounds") or {}).get("upper")
    if upper is not None and upper < delta:
        return "REJECTED", f"validation not passed and its one-sided 95% upper bound {upper:.4f} < delta {delta}"
    return "INCONCLUSIVE", "validation not passed but a practically relevant improvement is not excluded"


# =========================================================================== the experiment

class Experiment:
    def __init__(self, spec_path: str | Path, *, repo_root: str | Path = ".", output_dir: str | Path | None = None,
                 market_loader: Callable[[str], ResearchMarket] | None = None,
                 factory: Any = None, committed_selection: Path = COMMITTED_SELECTION) -> None:
        self.repo_root = Path(repo_root).resolve()
        # Guard 1: status, before anything else (no data read, no directory created).
        self.spec, self.spec_sha = load_spec(spec_path, require_preregistered=True)
        self.spec_path = Path(spec_path)
        self.rc = run_config(self.spec)
        out = Path(output_dir) if output_dir is not None else self.repo_root / DEFAULT_OUTPUT
        self.out = guard_research_output(out, purpose="E06 output")
        self.store = RecordStore(self.out / "forecasts")
        self._loader = market_loader or (lambda ds: load_research_market(ds, repo_root=self.repo_root,
                                                                          include_amount=True))
        self.factory = factory if factory is not None else ProviderFactory(self.rc, repo_root=self.repo_root)
        self.committed_selection = committed_selection
        self._markets: dict[str, ResearchMarket] = {}

    # ------------------------------------------------------------------ infrastructure
    def log(self, event: dict) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        with (self.out / "run-log.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(canonical_json({"at": _now(), **event}) + "\n")

    def market(self, dataset_id: str) -> ResearchMarket:
        if dataset_id not in self._markets:
            m = self._loader(dataset_id)
            expected = {self.rc["dataset_id"]: self.rc["source_manifest_sha256"],
                        self.rc["replication_dataset_id"]: self.rc["replication_source_manifest_sha256"]}.get(dataset_id)
            if expected is None or m.provenance.get("source_manifest_sha256") != expected:
                raise ExperimentGuardError(f"{dataset_id}: manifest {m.provenance.get('source_manifest_sha256')} "
                                           f"differs from the preregistered {expected}")
            if "amount" not in m.frame.columns:
                raise ExperimentGuardError(f"{dataset_id}: real amount required (D7)")
            self._markets[dataset_id] = m
        return self._markets[dataset_id]

    def preregistration(self) -> dict:
        path = self.out / "preregistration.json"
        if path.exists():
            pre = _check_sealed(_read_json(path), str(path))
            if pre["spec_sha256"] != self.spec_sha:
                raise ExperimentGuardError(f"spec sha256 {self.spec_sha} differs from the preregistered "
                                           f"{pre['spec_sha256']}: the spec changed after the run started")
            return pre
        pre = _sealed({"schema_version": REPORT_SCHEMA, "experiment_id": self.spec.get("experiment_id"),
                       "spec_path": self.spec_path.as_posix(), "spec_sha256": self.spec_sha,
                       "runner_commit": git_head(self.repo_root), "created_utc": _now(),
                       "python": sys.version.split()[0]})
        _write_json_new(path, pre)
        self.log({"event": "preregistration", "spec_sha256": self.spec_sha})
        return pre

    def populations(self) -> dict:
        path = self.out / "populations.json"
        if path.exists():
            pop = _check_sealed(_read_json(path), str(path))
            if pop["spec_sha256"] != self.spec_sha:
                raise ExperimentGuardError("populations.json belongs to a different spec")
            return pop
        body = {"spec_sha256": self.spec_sha, "rule": "inputs.temporal_contract.validity (timestamps and anomalies only)",
                "datasets": {}}
        for ds in (self.rc["dataset_id"], self.rc["replication_dataset_id"]):
            m = self.market(ds)
            body["datasets"][ds] = {w.name: [c.isoformat() for c in data_valid_cutoffs(
                m.frame.index, m.excluded, w, max_lookback=int(self.rc["max_lookback"]),
                steps=int(self.rc["forecast_steps"]), hour=int(self.rc["cutoff_hour_utc"]),
                spacing_hours=int(self.rc["cutoff_spacing_hours"]))] for w in self.rc.windows}
        pop = _sealed(body)
        _write_json_new(path, pop)
        self.log({"event": "populations", "sha256": pop["sha256"],
                  "counts": {ds: {w: len(v) for w, v in d.items()} for ds, d in body["datasets"].items()}})
        return pop

    def cutoffs(self, dataset_id: str, window: str) -> list[pd.Timestamp]:
        return [pd.Timestamp(c) for c in self.populations()["datasets"][dataset_id][window]]

    def _run(self, scope: str, config: Config, dataset_id: str, window: str) -> dict:
        symbol = self.rc["symbols"][dataset_id]
        if config.kind == "timestral":
            return self._run_timestral(scope, config, dataset_id, window)
        return run_forecasts(self.store, scope, config, lambda: self.factory.provider(config), self.market(dataset_id),
                             self.cutoffs(dataset_id, window), self.rc, symbol, self.log)

    # ------------------------------------------------------------------ develop
    def develop(self) -> dict:
        self.preregistration()
        sel_path = self.out / "selection.json"
        if sel_path.exists():
            return _check_sealed(_read_json(sel_path), str(sel_path))
        ds = self.rc["dataset_id"]
        self.populations()
        scope = f"{ds}/development"
        base = baseline_configs(self.rc)
        rw = base["random_walk"]
        self._run(scope, rw, ds, "development")
        candidates = [kronos_config(m, L, self.rc.kronos["primary_input_mode"]) for m, L in self.rc.candidates()]
        for cfg in candidates:  # grouped by model: each model is loaded once
            self._run(scope, cfg, ds, "development")
        self.factory_release()
        cutoffs = self.cutoffs(ds, "development")
        max_fail = int(np.floor(self.rc["acceptance"]["failure_rate_max"] * len(cutoffs)))
        rw_ok, rw_failed = valid_cutoffs_of(self.store, scope, rw, cutoffs)
        eligible, failures = [], {}
        common = set(rw_ok)
        for cfg in candidates:
            ok, failed = valid_cutoffs_of(self.store, scope, cfg, cutoffs)
            failures[cfg.config_id] = [c.isoformat() for c in failed]
            if len(failed) <= max_fail:
                eligible.append(cfg)
                common &= set(ok)
        if not eligible:
            raise ExperimentGuardError("INVALID: no eligible candidate on development")
        population = sorted(common)
        minimum = int(self.rc["acceptance"]["minimum_sample"]["development"])
        h = int(self.rc["primary_horizon"])
        frame = self.market(ds).frame
        rw_scored = score(self.store, scope, rw, population, frame, self.rc)
        skills, meta, table = {}, {}, {}
        for cfg in eligible:
            sc = score(self.store, scope, cfg, population, frame, self.rc)
            skills[cfg.config_id] = fm.mae_skill(sc.errors(h), rw_scored.errors(h)) if population else None
            meta[cfg.config_id] = (cfg.model, cfg.lookback)
            table[cfg.config_id] = {"skill": skills[cfg.config_id], "mae": fm.mae(sc.errors(h)) if population else None,
                                    "failures": len(failures[cfg.config_id])}
        status, chosen, tie = "SELECTED", None, None
        if len(population) < minimum:
            status = "INCONCLUSIVE_DEVELOPMENT_SAMPLE"
        else:
            chosen, tie = select_configuration(skills, meta, tolerance=float(self.rc["selection"]["tie_tolerance"]),
                                               model_order=list(self.rc["selection"]["model_order"]))
        mde = None
        if chosen is not None:
            sc = score(self.store, scope, next(c for c in eligible if c.config_id == chosen), population, frame, self.rc)
            d = np.abs(rw_scored.errors(h)) - np.abs(sc.errors(h))
            mae_rw = fm.mae(rw_scored.errors(h))
            p = self.rc["power"]
            mde = {w: fm.minimum_detectable_skill(d, mae_rw, len(self.cutoffs(ds, w)), alpha=float(p["alpha"]),
                                                  power=float(p["power"])) for w in EVAL_WINDOWS}
        selection = _sealed({
            "schema_version": REPORT_SCHEMA, "spec_sha256": self.spec_sha, "status": status,
            "selected": None if chosen is None else {"config_id": chosen, "model": meta[chosen][0],
                                                     "lookback": meta[chosen][1],
                                                     "input_mode": self.rc.kronos["primary_input_mode"]},
            "rule": self.spec["selection"]["rule"], "tie": tie, "primary_horizon": h,
            "development_population": {"n": len(population), "data_valid": len(cutoffs),
                                       "random_walk_failures": len(rw_failed)},
            "candidates": table, "ineligible": sorted(c.config_id for c in candidates if c not in eligible),
            "minimum_detectable_skill": mde, "created_utc": _now(),
            "next": f"copy to {self.committed_selection.as_posix()} and commit before evaluate"})
        _write_json_new(sel_path, selection)
        self.log({"event": "selection", "status": status, "selected": chosen})
        return selection

    def factory_release(self) -> None:
        if hasattr(self.factory, "release"):
            self.factory.release()

    # ------------------------------------------------------------------ timestral
    def timestral_check(self) -> dict:
        path = self.out / "timestral_check.json"
        if path.exists():
            return _check_sealed(_read_json(path), str(path))
        t = self.rc["timestral"]
        archive = self.factory.timestral_archive()
        live = self.factory.timestral_live()
        ds = self.rc["dataset_id"]
        market = self.market(ds)
        pinned = [c for c in archive.cutoffs() if c.year == int(t["check_year"])]
        chosen = [pinned[int(i)] for i in np.linspace(0, len(pinned) - 1, int(t["check_windows"]))] if pinned else []
        rows, ok = [], True
        for c in chosen:
            req = ForecastRequest(symbol=self.rc["symbols"][ds], cutoff=c, lookback=int(t["lookback"]),
                                  horizon=int(self.rc["forecast_steps"]))
            ctx = prepare_context(market.frame, req, excluded=market.excluded)
            try:
                a = archive.forecast(ctx)
            except ForecastContractError:
                continue  # unpinned or unavailable archive window: not a check window
            b = live.forecast(ctx)
            diff = float(np.max(np.abs(b.quantiles - a.quantiles) / np.abs(a.quantiles)))
            rows.append({"cutoff": c.isoformat(), "max_rel_diff": diff})
            ok &= diff <= float(t["check_rtol"])
        ok &= len(rows) == int(t["check_windows"])
        check = _sealed({"spec_sha256": self.spec_sha, "windows": rows, "rtol": t["check_rtol"],
                         "mode": "archive_plus_recompute" if ok else "live_all", "created_utc": _now()})
        _write_json_new(path, check)
        self.log({"event": "timestral_check", "mode": check["mode"]})
        return check

    def _run_timestral(self, scope: str, config: Config, dataset_id: str, window: str) -> dict:
        mode = self.timestral_check()["mode"]
        archive, live = self.factory.timestral_archive(), self.factory.timestral_live()

        class Combined:
            def forecast(_self, ctx):
                if mode == "archive_plus_recompute":
                    try:
                        return archive.forecast(ctx)
                    except ForecastContractError as exc:
                        if "not the pinned" not in str(exc) and "no archived" not in str(exc):
                            raise
                return live.forecast(ctx)  # D8: recomputed at the pinned revision, separate E06 artifact

        return run_forecasts(self.store, scope, config, lambda: Combined(), self.market(dataset_id),
                             self.cutoffs(dataset_id, window), self.rc, self.rc["symbols"][dataset_id], self.log)

    # ------------------------------------------------------------------ evaluate
    def evaluate(self) -> dict:
        self.preregistration()
        sel_path = self.out / "selection.json"
        if not sel_path.exists():
            raise ExperimentGuardError("evaluate requires selection.json from develop")
        selection = _check_sealed(_read_json(sel_path), str(sel_path))
        if selection["spec_sha256"] != self.spec_sha:
            raise ExperimentGuardError("selection.json belongs to a different spec")
        commit = assert_committed_unchanged(self.repo_root, self.committed_selection, selection)
        report_path = self.out / "report.json"
        if report_path.exists():
            return _check_sealed(_read_json(report_path), str(report_path))
        if selection["status"] != "SELECTED":
            report = self._write_report({"outcome": "INCONCLUSIVE", "reason": selection["status"]}, selection, commit)
            return report
        k = self.rc.kronos
        sel = selection["selected"]
        selected = kronos_config(sel["model"], sel["lookback"], k["primary_input_mode"])
        base = baseline_configs(self.rc)
        rw = base["random_walk"]
        ds, eth = self.rc["dataset_id"], self.rc["replication_dataset_id"]
        primary_pop: dict[str, dict] = {}
        # 1. primary providers, then freeze the primary population (before any secondary provider)
        for w in EVAL_WINDOWS:
            scope = f"{ds}/{w}"
            self._run(scope, selected, ds, w)
            self._run(scope, rw, ds, w)
            primary_pop[w] = self._freeze_primary(scope, w, selected, rw, self.cutoffs(ds, w))
        # 2. secondary providers
        secondary = [kronos_config(sel["model"], sel["lookback"], m) for m in k["secondary_input_modes"]]
        controlled = [kronos_config(m, int(k["controlled_lookback"]), k["primary_input_mode"]) for m in k["models"]]
        others = [base["momentum"], base["empirical_returns"], base["timestral"]]
        order = sorted({c.config_id: c for c in secondary + controlled if c.config_id != selected.config_id}.values(),
                       key=lambda c: (k["models"].index(c.model), c.lookback, c.input_mode))
        for w in EVAL_WINDOWS:
            for cfg in order + others:
                self._run(f"{ds}/{w}", cfg, ds, w)
        self.factory_release()
        # 3. replication on ETHUSDT (primary providers only)
        eth_pop = {}
        for w in EVAL_WINDOWS:
            scope = f"{eth}/{w}"
            self._run(scope, selected, eth, w)
            self._run(scope, rw, eth, w)
            eth_pop[w] = self._freeze_primary(scope, w, selected, rw, self.cutoffs(eth, w), name="replication")
        self.factory_release()
        # 4. scoring (targets joined only now)
        results = self._score_all(selected, rw, controlled, secondary, others, primary_pop, eth_pop)
        return self._write_report(results, selection, commit)

    def _freeze_primary(self, scope: str, window: str, selected: Config, rw: Config, cutoffs: list, *,
                        name: str = "primary") -> dict:
        path = self.out / scope / f"{name}_population.json"
        if path.exists():
            return _check_sealed(_read_json(path), str(path))
        sel_ok, sel_failed = valid_cutoffs_of(self.store, scope, selected, cutoffs)
        rw_ok, rw_failed = valid_cutoffs_of(self.store, scope, rw, cutoffs)
        population = sorted(set(sel_ok) & set(rw_ok))
        pop = _sealed({"spec_sha256": self.spec_sha, "scope": scope, "window": window, "data_valid": len(cutoffs),
                       "cutoffs": [c.isoformat() for c in population],
                       "failures": {selected.config_id: [c.isoformat() for c in sel_failed],
                                    rw.config_id: [c.isoformat() for c in rw_failed]},
                       "frozen_utc": _now()})
        _write_json_new(path, pop)
        self.log({"event": f"{name}_population", "scope": scope, "n": len(population)})
        return pop

    def _score_all(self, selected, rw, controlled, secondary, others, primary_pop, eth_pop) -> dict:
        rc = self.rc
        ds, eth = rc["dataset_id"], rc["replication_dataset_id"]
        H, h0 = rc["horizons"], int(rc["primary_horizon"])
        max_rate = float(rc["acceptance"]["failure_rate_max"])
        integrity: list[str] = []
        windows: dict[str, Any] = {}
        prediction_rows: list[dict] = []
        for w in EVAL_WINDOWS:
            scope = f"{ds}/{w}"
            pop = [pd.Timestamp(c) for c in primary_pop[w]["cutoffs"]]
            fails = len(primary_pop[w]["failures"][selected.config_id])
            if fails > np.floor(max_rate * primary_pop[w]["data_valid"]):
                integrity.append(f"{w}: selected configuration failed on {fails} of {primary_pop[w]['data_valid']} cutoffs")
            frame = self.market(ds).frame
            k_sc = score(self.store, scope, selected, pop, frame, rc, with_samples=True)
            rw_sc = score(self.store, scope, rw, pop, frame, rc)
            primary = window_primary(k_sc.errors(h0), rw_sc.errors(h0), rc)
            windows[w] = {"primary": primary, "secondary": self._secondary(scope, w, pop, selected, rw, controlled,
                                                                          secondary, others, k_sc, rw_sc, frame),
                          "diagnostics": _diagnostics(k_sc, rw_sc, rc)}
            prediction_rows += _rows(w, selected, k_sc) + _rows(w, rw, rw_sc)
        outcome, reason = decide_outcome(windows["validation"]["primary"], windows["confirmation"]["primary"], rc,
                                         integrity=integrity)
        replication = {}
        for w in EVAL_WINDOWS:
            pop = [pd.Timestamp(c) for c in eth_pop[w]["cutoffs"]]
            frame = self.market(eth).frame
            k_sc = score(self.store, f"{eth}/{w}", selected, pop, frame, rc)
            rw_sc = score(self.store, f"{eth}/{w}", rw, pop, frame, rc)
            replication[w] = window_primary(k_sc.errors(h0), rw_sc.errors(h0), rc)
        conf = replication["confirmation"]
        replicated = (conf.get("skill") is not None and conf["skill"] > 0 and conf.get("dm")
                      and conf["dm"]["p_value"] < float(rc["acceptance"]["alpha"]))
        return {"outcome": outcome, "reason": reason, "windows": windows,
                "replication_ETHUSDT": {"label": "REPLICATED" if replicated else "NOT_REPLICATED", "windows": replication},
                "labels": _labels(windows, rc), "prediction_rows": prediction_rows}

    def _secondary(self, scope, window, pop, selected, rw, controlled, secondary, others, k_sc, rw_sc, frame) -> dict:
        rc = self.rc
        H, h0 = rc["horizons"], int(rc["primary_horizon"])
        max_fail = np.floor(float(rc["acceptance"]["failure_rate_max"]) * len(pop))

        def population(cfgs):
            keep, invalid = list(pop), []
            for cfg in cfgs:
                ok, failed = valid_cutoffs_of(self.store, scope, cfg, pop)
                if len(failed) > max_fail:
                    invalid.append(cfg.config_id)
                keep = [c for c in keep if c in set(ok)]
            return keep, invalid

        def dm(ref_loss, mod_loss, alternative):
            try:
                return fm.diebold_mariano(ref_loss, mod_loss, alternative=alternative,
                                          min_n=int(rc["acceptance"]["min_test_observations"])).to_dict()
            except fm.InsufficientSample as exc:
                return {"status": f"INSUFFICIENT: {exc}", "p_value": 1.0}

        fam: dict[str, dict] = {"S1": {}, "S2": {}, "S3": {}, "S4": {}}
        pops: dict[str, Any] = {}
        timestral = next(c for c in others if c.kind == "timestral")
        for ref in [rw] + others:  # S1: selected vs baselines and Timestral, all horizons except the primary cell
            keep, invalid = population([selected, ref])
            pops[f"S1:{ref.config_id}"] = {"n": len(keep), "invalid": invalid}
            if invalid:
                continue
            a = score(self.store, scope, selected, keep, frame, rc)
            b = score(self.store, scope, ref, keep, frame, rc)
            for h in H:
                if ref is rw and h == h0:
                    continue
                fam["S1"][f"{ref.config_id}@h{h}"] = {"skill": fm.mae_skill(a.errors(h), b.errors(h)),
                                                      "dm": dm(np.abs(b.errors(h)), np.abs(a.errors(h)), "greater")}
        emp = next(c for c in others if c.kind == "empirical_returns")
        keep, invalid = population([selected, emp])
        pops["S2"] = {"n": len(keep), "invalid": invalid}
        if not invalid and keep:
            a = score(self.store, scope, selected, keep, frame, rc)
            b = score(self.store, scope, emp, keep, frame, rc)
            for h in H:
                la = fm.pinball_per_obs(a.quantile_return[h], a.actual_return[h], a.levels)
                lb = fm.pinball_per_obs(b.quantile_return[h], b.actual_return[h], b.levels)
                fam["S2"][f"pinball@h{h}"] = {"skill": 1 - la.mean() / lb.mean() if lb.mean() else None,
                                              "dm": dm(lb, la, "greater")}
        close_only = next((c for c in secondary if c.input_mode == "close_only"), None)
        for cfg in [c for c in secondary if c is not close_only] + [selected]:  # S3: ablation at h0
            if close_only is None:
                break
            keep, invalid = population([cfg, close_only])
            pops[f"S3:{cfg.config_id}"] = {"n": len(keep), "invalid": invalid}
            if invalid or not keep:
                continue
            a = score(self.store, scope, cfg, keep, frame, rc)
            b = score(self.store, scope, close_only, keep, frame, rc)
            fam["S3"][f"{cfg.input_mode}_vs_close_only@h{h0}"] = {
                "skill": fm.mae_skill(a.errors(h0), b.errors(h0)), "dm": dm(np.abs(b.errors(h0)), np.abs(a.errors(h0)),
                                                                            "two-sided")}
        common_levels = (0.1, 0.5, 0.9)
        for cfg in controlled:  # S4: controlled Kronos vs Timestral at the common lookback
            keep, invalid = population([cfg, timestral])
            pops[f"S4:{cfg.config_id}"] = {"n": len(keep), "invalid": invalid}
            if invalid or not keep:
                continue
            a = score(self.store, scope, cfg, keep, frame, rc)
            b = score(self.store, scope, timestral, keep, frame, rc)
            ia = [list(a.levels).index(q) for q in common_levels]
            for h in H:
                fam["S4"][f"{cfg.model}_mae@h{h}"] = {"skill": fm.mae_skill(a.errors(h), b.errors(h)),
                                                      "dm": dm(np.abs(b.errors(h)), np.abs(a.errors(h)), "two-sided")}
                la = fm.pinball_per_obs(a.quantile_return[h][:, ia], a.actual_return[h], common_levels)
                lb = fm.pinball_per_obs(b.quantile_return[h], b.actual_return[h], common_levels)
                fam["S4"][f"{cfg.model}_pinball@h{h}"] = {"skill": 1 - la.mean() / lb.mean() if lb.mean() else None,
                                                          "dm": dm(lb, la, "two-sided")}
        for name, tests in fam.items():  # Holm within each family, in this window only
            adjusted = fm.holm({k: v["dm"]["p_value"] for k, v in tests.items()})
            for key, p in adjusted.items():
                tests[key]["p_holm"] = p
        cov = {}
        if k_sc.quantile_return is not None:
            lv = list(k_sc.levels)
            for lo, hi in ((0.10, 0.90), (0.05, 0.95)):
                q = k_sc.quantile_return[h0]
                cov[f"{lo:.2f}-{hi:.2f}"] = fm.coverage(q[:, lv.index(lo)], q[:, lv.index(hi)], k_sc.actual_return[h0])
        return {"families": fam, "populations": pops, "coverage_h_primary": cov}

    def _write_report(self, results: dict, selection: dict, commit: str) -> dict:
        rows = results.pop("prediction_rows", [])
        if rows:
            pred_path = self.out / "predictions.parquet"
            if not pred_path.exists():
                pd.DataFrame(rows).to_parquet(pred_path, index=False)
        report = _sealed({"schema_version": REPORT_SCHEMA, "experiment_id": self.spec.get("experiment_id"),
                          "spec_sha256": self.spec_sha, "selection_sha256": selection["sha256"],
                          "selection_commit": commit, "runner_commit": git_head(self.repo_root),
                          "created_utc": _now(), **_jsonable(results)})
        _write_json_new(self.out / "report.json", report)
        windows = report.get("windows") or {}
        extracts = {
            "metrics.json": {w: {"primary": d.get("primary"), "per_horizon": (d.get("diagnostics") or {}).get("per_horizon")}
                             for w, d in windows.items()},
            "calibration.json": {w: {**{k: v for k, v in (d.get("diagnostics") or {}).items() if k != "per_horizon"},
                                     "coverage_h_primary": (d.get("secondary") or {}).get("coverage_h_primary")}
                                 for w, d in windows.items()},
            "statistical_tests.json": {w: {"primary_dm": (d.get("primary") or {}).get("dm"),
                                           "primary_bounds": (d.get("primary") or {}).get("bounds"),
                                           "families": (d.get("secondary") or {}).get("families"),
                                           "populations": (d.get("secondary") or {}).get("populations")}
                                       for w, d in windows.items()},
        }
        for name, body in extracts.items():  # views of report.json, sealed with the report digest
            _write_json_new(self.out / name, _sealed({"report_sha256": report["sha256"], "windows": body}))
        files = sorted(p for p in self.out.rglob("*") if p.is_file() and p.name not in ("manifest.json", "run-log.jsonl"))
        _write_json_new(self.out / "manifest.json", _sealed({
            "spec_sha256": self.spec_sha, "files": {p.relative_to(self.out).as_posix(): _sha_file(p) for p in files}}))
        self.log({"event": "report", "outcome": report.get("outcome")})
        return report


def _rows(window: str, cfg: Config, sc: Scored) -> list[dict]:
    out = []
    for i, c in enumerate(sc.cutoffs):
        for h, values in sc.point_return.items():
            out.append({"window": window, "config_id": cfg.config_id, "cutoff": c, "horizon": h,
                        "forecast_return": float(values[i]), "actual_return": float(sc.actual_return[h][i]),
                        "tradable_return": float(sc.trade_return[h][i])})
    return out


def _diagnostics(k_sc: Scored, rw_sc: Scored, rc: RunConfig) -> dict:
    h0 = int(rc["primary_horizon"])
    out = {"per_horizon": {}}
    for h in rc["horizons"]:
        out["per_horizon"][str(h)] = {
            "mae_kronos": fm.mae(k_sc.errors(h)) if k_sc.cutoffs else None,
            "rmse_kronos": fm.rmse(k_sc.errors(h)) if k_sc.cutoffs else None,
            "mae_rw": fm.mae(rw_sc.errors(h)) if rw_sc.cutoffs else None,
            "directional_vs_anchor": fm.directional_accuracy(k_sc.point_return[h], k_sc.actual_return[h]),
            "directional_vs_tradable": fm.directional_accuracy(k_sc.point_return[h], k_sc.trade_return[h])}
    if k_sc.samples_return is not None and k_sc.cutoffs:
        s = k_sc.samples_return[h0]
        out["crps_h_primary"] = float(np.mean(fm.crps_samples(s, k_sc.actual_return[h0])))
        out["pit_h_primary"] = fm.pit_histogram(s, k_sc.actual_return[h0])
        up = (s > 0).mean(axis=1)
        out["brier_up_h_primary"] = fm.brier(up, (k_sc.actual_return[h0] > 0).astype(float))
        out["reliability_up_h_primary"] = fm.reliability(up, (k_sc.actual_return[h0] > 0).astype(float))
    geo = [d.get("path_bar_geometry_violation_rate") for d in k_sc.diagnostics
           if d.get("path_bar_geometry_violation_rate") is not None]
    out["ohlc_geometry_violation_rate_mean"] = float(np.mean(geo)) if geo else None
    return out


def _labels(windows: dict, rc: RunConfig) -> dict:
    lo80, hi80 = rc["h2"]["coverage_80"]
    lo90, hi90 = rc["h2"]["coverage_90"]
    alpha, h0 = float(rc["acceptance"]["alpha"]), int(rc["primary_horizon"])
    support = {}
    for w, data in windows.items():
        sec = data["secondary"]
        cov = sec["coverage_h_primary"]
        pin = sec["families"]["S2"].get(f"pinball@h{h0}")
        support[w] = bool(cov and lo80 <= cov["0.10-0.90"]["coverage"] <= hi80 and lo90 <= cov["0.05-0.95"]["coverage"] <= hi90
                          and pin and pin["skill"] is not None and pin["skill"] > 0 and pin["p_holm"] < alpha)
    h2 = "SUPPORTED" if all(support.values()) else "NOT_SUPPORTED" if not any(support.values()) else "MIXED"
    s3 = windows["confirmation"]["secondary"]["families"]["S3"].get(f"ohlcv_vs_close_only@h{h0}")
    if s3 is None:
        h3 = "NOT_RUN"
    elif s3["p_holm"] < alpha and s3["skill"] is not None:
        h3 = "OHLCV_BETTER" if s3["skill"] > 0 else "CLOSE_ONLY_BETTER"
    else:
        h3 = "NO_DIFFERENCE"
    return {"H2": h2, "H2_by_window": support, "H3": h3}


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (np.floating, float)):
        return None if not np.isfinite(value) else float(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return value


# =========================================================================== status and CLI

def status(spec_path: str | Path, output_dir: str | Path | None = None, repo_root: str | Path = ".") -> dict:
    """Read-only summary; works on a DRAFT spec and never reads market data."""
    spec, sha = load_spec(spec_path, require_preregistered=False)
    out = Path(output_dir) if output_dir is not None else Path(repo_root) / DEFAULT_OUTPUT
    files = {name: (out / name).exists() for name in ("preregistration.json", "populations.json", "selection.json",
                                                       "report.json", "manifest.json")}
    return {"experiment_id": spec.get("experiment_id"), "status": spec.get("status"), "spec_sha256": sha,
            "output_dir": str(out), "artifacts": files,
            "runnable": spec.get("status") == "PREREGISTERED"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E06 Kronos zero-shot experiment runner")
    parser.add_argument("phase", choices=("develop", "evaluate", "status"))
    parser.add_argument("--spec", required=True)
    parser.add_argument("--output-dir")
    parser.add_argument("--repo-root", default=".")
    args = parser.parse_args(argv)
    try:
        if args.phase == "status":
            print(json.dumps(status(args.spec, args.output_dir, args.repo_root), indent=2))
            return 0
        exp = Experiment(args.spec, repo_root=args.repo_root, output_dir=args.output_dir)
        result = exp.develop() if args.phase == "develop" else exp.evaluate()
        print(json.dumps({k: result.get(k) for k in ("status", "selected", "outcome", "reason", "sha256")}, indent=2))
        return 0
    except ExperimentGuardError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
