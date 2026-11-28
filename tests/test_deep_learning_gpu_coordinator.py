"""Cross-process GPU coordinator locking contract tests."""
from __future__ import annotations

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
