"""Cross-process GPU coordinator locking contract tests."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from src.deep_learning.gpu_coordinator import gpu_resource_reservation


def _configure_private_registry(monkeypatch, tmp_path):
    registry_path = tmp_path / "private-registry" / "registry.sqlite3"
    monkeypatch.setenv("EVA_DL_REGISTRY_DB", str(registry_path))


def test_gpu_coordinator_creates_private_lock_file(monkeypatch, tmp_path):
    _configure_private_registry(monkeypatch, tmp_path)

    with gpu_resource_reservation(timeout=1):
        lock_path = tmp_path / "private-registry" / "eva_gpu_resource.lock"
        assert lock_path.is_file()
        assert not lock_path.is_symlink()


def test_gpu_coordinator_times_out_when_slot_is_already_held(monkeypatch, tmp_path):
    _configure_private_registry(monkeypatch, tmp_path)

    with gpu_resource_reservation(timeout=2):
        with pytest.raises(TimeoutError, match="shared EVA GPU slot"):
            with gpu_resource_reservation(timeout=0.1):
                pytest.fail("A second process must not enter the reserved GPU slot")


def test_gpu_coordinator_releases_slot_after_exception(monkeypatch, tmp_path):
    _configure_private_registry(monkeypatch, tmp_path)

    with pytest.raises(RuntimeError, match="training failed"):
        with gpu_resource_reservation(timeout=1):
            raise RuntimeError("training failed")

    with gpu_resource_reservation(timeout=1):
        pass



def test_gpu_coordinator_blocks_a_separate_process(monkeypatch, tmp_path):
    _configure_private_registry(monkeypatch, tmp_path)
    child_code = """
from src.deep_learning.gpu_coordinator import gpu_resource_reservation
try:
    with gpu_resource_reservation(timeout=0.2):
        raise SystemExit(3)
except TimeoutError:
    raise SystemExit(0)
"""
    with gpu_resource_reservation(timeout=2):
        child = subprocess.run(
            [sys.executable, "-c", child_code],
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    assert child.returncode == 0, child.stdout + child.stderr



def test_gpu_coordinator_releases_slot_after_process_crash(monkeypatch, tmp_path):
    _configure_private_registry(monkeypatch, tmp_path)
    child_code = """
import os
from src.deep_learning.gpu_coordinator import gpu_resource_reservation
with gpu_resource_reservation(timeout=2):
    os._exit(0)
"""
    child = subprocess.run(
        [sys.executable, "-c", child_code],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    assert child.returncode == 0, child.stdout + child.stderr

    # os._exit bypasses Python context-manager cleanup; the OS must release it.
    with gpu_resource_reservation(timeout=1):
        pass


@pytest.mark.parametrize(
    "raw",
    ["not-a-number", "nan", "inf", "0", "-1"],
)
def test_invalid_environment_timeout_uses_safe_default(monkeypatch, raw):
    from src.deep_learning import gpu_coordinator

    monkeypatch.setenv("EVA_GPU_RESOURCE_RESERVATION_TIMEOUT_SECONDS", raw)
    assert gpu_coordinator._timeout_seconds() == 300.0


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_explicit_invalid_timeout_fails_before_touching_registry(
    monkeypatch, tmp_path, timeout
):
    monkeypatch.setenv(
        "EVA_DL_REGISTRY_DB",
        str(tmp_path / "registry" / "registry.sqlite3"),
    )
    with pytest.raises(ValueError, match="finite and positive"):
        with gpu_resource_reservation(timeout=timeout):
            pytest.fail("invalid timeout must not acquire a GPU slot")
    assert not (tmp_path / "registry").exists()
