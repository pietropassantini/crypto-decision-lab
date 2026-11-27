"""E06 CP-E06.1: pinned, verifiable Kronos runtime.

Kronos is not a dependency of the platform core.  This module imports only the
standard library at import time; ``torch``, ``huggingface_hub`` and the Kronos
source tree are imported lazily by :func:`load_kronos`.

Everything that can change a forecast is pinned and verified before use:

* the Kronos source tree: a git checkout at :data:`KRONOS_COMMIT` with a clean
  working tree (no local edits to the model code);
* model and tokenizer weights: Hugging Face revisions and the SHA-256 of every
  ``model.safetensors`` / ``config.json`` (:data:`WEIGHTS`);
* the context limit of each model (:data:`MODELS`), passed explicitly because
  upstream ``KronosPredictor`` defaults to 512 for every model.

A mismatch is a hard failure (:class:`KronosRuntimeError`), never a warning.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
from typing import Any

KRONOS_REPO = "https://github.com/shiyu-coder/Kronos"
KRONOS_COMMIT = "67b630e67f6a18c9e9be918d9b4337c960db1e9a"
KRONOS_TREE = "2a7aada0cadce7cab6071b9bf4fdd55216dcb16e"
DEFAULT_KRONOS_ROOT = Path("var/vendor/kronos")
DEFAULT_HF_HOME = Path("var/hf-home")

# SHA-256 of the files fetched at the pinned revisions (CP-E06.1, 2026-11-27).
WEIGHTS: dict[str, dict[str, Any]] = {
    "NeoQuasar/Kronos-mini": {
        "revision": "f4e68697d9d5aed55cef5c96aabc3376bcad9f81",
        "sha256": {
            "config.json": "70daca2cb11e3a979dd6b8ac12ee08e2aace877acf28f5b8dfb4fe5609736201",
            "model.safetensors": "a7d5f37e2e9fbd9891f7d7d4f72574512dd1f704fee14223e0a8cd0fbf54197c",
        },
    },
    "NeoQuasar/Kronos-small": {
        "revision": "901c26c1332695a2a8f243eb2f37243a37bea320",
        "sha256": {
            "config.json": "5e0f6a605d5f81b5c9b559fe5cf716a1acb041c744e6f41bd05b097b7a685396",
            "model.safetensors": "b082dfcbd8e8c142a725c8bbb99781802f38fec81210e13479effb32b3c3e020",
        },
    },
    "NeoQuasar/Kronos-base": {
        "revision": "2b554741eca47781b64468546e77fef3e85130e6",
        "sha256": {
            "config.json": "77ebc3038b647709b92be002f801d72e1a385f4c8c2c5aa1cc6cf21fcfe44eb2",
            "model.safetensors": "abff193acab6db1a0368e9773e75799d11403b6d054ee6d5f0a11aeabc5f4b83",
        },
    },
    "NeoQuasar/Kronos-Tokenizer-base": {
        "revision": "0e0117387f39004a9016484a186a908917e22426",
        "sha256": {
            "config.json": "2366e7ccfec76cbc19cf3c4c1b9c5d901be336ca1e83f2d2292c9bff381b77a2",
            "model.safetensors": "59d85f6af76a2c3b8240ea06cb21db4213b4eeca053f246b23e29cf832fc6bee",
        },
    },
    "NeoQuasar/Kronos-Tokenizer-2k": {
        "revision": "26966d0035065a0cae0ebad7af8ece35bc1fb51c",
        "sha256": {
            "config.json": "0b30a443affb03e05a876a083857de9164f899feb7b4d261da02c485c9a3e3b6",
            "model.safetensors": "b97ec46b3b72160509e289183eaf7bdf5f0dac5bb9b49522f6d46638a99a8717",
        },
    },
}


@dataclass(frozen=True)
class ModelSpec:
    key: str
    model_repo: str
    tokenizer_repo: str
    max_context: int
    parameters: int  # from the safetensors header of the pinned revision (upstream model card)


MODELS: dict[str, ModelSpec] = {
    "mini": ModelSpec("mini", "NeoQuasar/Kronos-mini", "NeoQuasar/Kronos-Tokenizer-2k", 2048, 4_108_192),
    "small": ModelSpec("small", "NeoQuasar/Kronos-small", "NeoQuasar/Kronos-Tokenizer-base", 512, 24_741_696),
    "base": ModelSpec("base", "NeoQuasar/Kronos-base", "NeoQuasar/Kronos-Tokenizer-base", 512, 102_311_008),
}


class KronosRuntimeError(RuntimeError):
    """The Kronos runtime differs from the pinned, verified one."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _git(root: Path, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise KronosRuntimeError(f"cannot inspect Kronos checkout {root}: {exc}") from exc
    return out.stdout.strip()


def verify_checkout(root: str | Path = DEFAULT_KRONOS_ROOT) -> dict[str, str]:
    """The Kronos tree must be the pinned commit with no local modification."""

    root = Path(root).resolve()
    if not (root / "model" / "kronos.py").is_file():
        raise KronosRuntimeError(f"Kronos source not found under {root} (clone {KRONOS_REPO} at {KRONOS_COMMIT})")
    head = _git(root, "rev-parse", "HEAD")
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    if head != KRONOS_COMMIT or tree != KRONOS_TREE:
        raise KronosRuntimeError(f"Kronos checkout is {head} (tree {tree}); pinned {KRONOS_COMMIT} (tree {KRONOS_TREE})")
    dirty = _git(root, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        raise KronosRuntimeError(f"Kronos checkout has local modifications:\n{dirty}")
    return {"commit": head, "tree": tree, "root": str(root)}


def verify_weight_dir(repo: str, directory: str | Path) -> dict[str, str]:
    """Check every pinned file of ``repo`` inside ``directory``; return observed digests."""

    if repo not in WEIGHTS:
        raise KronosRuntimeError(f"unpinned weights repository: {repo}")
    observed = {}
    for name, expected in WEIGHTS[repo]["sha256"].items():
        path = Path(directory) / name
        if not path.is_file():
            raise KronosRuntimeError(f"{repo}: missing {name} in {directory}")
        digest = sha256_file(path)
        if digest != expected:
            raise KronosRuntimeError(f"{repo}: {name} sha256 {digest} differs from pinned {expected}")
        observed[name] = digest
    return observed


def _resolve_weights(repo: str, *, offline: bool) -> Path:
    from huggingface_hub import snapshot_download

    path = snapshot_download(repo, revision=WEIGHTS[repo]["revision"], local_files_only=offline,
                             allow_patterns=list(WEIGHTS[repo]["sha256"]))
    return Path(path)


def environment() -> dict[str, Any]:
    """Runtime metadata recorded with every benchmark and forecast run."""

    info: dict[str, Any] = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "processor": platform.processor() or platform.machine(),
        "cpu_count": os.cpu_count(),
    }
    try:
        import torch

        info.update({
            "torch": torch.__version__,
            "torch_threads": torch.get_num_threads(),
            "cuda_available": bool(torch.cuda.is_available()),
            "cuda_version": torch.version.cuda,
            "cudnn": torch.backends.cudnn.version() if torch.backends.cudnn.is_available() else None,
            "gpus": [torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())],
        })
    except ImportError:
        info["torch"] = None
    for module in ("numpy", "pandas", "einops", "huggingface_hub", "safetensors"):
        try:
            info[module] = __import__(module).__version__
        except ImportError:
            info[module] = None
    return info


@dataclass
class LoadedKronos:
    spec: ModelSpec
    predictor: Any
    device: str
    load_seconds: float
    provenance: dict[str, Any]


def load_kronos(model_key: str, *, device: str = "cpu", kronos_root: str | Path = DEFAULT_KRONOS_ROOT,
                offline: bool = True, clip: float = 5.0) -> LoadedKronos:
    """Verify source and weights, then build a ``KronosPredictor`` in eval mode."""

    if model_key not in MODELS:
        raise KronosRuntimeError(f"unknown Kronos model {model_key!r}; choose from {sorted(MODELS)}")
    spec = MODELS[model_key]
    checkout = verify_checkout(kronos_root)
    started = time.perf_counter()
    model_dir = _resolve_weights(spec.model_repo, offline=offline)
    tokenizer_dir = _resolve_weights(spec.tokenizer_repo, offline=offline)
    weights = {spec.model_repo: verify_weight_dir(spec.model_repo, model_dir),
               spec.tokenizer_repo: verify_weight_dir(spec.tokenizer_repo, tokenizer_dir)}
    root = checkout["root"]
    if root not in sys.path:
        sys.path.insert(0, root)
    from model import Kronos, KronosPredictor, KronosTokenizer  # type: ignore[import-not-found]

    tokenizer = KronosTokenizer.from_pretrained(str(tokenizer_dir))
    model = Kronos.from_pretrained(str(model_dir))
    tokenizer.eval()
    model.eval()
    predictor = KronosPredictor(model, tokenizer, device=device, max_context=spec.max_context, clip=clip)
    elapsed = time.perf_counter() - started
    provenance = {
        "kronos_repo": KRONOS_REPO,
        "kronos_commit": checkout["commit"],
        "kronos_tree": checkout["tree"],
        "model": spec.model_repo,
        "model_revision": WEIGHTS[spec.model_repo]["revision"],
        "tokenizer": spec.tokenizer_repo,
        "tokenizer_revision": WEIGHTS[spec.tokenizer_repo]["revision"],
        "weights_sha256": weights,
        "max_context": spec.max_context,
        "clip": clip,
        "device": device,
    }
    return LoadedKronos(spec, predictor, device, elapsed, provenance)


def gpu_snapshot() -> dict[str, Any] | None:
    """nvidia-smi view of GPU memory and compute processes (None without nvidia-smi). Read-only."""
    import shutil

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


def runtime_identity(device: str) -> dict[str, Any]:
    """What must not change between the start and the resumption of a run (R57)."""
    import numpy
    import pandas
    import torch

    identity = {"python": sys.version.split()[0], "numpy": numpy.__version__, "pandas": pandas.__version__,
                "torch": torch.__version__, "cuda": torch.version.cuda, "device": device,
                "kronos_commit": KRONOS_COMMIT, "kronos_tree": KRONOS_TREE}
    if str(device).startswith("cuda"):
        if not torch.cuda.is_available():
            raise KronosRuntimeError(f"device {device} requested but CUDA is not available")
        index = torch.device(device).index or 0
        identity["gpu"] = torch.cuda.get_device_name(index)
        identity["cudnn"] = torch.backends.cudnn.version()
    return identity


def seed_everything(seed: int) -> None:
    """Seed every RNG Kronos sampling touches (torch CPU/CUDA, numpy, random)."""

    import random

    import numpy as np
    import torch

    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


__all__ = [
    "DEFAULT_HF_HOME", "DEFAULT_KRONOS_ROOT", "KRONOS_COMMIT", "KRONOS_REPO", "KRONOS_TREE", "MODELS", "WEIGHTS",
    "KronosRuntimeError", "LoadedKronos", "ModelSpec", "environment", "load_kronos", "seed_everything",
    "gpu_snapshot", "runtime_identity", "sha256_file", "verify_checkout", "verify_weight_dir",
]
