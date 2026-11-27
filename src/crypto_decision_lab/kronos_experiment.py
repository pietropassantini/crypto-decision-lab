"""E06 CP-E06.4: runner of the preregistered Kronos zero-shot experiment.

CLI: ``python -m crypto_decision_lab.kronos_experiment status|register|develop|evaluate|authorize-budget``.

Admission (R56, R57)
    A production run needs a PREREGISTERED spec AND the official register
    ``reports/e06/REGISTER.json``, committed in Git without local changes, whose
    ``spec_sha256``, ``experiment_id`` and ``executable_sha256`` (digest of the runner's
    executable source files, LF-normalised) match the spec bytes read once and the code
    being run.  ``preregistration.json`` locks spec digest, executable digest and runtime
    identity (Python, NumPy, pandas, torch, CUDA, device, GPU) at the first start; any
    later start with different values is refused before forecasting.  Synthetic tests use
    :meth:`Experiment.fixture`, which is not reachable from the CLI and only accepts
    markets flagged ``fixture``.

Phases
    ``develop``: preflight (pins, dependencies, Timestral check, GPU snapshot), fixed
    data-valid populations, random walk and the 12 candidates on development only, then
    the preregistered selection; ``selection.json`` is written once and must be committed.
    ``evaluate``: refuses unless that selection is committed unchanged; primary providers
    first and the primary population frozen before any secondary provider; then the
    secondary providers and the ETHUSDT replication; targets joined only at the end.

Integrity (R58, R59)
    Every forecast or failure is a write-once envelope bound to its dataset, window,
    configuration, cutoff, request and expected provider identity; reuse and scoring
    verify the binding, the record digest, the sample digest and the context digest.
    Final artifacts are published in order and sealed by ``COMPLETE.json`` written last;
    an unfinished finalisation is discarded and rebuilt from the records.

Budget (R61)
    ``budget.json`` accumulates provider time per stage; a stage above
    ``pause_factor x estimate`` (plus authorised extra time) or the total above the cap
    pauses the run.  Only ``authorize-budget`` (coordinator) lifts a pause.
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
import time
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
    sha256_json,
    verify_record,
)
from .forward_isolation import guard_research_output

SPEC_SCHEMA = "cdl.e06.experiment.v1"
REGISTER_SCHEMA = "cdl.e06.register.v1"
STORED_SCHEMA = "cdl.e06.stored.v1"
REPORT_SCHEMA = "cdl.e06.report.v1"
EXPERIMENT_ID = "E06-kronos-zero-shot-v1"
WINDOWS = ("development", "validation", "confirmation")
EVAL_WINDOWS = ("validation", "confirmation")
HOUR_NS = 3_600_000_000_000
DEFAULT_OUTPUT = Path("data/experiments/E06-kronos-zero-shot-v1")
COMMITTED_SELECTION = Path("reports/e06/selection.json")
REGISTER_PATH = Path("reports/e06/REGISTER.json")
PACKAGE_DIR = Path(__file__).resolve().parent
EXECUTABLE_FILES = ("kronos_experiment.py", "forecast_provider.py", "forecast_metrics.py", "forecast_baselines.py",
                    "kronos_provider.py", "kronos_runtime.py", "timestral_provider.py", "dataset_catalog.py",
                    "forward_isolation.py", "sync.py", "dashboard/data_loader.py")
FINAL_ARTIFACTS = ("predictions.parquet", "report.json", "metrics.json", "calibration.json", "statistical_tests.json",
                   "manifest.json", "COMPLETE.json")


class ExperimentGuardError(RuntimeError):
    """The protocol forbids this action (admission, digest, phase order, integrity)."""


class BudgetPause(ExperimentGuardError):
    """A stage or the total exceeded its preregistered budget: paused for the coordinator."""


# =========================================================================== spec, register, lock

def _lf_sha(data: bytes) -> str:
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def spec_sha256(path: str | Path) -> str:
    return _lf_sha(Path(path).read_bytes())


def load_spec(path: str | Path, *, require_preregistered: bool = True) -> tuple[dict, str]:
    """Read the spec bytes ONCE; JSON and LF digest both come from them (R56)."""
    raw = Path(path).read_bytes()
    spec = json.loads(raw.decode("utf-8-sig"))
    if spec.get("schema_version") != SPEC_SCHEMA:
        raise ExperimentGuardError(f"unsupported spec schema {spec.get('schema_version')!r}")
    if require_preregistered and spec.get("status") != "PREREGISTERED":
        raise ExperimentGuardError(f"spec status is {spec.get('status')!r}: only a PREREGISTERED spec can run")
    if "run_config" not in spec:
        raise ExperimentGuardError("spec has no run_config")
    return spec, _lf_sha(raw)


def executable_digest() -> dict:
    """sha256 (LF) of every source file that executes the protocol, and of the set (R57)."""
    files = {}
    for rel in EXECUTABLE_FILES:
        path = PACKAGE_DIR / rel
        if not path.is_file():
            raise ExperimentGuardError(f"executable file missing: {path}")
        files[rel] = _lf_sha(path.read_bytes())
    return {"files": files, "sha256": sha256_json(files)}


def _git(root: Path, *args: str, text: bool = True):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=text)


def git_head(repo_root: Path) -> str | None:
    try:
        return _git(repo_root, "rev-parse", "HEAD").stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def assert_committed_unchanged(repo_root: Path, relpath: Path, expected: dict | None = None) -> tuple[str, dict]:
    """``relpath`` must be tracked and clean; returns (last commit, committed JSON)."""
    rel = relpath.as_posix()
    try:
        _git(repo_root, "ls-files", "--error-unmatch", rel)
        dirty = _git(repo_root, "status", "--porcelain", "--", rel).stdout.strip()
        committed = json.loads(_git(repo_root, "show", f"HEAD:{rel}").stdout)
        commit = _git(repo_root, "log", "-1", "--format=%H", "--", rel).stdout.strip()
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        raise ExperimentGuardError(f"{rel} is not committed in Git") from exc
    if dirty:
        raise ExperimentGuardError(f"{rel} has local changes: {dirty}")
    if expected is not None and committed != expected:
        raise ExperimentGuardError(f"{rel}: committed content differs from the expected one")
    return commit, committed


def resolve_in_repo(repo_root: Path, path: str | Path) -> Path:
    """Relative paths are relative to the repository root, never to the working directory."""
    p = Path(path)
    return (p if p.is_absolute() else Path(repo_root) / p).resolve()


def build_register(spec_path: str | Path, *, approved_by: str, repo_root: Path) -> dict:
    """Register template written by the coordinator's command; committing it is the approval."""
    root = Path(repo_root).resolve()
    full = resolve_in_repo(root, spec_path)
    spec, sha = load_spec(full)
    return {"schema_version": REGISTER_SCHEMA, "experiment_id": spec.get("experiment_id"), "status": "PREREGISTERED",
            "spec_path": full.relative_to(root).as_posix(), "spec_sha256": sha,
            "executable_sha256": executable_digest()["sha256"], "runner_commit": git_head(repo_root),
            "approved_by": approved_by, "registered_utc": datetime.now(timezone.utc).isoformat()}


def verify_register(repo_root: Path, register_path: Path, spec: dict, spec_sha: str, spec_path: Path) -> dict:
    commit, reg = assert_committed_unchanged(repo_root, register_path)
    problems = []
    for key, expected in (("schema_version", REGISTER_SCHEMA), ("status", "PREREGISTERED"),
                          ("experiment_id", spec.get("experiment_id")), ("spec_sha256", spec_sha),
                          ("executable_sha256", executable_digest()["sha256"])):
        if reg.get(key) != expected:
            problems.append(f"{key}: register {reg.get(key)!r} != run {expected!r}")
    if Path(reg.get("spec_path", "")).as_posix() != spec_path.as_posix():
        problems.append(f"spec_path: register {reg.get('spec_path')!r} != run {spec_path.as_posix()!r}")
    if problems:
        raise ExperimentGuardError("official register does not authorise this run: " + "; ".join(problems))
    return {**reg, "register_commit": commit}


# =========================================================================== run config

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
    for key in ("budget", "replication"):
        if key not in rc:
            raise ExperimentGuardError(f"run_config has no {key}")
    return RunConfig(rc, wins)


# =========================================================================== small IO helpers

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _write_json_new(path: Path, payload: Any) -> None:
    """Write a new file atomically; refuse to overwrite."""
    if path.exists():
        raise ExperimentGuardError(f"refusing to overwrite {path}")
    _atomic_write_bytes(path, (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ExperimentGuardError(f"corrupted JSON {path}") from exc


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


# =========================================================================== populations

def data_valid_cutoffs(frame_index: pd.DatetimeIndex, excluded: Iterable[pd.Timestamp], window: Window, *,
                       max_lookback: int, steps: int, hour: int = 0, spacing_hours: int = 24) -> list[pd.Timestamp]:
    """Cutoffs of ``window`` whose context, targets and exit bar are real and normal.

    Membership (embargo, no target overlap): ``start <= T`` and ``T + steps h <= end``.  Timestamps only.
    """
    present = set(frame_index.asi8.tolist())
    bad = {pd.Timestamp(t).value for t in excluded}
    first = window.start.normalize() + pd.Timedelta(hours=hour)
    if first < window.start:
        first += pd.Timedelta(hours=spacing_hours)
    out, t = [], first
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
    """Production providers: one Kronos model loaded at a time; pins verified at preflight."""

    def __init__(self, rc: RunConfig, *, repo_root: Path):
        self.rc, self.repo_root = rc, repo_root
        self._loaded_key, self._loaded = None, None
        self._timestral: dict[str, Any] = {}
        self._memory_fraction_set = False

    # --- identity and preflight (R57, R61)
    def runtime_identity(self) -> dict:
        from . import kronos_runtime as kr

        return kr.runtime_identity(self.rc.kronos["device"])

    def gpu_snapshot(self) -> dict | None:
        from . import kronos_runtime as kr

        return kr.gpu_snapshot()

    def preflight(self, models: list[str]) -> dict:
        from . import kronos_runtime as kr
        from .timestral_provider import TIMESTRAL_REVISION

        checkout = kr.verify_checkout(self.repo_root / kr.DEFAULT_KRONOS_ROOT)
        weights = {}
        for model in models:
            spec = kr.MODELS[model]
            for repo in (spec.model_repo, spec.tokenizer_repo):
                weights[repo] = kr.verify_weight_dir(repo, kr._resolve_weights(repo, offline=True))
        try:
            import timestral  # noqa: F401  (needed for the D8 recompute)
        except ImportError as exc:
            raise ExperimentGuardError("preflight: package 'timestral' is not installed (D8 recompute)") from exc
        self.timestral_archive()  # verifies the archive pins
        return {"kronos": checkout, "weights": weights, "timestral_revision": TIMESTRAL_REVISION}

    def expected_provider(self, config: Config) -> dict:
        """Fields a record of ``config`` must carry (R59)."""
        from . import kronos_runtime as kr
        from .timestral_provider import TIMESTRAL_MODEL, TIMESTRAL_REVISION

        k, b = self.rc.kronos, self.rc["baselines"]
        if config.kind == "kronos":
            spec = kr.MODELS[config.model]
            return {"provider.provider_id": "kronos", "provider.model_key": config.model,
                    "provider.model_id": spec.model_repo, "provider.model_revision": kr.WEIGHTS[spec.model_repo]["revision"],
                    "provider.tokenizer_id": spec.tokenizer_repo,
                    "provider.tokenizer_revision": kr.WEIGHTS[spec.tokenizer_repo]["revision"],
                    "provider.kronos_commit": kr.KRONOS_COMMIT, "sampling.sample_count": int(k["sample_count"]),
                    "sampling.T": float(k["T"]), "sampling.top_k": int(k["top_k"]), "sampling.top_p": float(k["top_p"]),
                    "diagnostics.input_mode": config.input_mode,
                    "diagnostics.amount_source": "data" if config.input_mode == "ohlcv" else "zero"}
        if config.kind == "timestral":
            return {"provider.provider_id": "timestral", "provider.model_id": TIMESTRAL_MODEL,
                    "provider.model_revision": TIMESTRAL_REVISION, "provider.mode": ("archive", "live")}
        ids = {"random_walk": "last_close", "momentum": "log_drift_extrapolation",
               "empirical_returns": "context_empirical_h_step_returns"}
        return {"provider.provider_id": config.kind, "provider.model_id": ids[config.kind]}

    # --- providers
    def _kronos_loaded(self, model: str):
        if self._loaded_key != model:
            self.release()
            from . import kronos_runtime as kr

            k = self.rc.kronos
            if str(k["device"]).startswith("cuda") and not self._memory_fraction_set:
                import torch

                torch.cuda.set_per_process_memory_fraction(float(k["per_process_memory_fraction"]))
                self._memory_fraction_set = True
            self._loaded = kr.load_kronos(model, device=k["device"], kronos_root=self.repo_root / kr.DEFAULT_KRONOS_ROOT)
            self._loaded_key = model
        return self._loaded

    def _empty_cache(self) -> None:
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except ImportError:
            pass

    def after_configuration(self) -> None:
        self._empty_cache()  # between configurations (R61)

    def release(self) -> None:
        self._loaded, self._loaded_key = None, None
        self._empty_cache()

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


def _get_path(record: dict, dotted: str):
    head, _, tail = dotted.partition(".")
    return (record.get(head) or {}).get(tail)


def check_provider_identity(record: dict, expected: dict, what: str) -> None:
    for key, value in expected.items():
        got = _get_path(record, key)
        ok = got in value if isinstance(value, tuple) else got == value
        if not ok:
            raise ExperimentGuardError(f"{what}: {key} is {got!r}, expected {value!r}")


# =========================================================================== record store (R59)

def binding_for(dataset_id: str, window: str, config: Config, cutoff: pd.Timestamp, rc: RunConfig, symbol: str) -> dict:
    return {"dataset_id": dataset_id, "window": window, "config_id": config.config_id, "kind": config.kind,
            "model": config.model, "input_mode": config.input_mode, "cutoff": pd.Timestamp(cutoff).isoformat(),
            "symbol": symbol, "lookback": config.lookback, "horizon": int(rc["forecast_steps"]),
            "seed": seed_for(cutoff), "quantile_levels": [float(q) for q in rc["quantile_levels"]]}


class RecordStore:
    """Write-once envelopes ``<root>/<dataset>/<window>/<config_id>/<cutoff>.json`` (+ ``.npy``)."""

    def __init__(self, root: Path):
        self.root = root

    def _paths(self, b: dict) -> tuple[Path, Path]:
        base = self.root / b["dataset_id"] / b["window"] / b["config_id"] / _cutoff_key(pd.Timestamp(b["cutoff"]))
        return base.with_suffix(".json"), base.with_suffix(".npy")

    def get(self, b: dict, expected_provider: dict) -> dict | None:
        """Verified envelope bound to ``b`` or None; anything inconsistent raises (never overwritten)."""
        rec_path, npy = self._paths(b)
        if not rec_path.exists():
            # The JSON envelope is the commit marker: samples without it are an interrupted write.
            for leftover in (npy, npy.with_name(npy.name + ".tmp"), rec_path.with_name(rec_path.name + ".tmp")):
                if leftover.exists():
                    leftover.unlink()
            return None
        env = _check_sealed(_read_json(rec_path), str(rec_path))
        if env.get("schema_version") != STORED_SCHEMA or env.get("binding") != b:
            raise ExperimentGuardError(f"{rec_path}: record is bound to {env.get('binding')}, not to {b}")
        if "failure" in env:
            return env
        record = env.get("record") or {}
        samples = None
        if record.get("samples_sha256") is not None:
            if not npy.exists():
                raise ExperimentGuardError(f"{rec_path} references missing samples {npy}")
            samples = np.load(npy, allow_pickle=False)
        try:
            verify_record(record, samples=samples)
        except ForecastContractError as exc:
            raise ExperimentGuardError(f"corrupted record {rec_path}: {exc}") from exc
        req = record.get("request") or {}
        for key in ("symbol", "lookback", "horizon", "seed", "quantile_levels"):
            if req.get(key) != b[key]:
                raise ExperimentGuardError(f"{rec_path}: request {key} {req.get(key)!r} != binding {b[key]!r}")
        if pd.Timestamp(req.get("cutoff")) != pd.Timestamp(b["cutoff"]):
            raise ExperimentGuardError(f"{rec_path}: request cutoff differs from the binding")
        check_provider_identity(record, expected_provider, str(rec_path))
        return env

    def load_result(self, b: dict, expected_provider: dict):
        env = self.get(b, expected_provider)
        if env is None or "failure" in env:
            return None, env
        _, npy = self._paths(b)
        samples = np.load(npy, allow_pickle=False) if env["record"].get("samples_sha256") else None
        return result_from_record(env["record"], samples=samples), env

    def put_result(self, b: dict, result) -> dict:
        rec_path, npy = self._paths(b)
        if rec_path.exists():
            raise ExperimentGuardError(f"refusing to overwrite {rec_path}")
        record = result_to_record(result)
        if result.samples is not None:
            npy.parent.mkdir(parents=True, exist_ok=True)
            tmp = npy.with_name(npy.name + ".tmp")
            with tmp.open("wb") as handle:
                np.save(handle, np.asarray(result.samples, dtype=np.float64), allow_pickle=False)
            os.replace(tmp, npy)
        env = _sealed({"schema_version": STORED_SCHEMA, "binding": b, "record": record})
        _write_json_new(rec_path, env)
        return env

    def put_failure(self, b: dict, cause: str, detail: str) -> dict:
        rec_path, _ = self._paths(b)
        env = _sealed({"schema_version": STORED_SCHEMA, "binding": b,
                       "failure": {"cause": cause, "detail": detail[:2000], "written_at_utc": _now()}})
        _write_json_new(rec_path, env)
        return env


def _is_oom(exc: BaseException) -> bool:
    return "out of memory" in str(exc).lower() or type(exc).__name__ == "OutOfMemoryError"


# =========================================================================== budget (R61)

class Budget:
    """Persistent provider-time ledger (``budget.json``); mutable state, not evidence."""

    def __init__(self, path: Path, rc: RunConfig, log: Callable[[dict], None]):
        self.path, self.rc, self.log = path, rc, log
        self.state = _read_json(path) if path.exists() else {"stages": {}, "authorizations": []}

    def _save(self) -> None:
        _atomic_write_bytes(self.path, (json.dumps(self.state, indent=2) + "\n").encode("utf-8"))

    def estimate(self, config: Config, n: int) -> float:
        b = self.rc["budget"]
        if config.kind == "kronos":
            key = f"{config.model}-L{config.lookback}"
            if key not in b["seconds_per_forecast"]:
                raise ExperimentGuardError(f"budget: no benchmark for {key}")
            return float(b["seconds_per_forecast"][key]) * n
        if config.kind == "timestral":
            return float(b["timestral_seconds_per_forecast"]) * n
        return 0.0

    def open_stage(self, stage: str, estimate_s: float) -> None:
        st = self.state["stages"].setdefault(stage, {"estimate_s": 0.0, "elapsed_s": 0.0, "extra_s": 0.0,
                                                     "paused": False})
        st["estimate_s"] = max(float(st["estimate_s"]), float(estimate_s))
        self._save()
        self.check(stage)

    def _limit(self, stage: str) -> float:
        st = self.state["stages"][stage]
        b = self.rc["budget"]
        return float(b["pause_factor"]) * st["estimate_s"] + float(b["min_stage_allowance_s"]) + st["extra_s"]

    def total(self) -> float:
        return sum(s["elapsed_s"] for s in self.state["stages"].values())

    def check(self, stage: str) -> None:
        st = self.state["stages"][stage]
        cap = float(self.rc["budget"]["cap_hours"]) * 3600 + sum(a.get("extra_total_s", 0.0)
                                                                   for a in self.state["authorizations"])
        reason = None
        if st["elapsed_s"] > self._limit(stage):
            reason = f"stage {stage}: {st['elapsed_s']:.0f} s > limit {self._limit(stage):.0f} s"
        elif self.total() > cap:
            reason = f"total provider time {self.total():.0f} s > cap {cap:.0f} s"
        if reason:
            st["paused"] = True
            self._save()
            self.log({"event": "budget_pause", "stage": stage, "reason": reason})
            raise BudgetPause(f"budget pause ({reason}); the coordinator must run authorize-budget to resume")
        if st["paused"]:
            st["paused"] = False
            self._save()

    def add(self, stage: str, seconds: float) -> None:
        self.state["stages"][stage]["elapsed_s"] += float(seconds)
        self._save()
        self.check(stage)

    def authorize(self, stage: str, extra_hours: float, by: str, reason: str) -> None:
        if not by or not reason:
            raise ExperimentGuardError("authorize-budget needs --by and --reason")
        st = self.state["stages"].setdefault(stage, {"estimate_s": 0.0, "elapsed_s": 0.0, "extra_s": 0.0,
                                                     "paused": False})
        st["extra_s"] += float(extra_hours) * 3600
        self.state["authorizations"].append({"stage": stage, "extra_hours": extra_hours, "extra_total_s":
                                             float(extra_hours) * 3600, "by": by, "reason": reason, "at": _now()})
        self._save()


# =========================================================================== targets and scoring

def targets(frame: pd.DataFrame, cutoff: pd.Timestamp, steps: int) -> dict:
    """Anchor, target closes (steps 1..H) and tradable returns. Called only after forecasting."""
    idx = pd.date_range(cutoff - pd.Timedelta(hours=1), periods=steps + 2, freq="h")
    rows = frame.reindex(idx)
    if rows[["open", "close"]].isna().any().any():
        raise ExperimentGuardError(f"target bars missing at cutoff {cutoff} (cutoff should not be data_valid)")
    anchor = float(rows["close"].iloc[0])
    closes = rows["close"].iloc[1:steps + 1].to_numpy(dtype=np.float64)
    opens = rows["open"].iloc[1:].to_numpy(dtype=np.float64)  # open(T) .. open(T + steps h)
    return {"anchor": anchor, "close": closes, "r_anchor": closes / anchor - 1.0, "r_trade": opens[1:] / opens[0] - 1.0}


def context_returns(frame: pd.DataFrame, cutoff: pd.Timestamp, lookback: int, h: int) -> np.ndarray:
    """Overlapping h-hour simple returns inside the ``lookback`` bars before the cutoff."""
    close = frame["close"].reindex(pd.date_range(cutoff - pd.Timedelta(hours=lookback), periods=lookback,
                                                 freq="h")).to_numpy(dtype=np.float64)
    if np.isnan(close).any():
        raise ExperimentGuardError(f"context bars missing at {cutoff}")
    return close[h:] / close[:-h] - 1.0


@dataclass
class Scored:
    cutoffs: list[pd.Timestamp]
    anchors: np.ndarray
    point_return: dict[int, np.ndarray]
    actual_return: dict[int, np.ndarray]
    trade_return: dict[int, np.ndarray]
    quantile_return: dict[int, np.ndarray] | None
    levels: tuple[float, ...]
    samples_return: dict[int, np.ndarray] | None = None
    diagnostics: list[dict] = field(default_factory=list)
    digests: list[dict] = field(default_factory=list)

    def errors(self, h: int) -> np.ndarray:
        return self.point_return[h] - self.actual_return[h]


# =========================================================================== selection and outcome rules

def select_configuration(skills: dict[str, float | None], meta: dict[str, tuple[str, int]], *, tolerance: float,
                         model_order: list[str]) -> tuple[str, dict]:
    """Tied set = skill >= best - tolerance; then smallest model, then shortest lookback. Order-independent."""
    defined = {c: s for c, s in skills.items() if s is not None}
    if not defined:
        raise ExperimentGuardError("no eligible candidate with a defined development skill")
    best = max(defined.values())
    tied = sorted((c for c, s in defined.items() if s >= best - tolerance),
                  key=lambda c: (model_order.index(meta[c][0]), meta[c][1], c))
    return tied[0], {"best_skill": best, "tied_set": tied, "tolerance": tolerance}


def window_primary(errors_model: np.ndarray, errors_rw: np.ndarray, rc: RunConfig) -> dict:
    acc, boot = rc["acceptance"], rc["bootstrap"]
    out: dict[str, Any] = {"n": int(errors_model.size)}
    try:
        out["skill"] = fm.mae_skill(errors_model, errors_rw)
        out["dm"] = fm.diebold_mariano(np.abs(errors_rw), np.abs(errors_model), alternative="greater",
                                       min_n=int(acc["min_test_observations"])).to_dict()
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


def replication_label(windows: dict[str, dict], rc: RunConfig) -> tuple[str, str]:
    """R62: the replication follows the BTCUSDT minimums and failure budget."""
    rep, alpha = rc["replication"], float(rc["acceptance"]["alpha"])
    if any(w.get("failure_rate_exceeded") for w in windows.values()):
        return "INVALID_SECONDARY", "a replication window exceeded the failure budget"
    v, c = windows["validation"], windows["confirmation"]
    if v["n"] < int(rep["minimum_sample"]["validation"]) or c["n"] < int(rep["minimum_sample"]["confirmation"]):
        return "INCONCLUSIVE", "a replication window is below its minimum sample"
    if c.get("skill") is None or not c.get("dm"):
        return "INCONCLUSIVE", "replication skill undefined"
    if c["skill"] > 0 and c["dm"]["p_value"] < alpha:
        return "REPLICATED", "confirmation skill > 0 with p < alpha"
    return "NOT_REPLICATED", "confirmation criterion not met"


def family_keys(rc: RunConfig, selected: Config, base: dict[str, Config]) -> dict[str, list[str]]:
    """R63: preregistered secondary families with a fixed number of hypotheses."""
    H, h0, k = rc["horizons"], int(rc["primary_horizon"]), rc.kronos
    refs = [base["random_walk"], base["momentum"], base["empirical_returns"], base["timestral"]]
    s1 = [f"{r.config_id}@h{h}" for r in refs for h in H if not (r.kind == "random_walk" and h == h0)]
    s2 = [f"pinball@h{h}" for h in H]
    s3 = [f"{m}_vs_close_only@h{h0}" for m in ("ohlcv", "ohlc")]
    s4 = [f"{m}_{metric}@h{h}" for m in k["models"] for h in H for metric in ("mae", "pinball")]
    return {"S1": s1, "S2": s2, "S3": s3, "S4": s4}


def apply_holm(tests: dict[str, dict], keys: list[str]) -> dict[str, dict]:
    """Holm over the FIXED family: a missing or invalid test counts as p = 1 (never rejected)."""
    full = {}
    for key in keys:
        t = tests.get(key)
        if t is None:
            full[key] = {"status": "NOT_RUN", "skill": None, "dm": {"p_value": 1.0, "status": "NOT_RUN"}}
        else:
            full[key] = t
    adjusted = fm.holm({k: float(v["dm"].get("p_value", 1.0)) for k, v in full.items()})
    for key, p in adjusted.items():
        full[key]["p_holm"] = p
    extra = sorted(set(tests) - set(keys))
    if extra:
        raise ExperimentGuardError(f"tests outside the preregistered family: {extra}")
    return full


# =========================================================================== the experiment

class Experiment:
    """Production entry point; synthetic tests use :meth:`fixture`."""

    def __init__(self, spec_path: str | Path, *, repo_root: str | Path = ".", output_dir: str | Path | None = None,
                 register_path: Path = REGISTER_PATH, committed_selection: Path = COMMITTED_SELECTION,
                 _fixture: dict | None = None) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.mode = "FIXTURE" if _fixture is not None else "PRODUCTION"
        # Admission first: no data read, no directory created before these checks pass.
        full_spec = resolve_in_repo(self.repo_root, spec_path)
        self.spec, self.spec_sha = load_spec(full_spec, require_preregistered=True)
        self.spec_path = full_spec
        self.rc = run_config(self.spec)
        if _fixture is None:
            try:
                rel_spec = full_spec.relative_to(self.repo_root)
            except ValueError as exc:
                raise ExperimentGuardError(f"the spec must live inside the repository: {full_spec}") from exc
            self.register = verify_register(self.repo_root, register_path, self.spec, self.spec_sha, rel_spec)
            out = Path(output_dir) if output_dir is not None else self.repo_root / DEFAULT_OUTPUT
            self._loader = lambda ds: load_research_market(ds, repo_root=self.repo_root, include_amount=True)
            self.factory = ProviderFactory(self.rc, repo_root=self.repo_root)
            self.clock = time.perf_counter
        else:
            if output_dir is None or Path(output_dir).resolve() == (self.repo_root / DEFAULT_OUTPUT).resolve():
                raise ExperimentGuardError("fixture runs need an explicit output directory outside the production one")
            self.register = {"mode": "FIXTURE"}
            out = Path(output_dir)
            self._loader, self.factory = _fixture["market_loader"], _fixture["factory"]
            self.clock = _fixture.get("clock") or time.perf_counter
        self.out = guard_research_output(out, purpose="E06 output")
        self.store = RecordStore(self.out / "forecasts")
        self.committed_selection = committed_selection
        self._markets: dict[str, ResearchMarket] = {}
        self._ctx_digest: dict[tuple, str] = {}
        self.budget: Budget | None = None

    @classmethod
    def fixture(cls, spec_path, *, output_dir, market_loader, factory, repo_root=".", clock=None,
                committed_selection: Path = COMMITTED_SELECTION) -> "Experiment":
        """Synthetic runs only: markets must be flagged ``fixture``; not reachable from the CLI."""
        return cls(spec_path, repo_root=repo_root, output_dir=output_dir, committed_selection=committed_selection,
                   _fixture={"market_loader": market_loader, "factory": factory, "clock": clock})

    # ------------------------------------------------------------------ infrastructure
    def log(self, event: dict) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        with (self.out / "run-log.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(canonical_json(_jsonable({"at": _now(), **event})) + "\n")

    def market(self, dataset_id: str) -> ResearchMarket:
        if dataset_id not in self._markets:
            m = self._loader(dataset_id)
            if self.mode == "FIXTURE" and not m.provenance.get("fixture"):
                raise ExperimentGuardError("fixture runs accept only synthetic markets flagged 'fixture'")
            if self.mode == "PRODUCTION" and m.provenance.get("fixture"):
                raise ExperimentGuardError("production run received a fixture market")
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
        """Lock spec, executable and runtime identity at the first start; refuse any change later (R57)."""
        path = self.out / "preregistration.json"
        executable = executable_digest()
        runtime = self.factory.runtime_identity()
        if path.exists():
            pre = _check_sealed(_read_json(path), str(path))
            problems = []
            if pre["spec_sha256"] != self.spec_sha:
                problems.append(f"spec sha256 {self.spec_sha} != {pre['spec_sha256']} (the spec changed after the start)")
            if pre["executable"]["sha256"] != executable["sha256"]:
                changed = sorted(k for k in executable["files"] if executable["files"][k] != pre["executable"]["files"].get(k))
                problems.append(f"executable code changed since the start: {changed}")
            if pre["runtime"] != runtime:
                problems.append(f"runtime identity changed: {pre['runtime']} -> {runtime}")
            if pre["mode"] != self.mode:
                problems.append(f"mode {pre['mode']} != {self.mode}")
            if problems:
                raise ExperimentGuardError("resumption refused: " + "; ".join(problems))
            return pre
        pre = _sealed({"schema_version": REPORT_SCHEMA, "experiment_id": self.spec.get("experiment_id"),
                       "mode": self.mode, "spec_path": self.spec_path.as_posix(), "spec_sha256": self.spec_sha,
                       "register": self.register, "executable": executable, "runtime": runtime,
                       "runner_commit_at_start": git_head(self.repo_root), "created_utc": _now()})
        _write_json_new(path, pre)
        self.log({"event": "preregistration", "spec_sha256": self.spec_sha, "executable": executable["sha256"]})
        return pre

    def _budget(self) -> Budget:
        if self.budget is None:
            self.budget = Budget(self.out / "budget.json", self.rc, self.log)
        return self.budget

    def preflight(self, phase: str, models: list[str]) -> dict:
        """R61: pins, dependencies, Timestral check and GPU state before any forecast of the phase."""
        info = self.factory.preflight(models)
        self.log({"event": "preflight", "phase": phase, "info": info, "gpu": self.factory.gpu_snapshot()})
        self.timestral_check()
        return info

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

    def _binding(self, ds: str, window: str, config: Config, cutoff: pd.Timestamp) -> dict:
        return binding_for(ds, window, config, cutoff, self.rc, self.rc["symbols"][ds])

    def _request(self, ds: str, config: Config, cutoff: pd.Timestamp) -> ForecastRequest:
        return ForecastRequest(symbol=self.rc["symbols"][ds], cutoff=cutoff, lookback=config.lookback,
                               horizon=int(self.rc["forecast_steps"]), seed=seed_for(cutoff),
                               quantile_levels=tuple(self.rc["quantile_levels"]))

    def _context_digest(self, ds: str, config: Config, cutoff: pd.Timestamp) -> str:
        key = (ds, config.lookback, cutoff)
        if key not in self._ctx_digest:
            m = self.market(ds)
            self._ctx_digest[key] = prepare_context(m.frame, self._request(ds, config, cutoff),
                                                    excluded=m.excluded).input_sha256
        return self._ctx_digest[key]

    def _get(self, ds: str, window: str, config: Config, cutoff: pd.Timestamp) -> dict | None:
        env = self.store.get(self._binding(ds, window, config, cutoff), self.factory.expected_provider(config))
        if env is not None and "record" in env:
            if env["record"]["input_sha256"] != self._context_digest(ds, config, cutoff):
                raise ExperimentGuardError(f"{config.config_id} at {cutoff}: input_sha256 differs from the context "
                                           "of the admitted data")
        return env

    # ------------------------------------------------------------------ forecasting
    def run_forecasts(self, ds: str, window: str, config: Config, stage: str, provider_fn: Callable[[], Any]) -> dict:
        """Forecast every cutoff not yet recorded. Unexpected exceptions stop the run (resume later)."""
        done = reused = failed = 0
        provider = None
        budget = self._budget()
        for cutoff in self.cutoffs(ds, window):
            if self._get(ds, window, config, cutoff) is not None:
                reused += 1
                continue
            if provider is None:
                provider = provider_fn()
            b = self._binding(ds, window, config, cutoff)
            attempt = 0
            while True:
                started = self.clock()
                try:
                    m = self.market(ds)
                    ctx = prepare_context(m.frame, self._request(ds, config, cutoff), excluded=m.excluded)
                    result = provider.forecast(ctx)
                except ForecastContractError as exc:
                    self.store.put_failure(b, "contract_error", repr(exc))
                    failed += 1
                    budget.add(stage, self.clock() - started)
                    break
                except RuntimeError as exc:
                    if not _is_oom(exc):
                        raise
                    attempt += 1
                    self.factory.after_configuration()
                    if attempt > 1:
                        self.store.put_failure(b, "cuda_oom", repr(exc))
                        failed += 1
                        budget.add(stage, self.clock() - started)
                        break
                    continue
                self.store.put_result(b, result)
                done += 1
                budget.add(stage, self.clock() - started)
                break
        if provider is not None:
            self.factory.after_configuration()
        summary = {"dataset_id": ds, "window": window, "scope": f"{ds}/{window}", "config_id": config.config_id,
                   "new": done, "reused": reused, "failed_new": failed}
        self.log({"event": "forecasts", **summary})
        return summary

    def _run(self, ds: str, window: str, config: Config, stage: str) -> dict:
        if config.kind == "timestral":
            return self._run_timestral(ds, window, config, stage)
        return self.run_forecasts(ds, window, config, stage, lambda: self.factory.provider(config))

    def _open_stage(self, stage: str, plan: list[tuple[str, str, Config]]) -> None:
        estimate = sum(self._budget().estimate(c, len(self.cutoffs(ds, w))) for ds, w, c in plan)
        self._budget().open_stage(stage, estimate)
        self.log({"event": "stage", "stage": stage, "estimate_s": estimate, "gpu": self.factory.gpu_snapshot()})

    def valid_cutoffs_of(self, ds: str, window: str, config: Config, cutoffs: list[pd.Timestamp]) -> tuple[list, dict]:
        ok, failed = [], {}
        for c in cutoffs:
            env = self._get(ds, window, config, c)
            if env is None:
                raise ExperimentGuardError(f"{config.config_id}: forecast missing at {c} (phase not complete)")
            if "failure" in env:
                failed[c.isoformat()] = env["failure"]["cause"]
            else:
                ok.append(c)
        return ok, failed

    def score(self, ds: str, window: str, config: Config, cutoffs: list[pd.Timestamp], *,
              with_samples: bool = False) -> Scored:
        """Join targets to the verified forecasts of ``cutoffs`` (all must be valid forecasts)."""
        rc, frame = self.rc, self.market(ds).frame
        H, steps = rc["horizons"], int(rc["forecast_steps"])
        pts, act, trd, qs, smp = ({h: [] for h in H} for _ in range(5))
        anchors, diags, digests = [], [], []
        levels: tuple[float, ...] = ()
        expected = self.factory.expected_provider(config)
        for cutoff in cutoffs:
            if self._get(ds, window, config, cutoff) is None:
                raise ExperimentGuardError(f"{config.config_id}: no forecast at {cutoff}")
            res, env = self.store.load_result(self._binding(ds, window, config, cutoff), expected)
            if res is None:
                raise ExperimentGuardError(f"{config.config_id}: no valid forecast at {cutoff} in the scored population")
            tg = targets(frame, cutoff, steps)
            if not np.isclose(tg["anchor"], res.anchor_price, rtol=0, atol=1e-9 * tg["anchor"]):
                raise ExperimentGuardError(f"{config.config_id}: anchor mismatch at {cutoff}")
            point = res.quantiles[list(res.quantile_levels).index(0.5)] \
                if res.quantiles is not None and 0.5 in res.quantile_levels else res.point  # median vs median
            levels = tuple(res.quantile_levels)
            anchors.append(res.anchor_price)
            for h in H:
                pts[h].append(point[h - 1] / res.anchor_price - 1.0)
                act[h].append(tg["r_anchor"][h - 1])
                trd[h].append(tg["r_trade"][h - 1])
                if res.quantiles is not None:
                    qs[h].append(res.quantiles[:, h - 1] / res.anchor_price - 1.0)
                if with_samples and res.samples is not None:
                    smp[h].append(res.sample_close()[:, h - 1] / res.anchor_price - 1.0)
            diags.append({k: v for k, v in res.diagnostics.items() if isinstance(v, (int, float, str, bool))})
            digests.append({"record_sha256": env["record"]["record_sha256"],
                            "samples_sha256": env["record"].get("samples_sha256")})
        n = len(cutoffs)
        has_q = n > 0 and all(len(qs[h]) == n for h in H)
        has_s = with_samples and n > 0 and all(len(smp[h]) == n for h in H)
        return Scored(list(cutoffs), np.asarray(anchors), {h: np.asarray(pts[h]) for h in H},
                      {h: np.asarray(act[h]) for h in H}, {h: np.asarray(trd[h]) for h in H},
                      {h: np.asarray(qs[h]) for h in H} if has_q else None, levels,
                      {h: np.asarray(smp[h]) for h in H} if has_s else None, diags, digests)

    # ------------------------------------------------------------------ develop
    def develop(self) -> dict:
        self.preregistration()
        sel_path = self.out / "selection.json"
        if sel_path.exists():
            sel = _check_sealed(_read_json(sel_path), str(sel_path))
            if sel["spec_sha256"] != self.spec_sha:
                raise ExperimentGuardError("selection.json belongs to a different spec")
            return sel
        self.preflight("develop", list(self.rc.kronos["models"]))
        ds = self.rc["dataset_id"]
        self.populations()
        base = baseline_configs(self.rc)
        rw = base["random_walk"]
        candidates = [kronos_config(m, L, self.rc.kronos["primary_input_mode"]) for m, L in self.rc.candidates()]
        self._open_stage("development", [(ds, "development", c) for c in [rw] + candidates])
        self._run(ds, "development", rw, "development")
        for cfg in candidates:  # grouped by model: each model loaded once
            self._run(ds, "development", cfg, "development")
        self.factory.release()
        cutoffs = self.cutoffs(ds, "development")
        max_fail = int(np.floor(float(self.rc["acceptance"]["failure_rate_max"]) * len(cutoffs)))
        rw_ok, rw_failed = self.valid_cutoffs_of(ds, "development", rw, cutoffs)
        eligible, failures, common = [], {}, set(rw_ok)
        for cfg in candidates:
            ok, failed = self.valid_cutoffs_of(ds, "development", cfg, cutoffs)
            failures[cfg.config_id] = failed
            if len(failed) <= max_fail:
                eligible.append(cfg)
                common &= set(ok)
        if not eligible:
            raise ExperimentGuardError("INVALID: no eligible candidate on development")
        population = sorted(common)
        h = int(self.rc["primary_horizon"])
        rw_sc = self.score(ds, "development", rw, population)
        skills, meta, table = {}, {}, {}
        scored = {}
        for cfg in eligible:
            sc = self.score(ds, "development", cfg, population)
            scored[cfg.config_id] = sc
            skills[cfg.config_id] = fm.mae_skill(sc.errors(h), rw_sc.errors(h)) if population else None
            meta[cfg.config_id] = (cfg.model, cfg.lookback)
            table[cfg.config_id] = {"skill": skills[cfg.config_id], "mae": fm.mae(sc.errors(h)) if population else None,
                                    "failures": failures[cfg.config_id]}
        status, chosen, tie, mde = "SELECTED", None, None, None
        if len(population) < int(self.rc["acceptance"]["minimum_sample"]["development"]):
            status = "INCONCLUSIVE_DEVELOPMENT_SAMPLE"
        else:
            chosen, tie = select_configuration(skills, meta, tolerance=float(self.rc["selection"]["tie_tolerance"]),
                                               model_order=list(self.rc["selection"]["model_order"]))
            d = np.abs(rw_sc.errors(h)) - np.abs(scored[chosen].errors(h))
            p = self.rc["power"]
            mde = {w: fm.minimum_detectable_skill(d, fm.mae(rw_sc.errors(h)), len(self.cutoffs(ds, w)),
                                                  alpha=float(p["alpha"]), power=float(p["power"])) for w in EVAL_WINDOWS}
        rows = _rows(ds, "development", rw, rw_sc, set(population)) + \
            [r for cfg in eligible for r in _rows(ds, "development", cfg, scored[cfg.config_id], set(population))]
        dev_pred = self.out / "development_predictions.parquet"
        if not dev_pred.exists():
            _write_parquet(dev_pred, rows)
        selection = _sealed({
            "schema_version": REPORT_SCHEMA, "mode": self.mode, "spec_sha256": self.spec_sha, "status": status,
            "selected": None if chosen is None else {"config_id": chosen, "model": meta[chosen][0],
                                                     "lookback": meta[chosen][1],
                                                     "input_mode": self.rc.kronos["primary_input_mode"]},
            "rule": self.spec["selection"]["rule"], "tie": tie, "primary_horizon": h,
            "development_population": {"n": len(population), "data_valid": len(cutoffs), "random_walk_failures": rw_failed},
            "candidates": table, "ineligible": sorted(c.config_id for c in candidates if c not in eligible),
            "minimum_detectable_skill": mde, "development_predictions_sha256": _sha_file(dev_pred),
            "created_utc": _now(), "next": f"copy to {self.committed_selection.as_posix()} and commit before evaluate"})
        _write_json_new(sel_path, selection)
        self.log({"event": "selection", "status": status, "selected": chosen, "gpu": self.factory.gpu_snapshot()})
        return selection

    # ------------------------------------------------------------------ timestral (D8)
    def timestral_check(self) -> dict:
        path = self.out / "timestral_check.json"
        if path.exists():
            chk = _check_sealed(_read_json(path), str(path))
            if chk["spec_sha256"] != self.spec_sha:
                raise ExperimentGuardError("timestral_check.json belongs to a different spec")
            return chk
        t = self.rc["timestral"]
        archive, live = self.factory.timestral_archive(), self.factory.timestral_live()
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
                continue  # unpinned archive window: not a check window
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

    def _run_timestral(self, ds: str, window: str, config: Config, stage: str) -> dict:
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

        return self.run_forecasts(ds, window, config, stage, lambda: Combined())

    # ------------------------------------------------------------------ evaluate
    def evaluate(self) -> dict:
        self.preregistration()
        sel_path = self.out / "selection.json"
        if not sel_path.exists():
            raise ExperimentGuardError("evaluate requires selection.json from develop")
        selection = _check_sealed(_read_json(sel_path), str(sel_path))
        if selection["spec_sha256"] != self.spec_sha:
            raise ExperimentGuardError("selection.json belongs to a different spec")
        commit, _ = assert_committed_unchanged(self.repo_root, self.committed_selection, selection)
        done = self._verified_complete()
        if done is not None:
            return done
        self._discard_unfinished_finalisation()
        if selection["status"] != "SELECTED":
            return self._finalise({"outcome": "INCONCLUSIVE", "reason": selection["status"]}, [], selection, commit)
        k = self.rc.kronos
        sel = selection["selected"]
        selected = kronos_config(sel["model"], sel["lookback"], k["primary_input_mode"])
        self.preflight("evaluate", list(k["models"]))
        base = baseline_configs(self.rc)
        rw = base["random_walk"]
        ds, eth = self.rc["dataset_id"], self.rc["replication_dataset_id"]
        secondary = [kronos_config(sel["model"], sel["lookback"], m) for m in k["secondary_input_modes"]]
        controlled = [kronos_config(m, int(k["controlled_lookback"]), k["primary_input_mode"]) for m in k["models"]]
        others = [base["momentum"], base["empirical_returns"], base["timestral"]]
        extra = sorted({c.config_id: c for c in secondary + controlled if c.config_id != selected.config_id}.values(),
                       key=lambda c: (k["models"].index(c.model), c.lookback, c.input_mode))
        # 1. primary providers, then freeze the primary population (before any secondary provider)
        self._open_stage("evaluation_primary", [(ds, w, c) for w in EVAL_WINDOWS for c in (selected, rw)])
        primary_pop = {}
        for w in EVAL_WINDOWS:
            self._run(ds, w, selected, "evaluation_primary")
            self._run(ds, w, rw, "evaluation_primary")
            primary_pop[w] = self._freeze(ds, w, selected, rw, "primary")
        # 2. secondary providers
        self._open_stage("evaluation_secondary", [(ds, w, c) for w in EVAL_WINDOWS for c in extra + others])
        for w in EVAL_WINDOWS:
            for cfg in extra + others:
                self._run(ds, w, cfg, "evaluation_secondary")
        self.factory.release()
        # 3. replication on ETHUSDT (primary providers only)
        self._open_stage("replication", [(eth, w, c) for w in EVAL_WINDOWS for c in (selected, rw)])
        eth_pop = {}
        for w in EVAL_WINDOWS:
            self._run(eth, w, selected, "replication")
            self._run(eth, w, rw, "replication")
            eth_pop[w] = self._freeze(eth, w, selected, rw, "replication")
        self.factory.release()
        # 4. scoring: targets joined only now
        results, rows = self._score_all(selected, base, controlled, secondary, others, primary_pop, eth_pop)
        return self._finalise(results, rows, selection, commit)

    def _freeze(self, ds: str, window: str, selected: Config, rw: Config, name: str) -> dict:
        path = self.out / "populations" / ds / window / f"{name}_population.json"
        binding = {"spec_sha256": self.spec_sha, "dataset_id": ds, "window": window, "name": name,
                   "selected": selected.config_id, "reference": rw.config_id}
        if path.exists():
            pop = _check_sealed(_read_json(path), str(path))
            if pop.get("binding") != binding:
                raise ExperimentGuardError(f"{path}: population bound to {pop.get('binding')}, not to {binding}")
            return pop
        cutoffs = self.cutoffs(ds, window)
        sel_ok, sel_failed = self.valid_cutoffs_of(ds, window, selected, cutoffs)
        rw_ok, rw_failed = self.valid_cutoffs_of(ds, window, rw, cutoffs)
        population = sorted(set(sel_ok) & set(rw_ok))
        pop = _sealed({"binding": binding, "data_valid": len(cutoffs), "cutoffs": [c.isoformat() for c in population],
                       "failures": {selected.config_id: sel_failed, rw.config_id: rw_failed}, "frozen_utc": _now()})
        _write_json_new(path, pop)
        self.log({"event": f"{name}_population", "scope": f"{ds}/{window}", "n": len(population)})
        return pop

    def _score_all(self, selected, base, controlled, secondary, others, primary_pop, eth_pop) -> tuple[dict, list]:
        rc = self.rc
        ds, eth = rc["dataset_id"], rc["replication_dataset_id"]
        h0, max_rate = int(rc["primary_horizon"]), float(rc["acceptance"]["failure_rate_max"])
        rw = base["random_walk"]
        integrity, windows, rows = [], {}, []
        keys = family_keys(rc, selected, base)
        for w in EVAL_WINDOWS:
            pop = [pd.Timestamp(c) for c in primary_pop[w]["cutoffs"]]
            fails = primary_pop[w]["failures"][selected.config_id]
            if len(fails) > np.floor(max_rate * primary_pop[w]["data_valid"]):
                integrity.append(f"{w}: selected configuration failed on {len(fails)} of {primary_pop[w]['data_valid']} cutoffs")
            k_sc = self.score(ds, w, selected, pop, with_samples=True)
            rw_sc = self.score(ds, w, rw, pop)
            primary = window_primary(k_sc.errors(h0), rw_sc.errors(h0), rc)
            primary["exclusions"] = {"data_valid": primary_pop[w]["data_valid"], "primary_n": len(pop),
                                     "failures": primary_pop[w]["failures"]}
            secondary_out, sec_rows = self._secondary(ds, w, set(pop), pop, selected, base, controlled, secondary,
                                                      others, k_sc, keys)
            windows[w] = {"primary": primary, "secondary": secondary_out,
                          "diagnostics": self._diagnostics(ds, k_sc, rw_sc)}
            rows += _rows(ds, w, selected, k_sc, set(pop)) + _rows(ds, w, rw, rw_sc, set(pop)) + sec_rows
        outcome, reason = decide_outcome(windows["validation"]["primary"], windows["confirmation"]["primary"], rc,
                                         integrity=integrity)
        replication = {}
        rep_rate = float(rc["replication"]["failure_rate_max"])
        for w in EVAL_WINDOWS:
            pop = [pd.Timestamp(c) for c in eth_pop[w]["cutoffs"]]
            k_sc = self.score(eth, w, selected, pop)
            rw_sc = self.score(eth, w, rw, pop)
            res = window_primary(k_sc.errors(h0), rw_sc.errors(h0), rc)
            fails = eth_pop[w]["failures"][selected.config_id]
            res["failures"] = fails
            res["failure_rate_exceeded"] = len(fails) > np.floor(rep_rate * eth_pop[w]["data_valid"])
            res["data_valid"] = eth_pop[w]["data_valid"]
            replication[w] = res
            rows += _rows(eth, w, selected, k_sc, set(pop)) + _rows(eth, w, rw, rw_sc, set(pop))
        label, label_reason = replication_label(replication, rc)
        return ({"outcome": outcome, "reason": reason, "windows": windows,
                 "replication_ETHUSDT": {"label": label, "reason": label_reason, "windows": replication},
                 "labels": _labels(windows, rc)}, rows)

    def _secondary(self, ds, window, primary_set, pop, selected, base, controlled, secondary, others, k_sc, keys):
        rc = self.rc
        H, h0 = rc["horizons"], int(rc["primary_horizon"])
        max_fail = np.floor(float(rc["acceptance"]["failure_rate_max"]) * len(pop))
        rw = base["random_walk"]
        pops, rows, scored_cache = {}, [], {}

        def population(cfgs):
            keep, invalid, excluded = list(pop), [], {}
            for cfg in cfgs:
                ok, failed = self.valid_cutoffs_of(ds, window, cfg, pop)
                excluded[cfg.config_id] = failed
                if len(failed) > max_fail:
                    invalid.append(cfg.config_id)
                okset = set(ok)
                keep = [c for c in keep if c in okset]
            return keep, invalid, excluded

        def sc(cfg, keep):
            key = (cfg.config_id, tuple(keep))
            if key not in scored_cache:
                scored_cache[key] = self.score(ds, window, cfg, keep)
            return scored_cache[key]

        def dm(ref_loss, mod_loss, alternative):
            try:
                return fm.diebold_mariano(ref_loss, mod_loss, alternative=alternative,
                                          min_n=int(rc["acceptance"]["min_test_observations"])).to_dict()
            except fm.InsufficientSample as exc:
                return {"status": f"INSUFFICIENT: {exc}", "p_value": 1.0}

        fam = {"S1": {}, "S2": {}, "S3": {}, "S4": {}}
        timestral = base["timestral"]
        for ref in [rw, base["momentum"], base["empirical_returns"], timestral]:
            keep, invalid, excluded = population([selected, ref])
            pops[f"S1:{ref.config_id}"] = {"n": len(keep), "invalid": invalid, "excluded": excluded}
            if invalid:
                continue
            a, b = sc(selected, keep), sc(ref, keep)
            for h in H:
                if ref is rw and h == h0:
                    continue
                fam["S1"][f"{ref.config_id}@h{h}"] = {"skill": fm.mae_skill(a.errors(h), b.errors(h)),
                                                      "dm": dm(np.abs(b.errors(h)), np.abs(a.errors(h)), "greater")}
        emp = base["empirical_returns"]
        keep, invalid, excluded = population([selected, emp])
        pops["S2"] = {"n": len(keep), "invalid": invalid, "excluded": excluded}
        if not invalid and keep:
            a, b = sc(selected, keep), sc(emp, keep)
            for h in H:
                la = fm.pinball_per_obs(a.quantile_return[h], a.actual_return[h], a.levels)
                lb = fm.pinball_per_obs(b.quantile_return[h], b.actual_return[h], b.levels)
                fam["S2"][f"pinball@h{h}"] = {"skill": 1 - la.mean() / lb.mean() if lb.mean() else None,
                                              "dm": dm(lb, la, "greater")}
        close_only = next((c for c in secondary if c.input_mode == "close_only"), None)
        for cfg in [c for c in secondary if c is not close_only] + [selected]:
            if close_only is None:
                break
            keep, invalid, excluded = population([cfg, close_only])
            pops[f"S3:{cfg.config_id}"] = {"n": len(keep), "invalid": invalid, "excluded": excluded}
            if invalid or not keep:
                continue
            a, b = sc(cfg, keep), sc(close_only, keep)
            fam["S3"][f"{cfg.input_mode}_vs_close_only@h{h0}"] = {
                "skill": fm.mae_skill(a.errors(h0), b.errors(h0)),
                "dm": dm(np.abs(b.errors(h0)), np.abs(a.errors(h0)), "two-sided")}
        common = (0.1, 0.5, 0.9)
        for cfg in controlled:
            keep, invalid, excluded = population([cfg, timestral])
            pops[f"S4:{cfg.config_id}"] = {"n": len(keep), "invalid": invalid, "excluded": excluded}
            if invalid or not keep:
                continue
            a, b = sc(cfg, keep), sc(timestral, keep)
            ia = [list(a.levels).index(q) for q in common]
            for h in H:
                fam["S4"][f"{cfg.model}_mae@h{h}"] = {"skill": fm.mae_skill(a.errors(h), b.errors(h)),
                                                      "dm": dm(np.abs(b.errors(h)), np.abs(a.errors(h)), "two-sided")}
                la = fm.pinball_per_obs(a.quantile_return[h][:, ia], a.actual_return[h], common)
                lb = fm.pinball_per_obs(b.quantile_return[h], b.actual_return[h], common)
                fam["S4"][f"{cfg.model}_pinball@h{h}"] = {"skill": 1 - la.mean() / lb.mean() if lb.mean() else None,
                                                          "dm": dm(lb, la, "two-sided")}
        families = {name: apply_holm(fam[name], keys[name]) for name in fam}
        # predictions of every secondary provider on its valid primary cutoffs
        for cfg in {c.config_id: c for c in secondary + controlled + others}.values():
            if cfg.config_id == selected.config_id:
                continue
            ok, _ = self.valid_cutoffs_of(ds, window, cfg, pop)
            rows += _rows(ds, window, cfg, sc(cfg, ok), primary_set)
        cov = {}
        if k_sc.quantile_return is not None:
            lv = list(k_sc.levels)
            for h in H:
                for lo, hi in ((0.10, 0.90), (0.05, 0.95)):
                    q = k_sc.quantile_return[h]
                    cov[f"h{h}:{lo:.2f}-{hi:.2f}"] = fm.coverage(q[:, lv.index(lo)], q[:, lv.index(hi)],
                                                                 k_sc.actual_return[h])
        emp_ok, _ = self.valid_cutoffs_of(ds, window, emp, pop)
        return ({"families": families, "populations": pops, "coverage": cov,
                 "empirical_baseline": self._empirical_probabilistic(ds, window, emp, emp_ok)}, rows)

    def _empirical_probabilistic(self, ds: str, window: str, emp: Config, cutoffs: list) -> dict:
        """CRPS of the empirical baseline from its context returns and its up-frequency Brier (spec metrics)."""
        rc, frame = self.rc, self.market(ds).frame
        out = {}
        if not cutoffs:
            return out
        sc = self.score(ds, window, emp, cutoffs)
        for h in rc["horizons"]:
            samples = [context_returns(frame, c, emp.lookback, h) for c in cutoffs]
            width = min(len(s) for s in samples)
            matrix = np.vstack([s[-width:] for s in samples])
            up = (matrix > 0).mean(axis=1)
            outcome = (sc.actual_return[h] > 0).astype(float)
            out[f"h{h}"] = {"crps": float(np.mean(fm.crps_samples(matrix, sc.actual_return[h]))),
                            "brier_up_context_frequency": fm.brier(up, outcome),
                            "brier_up_constant_0.5": fm.brier(np.full(len(up), 0.5), outcome), "n": len(cutoffs)}
        return out

    def _diagnostics(self, ds: str, k_sc: Scored, rw_sc: Scored) -> dict:
        rc = self.rc
        out = {"per_horizon": {}}
        for h in rc["horizons"]:
            gap = k_sc.actual_return[h] - k_sc.trade_return[h]
            entry = {"mae_return_kronos": fm.mae(k_sc.errors(h)) if k_sc.cutoffs else None,
                     "mae_price_kronos": float(np.mean(np.abs(k_sc.errors(h)) * k_sc.anchors)) if k_sc.cutoffs else None,
                     "rmse_return_kronos": fm.rmse(k_sc.errors(h)) if k_sc.cutoffs else None,
                     "mae_return_rw": fm.mae(rw_sc.errors(h)) if rw_sc.cutoffs else None,
                     "mae_price_rw": float(np.mean(np.abs(rw_sc.errors(h)) * rw_sc.anchors)) if rw_sc.cutoffs else None,
                     "directional_vs_anchor": fm.directional_accuracy(k_sc.point_return[h], k_sc.actual_return[h]),
                     "directional_vs_tradable": fm.directional_accuracy(k_sc.point_return[h], k_sc.trade_return[h]),
                     "anchor_minus_tradable": {"mean": float(np.mean(gap)), "std": float(np.std(gap)),
                                               "p05": float(np.quantile(gap, 0.05)), "p95": float(np.quantile(gap, 0.95))}
                     if gap.size else None}
            if k_sc.samples_return is not None and k_sc.cutoffs:
                s = k_sc.samples_return[h]
                up = (s > 0).mean(axis=1)
                outcome = (k_sc.actual_return[h] > 0).astype(float)
                entry.update({"crps_kronos": float(np.mean(fm.crps_samples(s, k_sc.actual_return[h]))),
                              "pit_kronos": fm.pit_histogram(s, k_sc.actual_return[h]),
                              "brier_up_kronos_empirical": fm.brier(up, outcome),
                              "reliability_up_kronos": fm.reliability(up, outcome)})
            out["per_horizon"][str(h)] = entry
        geo = [d.get("path_bar_geometry_violation_rate") for d in k_sc.diagnostics
               if d.get("path_bar_geometry_violation_rate") is not None]
        out["ohlc_geometry_violation_rate_mean"] = float(np.mean(geo)) if geo else None
        return out

    # ------------------------------------------------------------------ finalisation (R58)
    def _verified_complete(self) -> dict | None:
        done_path = self.out / "COMPLETE.json"
        if not done_path.exists():
            return None
        done = _check_sealed(_read_json(done_path), str(done_path))
        manifest = _check_sealed(_read_json(self.out / "manifest.json"), "manifest.json")
        if _sha_file(self.out / "manifest.json") != done["manifest_file_sha256"]:
            raise ExperimentGuardError("manifest.json differs from the one sealed by COMPLETE.json")
        for rel, digest in manifest["files"].items():
            path = self.out / rel
            if not path.is_file() or _sha_file(path) != digest:
                raise ExperimentGuardError(f"completed run altered: {rel}")
        return _check_sealed(_read_json(self.out / "report.json"), "report.json")

    def _discard_unfinished_finalisation(self) -> None:
        present = [n for n in FINAL_ARTIFACTS if (self.out / n).exists()]
        present += [p.name for p in self.out.glob("*.tmp")]
        if present:
            for name in present:
                (self.out / name).unlink()
            self.log({"event": "finalisation_restart", "discarded": present})

    def _finalise(self, results: dict, rows: list, selection: dict, commit: str) -> dict:
        _write_parquet(self.out / "predictions.parquet", rows)
        report = _sealed({"schema_version": REPORT_SCHEMA, "experiment_id": self.spec.get("experiment_id"),
                          "mode": self.mode, "spec_sha256": self.spec_sha, "selection_sha256": selection["sha256"],
                          "selection_commit": commit, "executable_sha256": executable_digest()["sha256"],
                          "predictions_sha256": _sha_file(self.out / "predictions.parquet"),
                          "created_utc": _now(), **_jsonable(results)})
        _write_json_new(self.out / "report.json", report)
        windows = report.get("windows") or {}
        extracts = {
            "metrics.json": {w: {"primary": d.get("primary"), "per_horizon": (d.get("diagnostics") or {}).get("per_horizon")}
                             for w, d in windows.items()},
            "calibration.json": {w: {"coverage": (d.get("secondary") or {}).get("coverage"),
                                     "empirical_baseline": (d.get("secondary") or {}).get("empirical_baseline"),
                                     "ohlc_geometry_violation_rate_mean":
                                         (d.get("diagnostics") or {}).get("ohlc_geometry_violation_rate_mean")}
                                 for w, d in windows.items()},
            "statistical_tests.json": {w: {"primary_dm": (d.get("primary") or {}).get("dm"),
                                           "primary_bounds": (d.get("primary") or {}).get("bounds"),
                                           "families": (d.get("secondary") or {}).get("families"),
                                           "populations": (d.get("secondary") or {}).get("populations")}
                                       for w, d in windows.items()},
        }
        for name, body in extracts.items():
            _write_json_new(self.out / name, _sealed({"report_sha256": report["sha256"], "windows": body}))
        files = sorted(p for p in self.out.rglob("*") if p.is_file()
                       and p.name not in ("manifest.json", "COMPLETE.json", "run-log.jsonl", "budget.json")
                       and not p.name.endswith(".tmp"))
        manifest = _sealed({"spec_sha256": self.spec_sha, "files": {p.relative_to(self.out).as_posix(): _sha_file(p)
                                                                    for p in files}})
        _write_json_new(self.out / "manifest.json", manifest)
        _write_json_new(self.out / "COMPLETE.json", _sealed({"report_sha256": report["sha256"],
                                                             "manifest_file_sha256": _sha_file(self.out / "manifest.json"),
                                                             "completed_utc": _now()}))
        self.log({"event": "report", "outcome": report.get("outcome"), "gpu": self.factory.gpu_snapshot()})
        return report


PREDICTION_LEVELS = (0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95)


def _rows(ds: str, window: str, cfg: Config, sc: Scored, primary: set) -> list[dict]:
    out = []
    for i, c in enumerate(sc.cutoffs):
        for h, values in sc.point_return.items():
            row = {"dataset_id": ds, "window": window, "config_id": cfg.config_id, "kind": cfg.kind, "cutoff": c,
                   "horizon": h, "anchor": float(sc.anchors[i]), "forecast_return": float(values[i]),
                   "actual_return": float(sc.actual_return[h][i]), "tradable_return": float(sc.trade_return[h][i]),
                   "in_primary_population": c in primary, "record_sha256": sc.digests[i]["record_sha256"],
                   "samples_sha256": sc.digests[i]["samples_sha256"]}
            for q in PREDICTION_LEVELS:
                v = np.nan
                if sc.quantile_return is not None and q in sc.levels:
                    v = float(sc.quantile_return[h][i][list(sc.levels).index(q)])
                row[f"q{q:.2f}_return"] = v
            out.append(row)
    return out


def _write_parquet(path: Path, rows: list[dict]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    pd.DataFrame(rows).to_parquet(tmp, index=False)
    os.replace(tmp, path)


def _labels(windows: dict, rc: RunConfig) -> dict:
    lo80, hi80 = rc["h2"]["coverage_80"]
    lo90, hi90 = rc["h2"]["coverage_90"]
    alpha, h0 = float(rc["acceptance"]["alpha"]), int(rc["primary_horizon"])
    support = {}
    for w, data in windows.items():
        sec = data["secondary"]
        c80, c90 = sec["coverage"].get(f"h{h0}:0.10-0.90"), sec["coverage"].get(f"h{h0}:0.05-0.95")
        pin = sec["families"]["S2"].get(f"pinball@h{h0}")
        support[w] = bool(c80 and c90 and lo80 <= c80["coverage"] <= hi80 and lo90 <= c90["coverage"] <= hi90
                          and pin and pin.get("skill") is not None and pin["skill"] > 0 and pin["p_holm"] < alpha)
    h2 = "SUPPORTED" if all(support.values()) else "NOT_SUPPORTED" if not any(support.values()) else "MIXED"
    s3 = windows["confirmation"]["secondary"]["families"]["S3"].get(f"ohlcv_vs_close_only@h{h0}")
    if s3 is None or s3.get("status") == "NOT_RUN":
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
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return value


# =========================================================================== status and CLI

def status(spec_path: str | Path, output_dir: str | Path | None = None, repo_root: str | Path = ".") -> dict:
    """Read-only summary; works on a DRAFT spec and never reads market data."""
    root = Path(repo_root)
    spec, sha = load_spec(resolve_in_repo(root, spec_path), require_preregistered=False)
    out = Path(output_dir) if output_dir is not None else root / DEFAULT_OUTPUT
    files = {name: (out / name).exists() for name in ("preregistration.json", "populations.json", "selection.json",
                                                       "report.json", "COMPLETE.json")}
    return {"experiment_id": spec.get("experiment_id"), "status": spec.get("status"), "spec_sha256": sha,
            "executable_sha256": executable_digest()["sha256"], "register_present": (root / REGISTER_PATH).exists(),
            "output_dir": str(out), "artifacts": files, "runnable": spec.get("status") == "PREREGISTERED"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E06 Kronos zero-shot experiment runner")
    parser.add_argument("phase", choices=("status", "register", "develop", "evaluate", "authorize-budget"))
    parser.add_argument("--spec", required=True)
    parser.add_argument("--output-dir")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--approved-by", help="register: who approves the preregistration")
    parser.add_argument("--stage", help="authorize-budget: paused stage")
    parser.add_argument("--extra-hours", type=float, help="authorize-budget: extra provider hours")
    parser.add_argument("--by", help="authorize-budget: who authorises")
    parser.add_argument("--reason", help="authorize-budget: why")
    args = parser.parse_args(argv)
    root = Path(args.repo_root)
    try:
        if args.phase == "status":
            print(json.dumps(status(args.spec, args.output_dir, root), indent=2))
            return 0
        if args.phase == "register":
            if not args.approved_by:
                raise ExperimentGuardError("register needs --approved-by")
            reg = build_register(args.spec, approved_by=args.approved_by, repo_root=root)
            _write_json_new(root / REGISTER_PATH, reg)
            print(json.dumps(reg, indent=2))
            print(f"commit {REGISTER_PATH.as_posix()}: the commit is the approval", file=sys.stderr)
            return 0
        if args.phase == "authorize-budget":
            spec, _ = load_spec(resolve_in_repo(root, args.spec))
            out = Path(args.output_dir) if args.output_dir else root / DEFAULT_OUTPUT
            budget = Budget(out / "budget.json", run_config(spec), lambda e: None)
            budget.authorize(args.stage, float(args.extra_hours or 0), args.by or "", args.reason or "")
            print(json.dumps(budget.state, indent=2))
            return 0
        exp = Experiment(args.spec, repo_root=root, output_dir=args.output_dir)
        result = exp.develop() if args.phase == "develop" else exp.evaluate()
        print(json.dumps({k: result.get(k) for k in ("status", "selected", "outcome", "reason", "sha256")}, indent=2))
        return 0
    except ExperimentGuardError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
