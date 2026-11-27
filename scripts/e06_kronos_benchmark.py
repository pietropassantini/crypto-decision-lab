"""E06 CP-E06.1: technical benchmark of the pinned Kronos runtime on SYNTHETIC data.

No market data is read: the input is a seeded geometric random walk with
synthetic OHLCV on a fixed synthetic calendar.  The experimental windows of
E06 are never touched.

Measures, per (model, lookback, sample_count): latency, throughput, RAM (RSS),
CUDA allocated/reserved peak, non-finite output, OHLC consistency of the
forecast, reproducibility with a fixed seed, sensitivity to the seed and, when
both devices are requested, the CPU/GPU difference of greedy decoding.

Usage (Sirio, GPU):
    HF_HOME=var/hf-home python scripts/e06_kronos_benchmark.py --device cuda \
        --output var/e06/benchmark-sirio-cuda.json
Smoke on CPU:
    python scripts/e06_kronos_benchmark.py --device cpu --profile cpu-smoke \
        --output var/e06/benchmark-cpu-smoke.json
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

REPO = Path(__file__).resolve().parents[1]
os.environ.setdefault("HF_HOME", str(REPO / "var" / "hf-home"))
sys.path.insert(0, str(REPO / "src"))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from crypto_decision_lab import kronos_runtime as kr  # noqa: E402

SCHEMA = "cdl.e06.runtime_benchmark.v1"
SYNTHETIC_START = pd.Timestamp("2000-01-03 00:00", tz="UTC")  # fixed synthetic calendar, never market data
PROFILES = {
    # Full grid, meant for the GPU on Sirio.
    "full": {"models": ["mini", "small", "base"], "lookbacks": [128, 256, 512], "samples": [1, 8, 32, 64],
             "pred_len": 24, "repeats": 3},
    # Reduced grid for a CPU smoke test.
    "cpu-smoke": {"models": ["mini", "small", "base"], "lookbacks": [128, 512], "samples": [1, 8],
                  "pred_len": 24, "repeats": 2},
}


def synthetic_ohlcv(n: int, seed: int = 20261127) -> pd.DataFrame:
    """Seeded hourly OHLCV with valid bar geometry (low <= open, close <= high)."""

    rng = np.random.default_rng(seed)
    log_ret = rng.normal(0.0, 0.006, n)
    close = 50_000.0 * np.exp(np.cumsum(log_ret))
    open_ = np.concatenate([[50_000.0], close[:-1]])
    spread = np.abs(rng.normal(0.0, 0.003, n)) * close
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    volume = rng.lognormal(6.5, 0.5, n)
    amount = volume * (open_ + high + low + close) / 4.0
    ts = pd.date_range(SYNTHETIC_START, periods=n, freq="h")
    return pd.DataFrame({"timestamp": ts, "open": open_, "high": high, "low": low, "close": close,
                         "volume": volume, "amount": amount})


def _rss_mb() -> float | None:
    try:
        import psutil
    except ImportError:
        return None
    return psutil.Process().memory_info().rss / 2**20


def _gpu_snapshot() -> dict | None:
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        gpus = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,memory.used,driver_version",
                               "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20).stdout
        procs = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
                                "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": str(exc)}
    return {"gpus": [line.strip() for line in gpus.splitlines() if line.strip()],
            "compute_processes": [line.strip() for line in procs.splitlines() if line.strip()]}


def _is_oom(exc: BaseException) -> bool:
    import torch

    return isinstance(exc, torch.cuda.OutOfMemoryError) or "out of memory" in str(exc).lower()


def _forecast(loaded, frame: pd.DataFrame, lookback: int, pred_len: int, *, seed: int, sample_count: int,
              T: float = 1.0, top_k: int = 0, top_p: float = 0.9) -> pd.DataFrame:
    context = frame.iloc[:lookback]
    future_ts = frame["timestamp"].iloc[lookback:lookback + pred_len].reset_index(drop=True)
    if len(future_ts) != pred_len:
        raise ValueError("synthetic frame too short for lookback + pred_len")
    kr.seed_everything(seed)
    return loaded.predictor.predict(
        df=context[["open", "high", "low", "close", "volume", "amount"]].reset_index(drop=True),
        x_timestamp=context["timestamp"].reset_index(drop=True), y_timestamp=future_ts,
        pred_len=pred_len, T=T, top_k=top_k, top_p=top_p, sample_count=sample_count, verbose=False)


def _sync(device: str) -> None:
    import torch

    if device.startswith("cuda"):
        torch.cuda.synchronize()


def _output_checks(pred: pd.DataFrame) -> dict:
    values = pred[["open", "high", "low", "close", "volume", "amount"]].to_numpy(dtype=float)
    finite = bool(np.isfinite(values).all())
    o, h, l, c = (pred[col].to_numpy(dtype=float) for col in ("open", "high", "low", "close"))
    geometry = (h >= np.maximum(o, c)) & (l <= np.minimum(o, c)) & (l > 0)
    return {"finite": finite, "rows": int(len(pred)),
            "ohlc_geometry_violation_rate": float(1.0 - geometry.mean()),
            "nonpositive_price_rows": int(((pred[["open", "high", "low", "close"]] <= 0).any(axis=1)).sum())}


def bench_model(model_key: str, device: str, profile: dict, frame: pd.DataFrame, seed: int) -> dict:
    import torch

    result: dict = {"model": model_key, "device": device, "cells": []}
    if device.startswith("cuda"):
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()
    rss_before = _rss_mb()
    try:
        loaded = kr.load_kronos(model_key, device=device)
    except Exception as exc:  # recorded, never hidden
        result.update({"status": "OOM" if _is_oom(exc) else "LOAD_ERROR", "error": repr(exc)})
        return result
    result.update({"status": "OK", "load_seconds": loaded.load_seconds, "provenance": loaded.provenance,
                   "rss_mb_before_load": rss_before, "rss_mb_after_load": _rss_mb()})
    if device.startswith("cuda"):
        result["cuda_allocated_mb_after_load"] = torch.cuda.memory_allocated() / 2**20
    pred_len = profile["pred_len"]
    for lookback in profile["lookbacks"]:
        if lookback > loaded.spec.max_context:
            result["cells"].append({"lookback": lookback, "status": "SKIPPED_CONTEXT",
                                    "max_context": loaded.spec.max_context})
            continue
        for samples in profile["samples"]:
            cell = {"lookback": lookback, "sample_count": samples, "pred_len": pred_len}
            if device.startswith("cuda"):
                torch.cuda.reset_peak_memory_stats()
            try:
                _forecast(loaded, frame, lookback, pred_len, seed=seed, sample_count=samples)  # warm-up
                _sync(device)
                times, preds = [], []
                for _ in range(profile["repeats"]):
                    start = time.perf_counter()
                    preds.append(_forecast(loaded, frame, lookback, pred_len, seed=seed, sample_count=samples))
                    _sync(device)
                    times.append(time.perf_counter() - start)
                other = _forecast(loaded, frame, lookback, pred_len, seed=seed + 1, sample_count=samples)
            except Exception as exc:
                cell.update({"status": "OOM" if _is_oom(exc) else "ERROR", "error": repr(exc)})
                if device.startswith("cuda"):
                    torch.cuda.empty_cache()
                result["cells"].append(cell)
                continue
            ref = preds[0]["close"].to_numpy(dtype=float)
            same_seed = max(float(np.max(np.abs(p["close"].to_numpy(dtype=float) - ref))) for p in preds)
            anchor = float(frame["close"].iloc[lookback - 1])
            median = float(np.median(times))
            cell.update({
                "status": "OK",
                "seconds_per_forecast": {"median": median, "min": float(min(times)), "max": float(max(times))},
                "forecasts_per_second": 1.0 / median,
                "paths_per_second": samples / median,
                "rss_mb": _rss_mb(),
                "checks": _output_checks(preds[0]),
                "same_seed_max_abs_close_diff": same_seed,
                "same_seed_max_rel_close_diff": same_seed / anchor,
                "other_seed_max_rel_close_diff": float(np.max(np.abs(other["close"].to_numpy(dtype=float) - ref)))
                / anchor,
            })
            if device.startswith("cuda"):
                cell["cuda_peak_allocated_mb"] = torch.cuda.max_memory_allocated() / 2**20
                cell["cuda_peak_reserved_mb"] = torch.cuda.max_memory_reserved() / 2**20
            result["cells"].append(cell)
            print(f"{model_key} L={lookback} S={samples}: {median:.3f}s", flush=True)
    del loaded
    if device.startswith("cuda"):
        torch.cuda.empty_cache()
    return result


def cpu_gpu_greedy(model_key: str, frame: pd.DataFrame, lookback: int, pred_len: int) -> dict:
    """Greedy decoding (top_k=1) removes sampling: the residual difference is numerical."""

    out = {}
    for device in ("cpu", "cuda"):
        loaded = kr.load_kronos(model_key, device=device)
        out[device] = _forecast(loaded, frame, lookback, pred_len, seed=0, sample_count=1, top_k=1, top_p=1.0)
        del loaded
    diff = np.abs(out["cpu"]["close"].to_numpy(dtype=float) - out["cuda"]["close"].to_numpy(dtype=float))
    anchor = float(frame["close"].iloc[lookback - 1])
    return {"model": model_key, "lookback": lookback, "pred_len": pred_len,
            "max_abs_close_diff": float(diff.max()), "max_rel_close_diff": float(diff.max() / anchor),
            "first_divergent_step": int(np.argmax(diff > 1e-6 * anchor)) if (diff > 1e-6 * anchor).any() else None}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--device", default="cpu", help="cpu, cuda or cuda:N")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="full")
    parser.add_argument("--models", help="comma-separated subset of mini,small,base")
    parser.add_argument("--lookbacks", help="comma-separated lookbacks overriding the profile")
    parser.add_argument("--samples", help="comma-separated sample counts overriding the profile")
    parser.add_argument("--seed", type=int, default=123)
    parser.add_argument("--threads", type=int, help="torch CPU threads (default: torch default)")
    parser.add_argument("--cpu-gpu-check", action="store_true", help="also compare greedy CPU vs GPU output")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)

    import torch

    output = Path(args.output)
    if output.exists():
        raise SystemExit(f"refusing to overwrite {output}")
    if args.device.startswith("cuda") and not torch.cuda.is_available():
        raise SystemExit("CUDA requested but not available")
    if args.threads:
        torch.set_num_threads(args.threads)
    profile = dict(PROFILES[args.profile])
    if args.models:
        profile["models"] = [m.strip() for m in args.models.split(",")]
    if args.lookbacks:
        profile["lookbacks"] = [int(v) for v in args.lookbacks.split(",")]
    if args.samples:
        profile["samples"] = [int(v) for v in args.samples.split(",")]
    frame = synthetic_ohlcv(max(profile["lookbacks"]) + profile["pred_len"] + 1)
    report = {
        "schema_version": SCHEMA,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "data": "SYNTHETIC seeded random walk (seed 20261127), synthetic calendar from 2000-01-03; no market data",
        "profile": args.profile, "grid": profile, "seed": args.seed,
        "sampling": {"T": 1.0, "top_k": 0, "top_p": 0.9},
        "environment": kr.environment(),
        "gpu_before": _gpu_snapshot(),
        "models": [bench_model(m, args.device, profile, frame, args.seed) for m in profile["models"]],
        "gpu_after": _gpu_snapshot(),
    }
    if args.cpu_gpu_check and torch.cuda.is_available():
        report["cpu_gpu_greedy"] = [cpu_gpu_greedy(m, frame, min(256, kr.MODELS[m].max_context), 24)
                                    for m in profile["models"]]
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(output.suffix + ".tmp")
    tmp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")  # LF: same sha256 on every OS
    os.replace(tmp, output)
    print(f"written {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
