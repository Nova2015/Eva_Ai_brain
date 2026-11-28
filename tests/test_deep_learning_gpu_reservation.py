"""Tests for process-local Deep Learning GPU training reservations."""

from contextlib import nullcontext

import pytest

from src.deep_learning import worker


@pytest.fixture(autouse=True)
def _stub_shared_coordinator(monkeypatch):
    monkeypatch.setattr(worker, "gpu_resource_reservation",
                        lambda **kwargs: nullcontext())


class _TrackingLock:
    def __init__(self, acquired=True):
        self.acquired = acquired
        self.acquire_calls = []
        self.release_calls = 0

    def acquire(self, *, timeout):
        self.acquire_calls.append(timeout)
        return self.acquired

    def release(self):
        self.release_calls += 1


def test_cuda_training_uses_and_releases_reserved_gpu_slot(monkeypatch):
    lock = _TrackingLock()
    calls = []
    monkeypatch.setattr(worker, "_GPU_TRAINING_LOCK", lock)
    monkeypatch.setattr(worker, "_train_tabular",
                        lambda prepared, review, device: calls.append(device) or ("model", {}))

    result = worker._train_with_resource_reservation({}, {}, "cuda")

    assert result == ("model", {})
    assert calls == ["cuda"]
    assert lock.acquire_calls == [300.0]
    assert lock.release_calls == 1


def test_gpu_slot_is_released_when_training_raises(monkeypatch):
    lock = _TrackingLock()
    monkeypatch.setattr(worker, "_GPU_TRAINING_LOCK", lock)

    def fail(*args):
        raise ValueError("training failed")

    monkeypatch.setattr(worker, "_train_tabular", fail)
    try:
        worker._train_with_resource_reservation({}, {}, "cuda")
    except ValueError as exc:
        assert str(exc) == "training failed"
    else:
        raise AssertionError("Expected training failure")

    assert lock.release_calls == 1


def test_cuda_training_fails_closed_when_gpu_slot_times_out(monkeypatch):
    lock = _TrackingLock(acquired=False)
    calls = []
    monkeypatch.setattr(worker, "_GPU_TRAINING_LOCK", lock)
    monkeypatch.setattr(worker, "_train_tabular",
                        lambda *args: calls.append(args) or ("model", {}))
    monkeypatch.setenv("EVA_DL_GPU_RESERVATION_TIMEOUT_SECONDS", "0.25")

    try:
        worker._train_with_resource_reservation({}, {}, "cuda")
    except RuntimeError as exc:
        assert "Timed out waiting" in str(exc)
    else:
        raise AssertionError("Expected GPU reservation timeout")

    assert lock.acquire_calls == [0.25]
    assert lock.release_calls == 0
    assert calls == []


def test_cpu_training_does_not_reserve_gpu_slot(monkeypatch):
    lock = _TrackingLock()
    calls = []
    monkeypatch.setattr(worker, "_GPU_TRAINING_LOCK", lock)
    monkeypatch.setattr(worker, "_train_tabular",
                        lambda prepared, review, device: calls.append(device) or ("model", {}))

    result = worker._train_with_resource_reservation({}, {}, "cpu")

    assert result == ("model", {})
    assert calls == ["cpu"]
    assert lock.acquire_calls == []
    assert lock.release_calls == 0
