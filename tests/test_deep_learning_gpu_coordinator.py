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



def test_gpu_queue_orders_interactive_then_rag_then_training(monkeypatch, tmp_path):
    from src.deep_learning import gpu_coordinator as coordinator

    _configure_private_registry(monkeypatch, tmp_path)
    training = coordinator._create_ticket("background_training")
    rag = coordinator._create_ticket("rag_inference")
    interactive = coordinator._create_ticket("interactive_inference")
    try:
        assert coordinator._is_queue_head(interactive)
        coordinator._delete_ticket(interactive)
        assert coordinator._is_queue_head(rag)
        coordinator._delete_ticket(rag)
        assert coordinator._is_queue_head(training)
    finally:
        coordinator._delete_ticket(training)
        coordinator._delete_ticket(rag)
        coordinator._delete_ticket(interactive)


def test_gpu_queue_aging_prevents_training_starvation(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from src.deep_learning import gpu_coordinator as coordinator
    from src.deep_learning.registry import DeepLearningRegistry

    _configure_private_registry(monkeypatch, tmp_path)
    training = coordinator._create_ticket("background_training")
    interactive = coordinator._create_ticket("interactive_inference")
    aged = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    try:
        with DeepLearningRegistry(
            tmp_path / "private-registry" / "registry.sqlite3"
        ) as store:
            with store.connect() as conn:
                conn.execute(
                    "UPDATE dl_gpu_queue SET created_at=? WHERE ticket_id=?",
                    (aged, training),
                )
        assert coordinator._is_queue_head(training)
    finally:
        coordinator._delete_ticket(training)
        coordinator._delete_ticket(interactive)


def test_gpu_queue_removes_ticket_after_owner_process_crash(monkeypatch, tmp_path):
    from src.deep_learning import gpu_coordinator as coordinator
    from src.deep_learning.registry import DeepLearningRegistry

    _configure_private_registry(monkeypatch, tmp_path)
    child_code = """
import os
from src.deep_learning.gpu_coordinator import _create_ticket
print(_create_ticket("background_training"), flush=True)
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
    dead_ticket = child.stdout.strip().splitlines()[-1]
    current = coordinator._create_ticket("interactive_inference")
    try:
        assert coordinator._is_queue_head(current)
        with DeepLearningRegistry(
            tmp_path / "private-registry" / "registry.sqlite3"
        ) as store:
            with store.connect() as conn:
                remaining = conn.execute(
                    "SELECT ticket_id FROM dl_gpu_queue"
                ).fetchall()
        assert [row["ticket_id"] for row in remaining] == [current]
        assert dead_ticket not in [row["ticket_id"] for row in remaining]
    finally:
        coordinator._delete_ticket(current)



def test_workload_timeout_is_not_retried_as_queue_contention(monkeypatch, tmp_path):
    from src.deep_learning.gpu_coordinator import (
        GPUReservationTimeout,
        gpu_resource_reservation,
    )
    from src.deep_learning.registry import DeepLearningRegistry

    _configure_private_registry(monkeypatch, tmp_path)
    with pytest.raises(GPUReservationTimeout, match="workload deadline"):
        with gpu_resource_reservation(timeout=1):
            raise GPUReservationTimeout("workload deadline")
    with DeepLearningRegistry(
        tmp_path / "private-registry" / "registry.sqlite3"
    ) as store:
        with store.connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM dl_gpu_queue").fetchone()[0]
    assert count == 0



def test_cross_process_queue_grants_interactive_before_waiting_training(
    monkeypatch, tmp_path
):
    import time
    from src.deep_learning.registry import DeepLearningRegistry

    _configure_private_registry(monkeypatch, tmp_path)
    event_file = tmp_path / "gpu-order.txt"

    def start_waiter(workload, label):
        code = f"""
import time
from src.deep_learning.gpu_coordinator import gpu_resource_reservation
with gpu_resource_reservation(timeout=8, workload={workload!r}):
    with open({str(event_file)!r}, "a", encoding="utf-8") as stream:
        stream.write({label!r} + "\\n")
    time.sleep(0.05)
"""
        return subprocess.Popen(
            [sys.executable, "-c", code],
            env=os.environ.copy(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def wait_for_queue_size(expected):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with DeepLearningRegistry(
                tmp_path / "private-registry" / "registry.sqlite3"
            ) as store:
                with store.connect() as conn:
                    count = conn.execute(
                        "SELECT COUNT(*) FROM dl_gpu_queue"
                    ).fetchone()[0]
            if count >= expected:
                return
            time.sleep(0.02)
        raise AssertionError(f"GPU queue did not reach {expected} tickets")

    training = interactive = None
    try:
        with gpu_resource_reservation(timeout=5, workload="interactive_inference"):
            training = start_waiter("background_training", "training")
            wait_for_queue_size(2)  # active parent + queued training
            interactive = start_waiter("interactive_inference", "interactive")
            wait_for_queue_size(3)  # active parent + both queued children
        for process in (interactive, training):
            stdout, stderr = process.communicate(timeout=12)
            assert process.returncode == 0, stdout + stderr
        assert event_file.read_text(encoding="utf-8").splitlines() == [
            "interactive", "training"
        ]
    finally:
        for process in (interactive, training):
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
