"""E06 CP-E06.1: pinned Kronos runtime (no torch needed except the optional integration test)."""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from crypto_decision_lab import kronos_runtime as kr

REPO = Path(__file__).resolve().parents[1]
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def test_import_does_not_pull_torch_or_kronos():
    code = ("import sys; import crypto_decision_lab.kronos_runtime; "
            "bad=[m for m in ('torch','huggingface_hub','model') if m in sys.modules]; print(bad); "
            "raise SystemExit(1 if bad else 0)")
    env = dict(os.environ, PYTHONPATH=str(REPO / "src"))
    result = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stdout + result.stderr


def test_pins_are_complete_and_well_formed():
    assert HEX40.match(kr.KRONOS_COMMIT) and HEX40.match(kr.KRONOS_TREE)
    for spec in kr.MODELS.values():
        for repo in (spec.model_repo, spec.tokenizer_repo):
            pin = kr.WEIGHTS[repo]
            assert HEX40.match(pin["revision"])
            assert set(pin["sha256"]) == {"config.json", "model.safetensors"}
            assert all(HEX64.match(v) for v in pin["sha256"].values())
    assert kr.MODELS["mini"].max_context == 2048
    assert kr.MODELS["small"].max_context == kr.MODELS["base"].max_context == 512
    assert kr.MODELS["mini"].tokenizer_repo.endswith("Tokenizer-2k")


def _fake_weights(tmp_path: Path, monkeypatch) -> Path:
    directory = tmp_path / "w"
    directory.mkdir()
    (directory / "config.json").write_bytes(b"{}")
    (directory / "model.safetensors").write_bytes(b"weights")
    monkeypatch.setitem(kr.WEIGHTS, "test/repo", {"revision": "0" * 40, "sha256": {
        "config.json": kr.sha256_file(directory / "config.json"),
        "model.safetensors": kr.sha256_file(directory / "model.safetensors")}})
    return directory


def test_verify_weight_dir_accepts_pinned_bytes(tmp_path, monkeypatch):
    directory = _fake_weights(tmp_path, monkeypatch)
    observed = kr.verify_weight_dir("test/repo", directory)
    assert observed == kr.WEIGHTS["test/repo"]["sha256"]


def test_verify_weight_dir_rejects_changed_missing_and_unpinned(tmp_path, monkeypatch):
    directory = _fake_weights(tmp_path, monkeypatch)
    (directory / "model.safetensors").write_bytes(b"tampered")
    with pytest.raises(kr.KronosRuntimeError, match="differs from pinned"):
        kr.verify_weight_dir("test/repo", directory)
    (directory / "model.safetensors").unlink()
    with pytest.raises(kr.KronosRuntimeError, match="missing"):
        kr.verify_weight_dir("test/repo", directory)
    with pytest.raises(kr.KronosRuntimeError, match="unpinned"):
        kr.verify_weight_dir("other/repo", directory)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_verify_checkout_requires_pinned_clean_tree(tmp_path, monkeypatch):
    with pytest.raises(kr.KronosRuntimeError, match="not found"):
        kr.verify_checkout(tmp_path / "absent")
    root = tmp_path / "kronos"
    (root / "model").mkdir(parents=True)
    (root / "model" / "kronos.py").write_text("x = 1\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "init")
    with pytest.raises(kr.KronosRuntimeError, match="pinned"):
        kr.verify_checkout(root)
    monkeypatch.setattr(kr, "KRONOS_COMMIT", _git(root, "rev-parse", "HEAD"))
    monkeypatch.setattr(kr, "KRONOS_TREE", _git(root, "rev-parse", "HEAD^{tree}"))
    assert kr.verify_checkout(root)["commit"] == kr.KRONOS_COMMIT
    (root / "model" / "kronos.py").write_text("x = 2\n")
    with pytest.raises(kr.KronosRuntimeError, match="local modifications"):
        kr.verify_checkout(root)


def test_unknown_model_is_refused():
    with pytest.raises(kr.KronosRuntimeError, match="unknown Kronos model"):
        kr.load_kronos("large")


def _runtime_available() -> bool:
    if importlib.util.find_spec("torch") is None or importlib.util.find_spec("huggingface_hub") is None:
        return False
    try:
        kr.verify_checkout(REPO / kr.DEFAULT_KRONOS_ROOT)
    except kr.KronosRuntimeError:
        return False
    return True


@pytest.mark.skipif(not _runtime_available(), reason="pinned Kronos runtime not installed (extra 'kronos')")
def test_pinned_mini_greedy_forecast_is_finite_and_reproducible(monkeypatch):
    import numpy as np
    import pandas as pd

    monkeypatch.setenv("HF_HOME", str(REPO / kr.DEFAULT_HF_HOME))
    try:
        loaded = kr.load_kronos("mini", device="cpu", kronos_root=REPO / kr.DEFAULT_KRONOS_ROOT)
    except Exception as exc:  # weights not downloaded in this checkout
        pytest.skip(f"pinned weights unavailable offline: {exc}")
    rng = np.random.default_rng(0)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 72)))
    df = pd.DataFrame({"open": close, "high": close * 1.01, "low": close * 0.99, "close": close,
                       "volume": rng.lognormal(5, 0.3, 72)})
    df["amount"] = df["volume"] * close
    ts = pd.Series(pd.date_range("2000-01-03", periods=80, freq="h", tz="UTC"))
    outputs = []
    for _ in range(2):
        kr.seed_everything(7)
        outputs.append(loaded.predictor.predict(df=df.iloc[:64], x_timestamp=ts.iloc[:64].reset_index(drop=True),
                                                y_timestamp=ts.iloc[64:72].reset_index(drop=True), pred_len=8,
                                                T=1.0, top_k=1, top_p=1.0, sample_count=1, verbose=False))
    assert np.isfinite(outputs[0].to_numpy()).all()
    assert np.array_equal(outputs[0].to_numpy(), outputs[1].to_numpy())
    assert loaded.provenance["kronos_commit"] == kr.KRONOS_COMMIT
