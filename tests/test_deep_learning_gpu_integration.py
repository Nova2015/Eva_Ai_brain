"""Integration checks that local inference and CUDA training share one GPU slot."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import types

import pytest

from src.deep_learning.gpu_coordinator import gpu_resource_reservation


def _configure_registry(monkeypatch, tmp_path):
    registry_path = tmp_path / "private-registry" / "registry.sqlite3"
    monkeypatch.setenv("EVA_DL_REGISTRY_DB", str(registry_path))


def _hold_gpu_slot(monkeypatch, tmp_path):
    _configure_registry(monkeypatch, tmp_path)
    entered = threading.Event()
    release = threading.Event()
    failures = []

    def holder():
        try:
            with gpu_resource_reservation(timeout=10):
                entered.set()
                if not release.wait(15):
                    failures.append("test did not release GPU slot")
        except Exception as exc:  # surfaced in the test thread
            failures.append(repr(exc))

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert entered.wait(12), "GPU reservation holder did not acquire the slot"
    return release, thread, failures


def test_cuda_training_waits_for_the_same_slot_as_other_eva_workloads(
    monkeypatch, tmp_path
):
    from src.deep_learning import worker

    release, thread, failures = _hold_gpu_slot(monkeypatch, tmp_path)
    monkeypatch.setenv("EVA_DL_GPU_RESERVATION_TIMEOUT_SECONDS", "0.1")
    training_calls = []
    monkeypatch.setattr(
        worker, "_train_tabular",
        lambda prepared, review, device: training_calls.append(device),
    )
    try:
        with pytest.raises(TimeoutError, match="shared EVA GPU slot"):
            worker._train_with_resource_reservation({}, {}, "cuda")
        assert training_calls == []
    finally:
        release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert failures == []


def test_local_ollama_inference_waits_for_the_same_slot_as_cuda_training(
    monkeypatch, tmp_path
):
    from src import providers

    release, thread, failures = _hold_gpu_slot(monkeypatch, tmp_path)
    monkeypatch.setenv("EVA_GPU_RESOURCE_RESERVATION_TIMEOUT_SECONDS", "0.1")
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:11434")
    called = []

    class Completions:
        def create(self, **kwargs):
            called.append(kwargs)
            return types.SimpleNamespace(
                choices=[types.SimpleNamespace(
                    message=types.SimpleNamespace(content="unexpected")
                )]
            )

    fake_openai = types.ModuleType("openai")
    fake_openai.OpenAI = lambda **kwargs: types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=Completions())
    )
    monkeypatch.setitem(sys.modules, "openai", fake_openai)
    try:
        with pytest.raises(TimeoutError, match="shared EVA GPU slot"):
            providers._call_local(
                [{"role": "user", "content": "test"}], "gemma3:12b", 32, None
            )
        assert called == []
    finally:
        release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert failures == []


def test_eva_local_stream_holds_gpu_slot_until_stream_is_closed(
    monkeypatch, tmp_path
):
    from src import providers

    _configure_registry(monkeypatch, tmp_path)
    monkeypatch.setenv("EVA_GPU_RESOURCE_RESERVATION_TIMEOUT_SECONDS", "0.1")
    monkeypatch.setenv("EVA_LOCAL_ENABLED", "true")
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "test-model")

    class Delta:
        content = "first-chunk"

    class Choice:
        delta = Delta()

    class Chunk:
        choices = [Choice()]

    class Completions:
        def create(self, **kwargs):
            assert kwargs["stream"] is True
            return iter([Chunk(), Chunk()])

    fake_openai = types.ModuleType("openai")
    fake_openai.OpenAI = lambda **kwargs: types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=Completions())
    )
    monkeypatch.setitem(sys.modules, "openai", fake_openai)

    stream = providers.stream_eva_local(
        [{"role": "user", "content": "test"}]
    )
    try:
        assert next(stream) == "first-chunk"
        child_code = """
from src.deep_learning.gpu_coordinator import gpu_resource_reservation
try:
    with gpu_resource_reservation(timeout=0.1):
        raise SystemExit(3)
except TimeoutError:
    raise SystemExit(0)
"""
        child = subprocess.run(
            [sys.executable, "-c", child_code],
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert child.returncode == 0, child.stdout + child.stderr
    finally:
        stream.close()

    # Closing the consumer early must release the OS lock as well.
    with gpu_resource_reservation(timeout=1):
        pass


def test_gpu_slot_timeout_does_not_mark_eva_local_machine_unhealthy(
    monkeypatch, tmp_path
):
    from src import providers
    from src.deep_learning.gpu_coordinator import GPUReservationTimeout

    release, thread, failures = _hold_gpu_slot(monkeypatch, tmp_path)
    monkeypatch.setenv("EVA_GPU_RESOURCE_RESERVATION_TIMEOUT_SECONDS", "0.1")
    request_calls = []
    health_events = []
    provider_events = []

    class Completions:
        def create(self, **kwargs):
            request_calls.append(kwargs)
            raise AssertionError("model server must not be contacted")

    fake_client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=Completions())
    )
    monkeypatch.setattr(providers, "_eva_local_client", lambda base_url: fake_client)
    monkeypatch.setattr(
        providers, "_record_health",
        lambda *args, **kwargs: health_events.append((args, kwargs)),
    )
    monkeypatch.setattr(
        providers, "record",
        lambda *args, **kwargs: provider_events.append((args, kwargs)),
    )
    try:
        with pytest.raises(GPUReservationTimeout):
            providers._call_eva_local_machine(
                {"machine": "A", "base_url": "http://127.0.0.1:11434/v1",
                 "model": "test-model"},
                [{"role": "user", "content": "test"}],
                32,
                None,
            )
        assert request_calls == []
        assert health_events == []
        assert provider_events == []
    finally:
        release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert failures == []
