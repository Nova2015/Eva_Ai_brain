"""route_and_call -> provider shadow wiring — JARVIS 2B.

Proves the router captures per-dispatch latency and hands it to the shadow as an
outcome + latency, on both the success and the failure path — without changing
the failover behaviour. _dispatch and the shadow are faked; no network, no DB.
"""

import pytest

import model_router as mr


@pytest.fixture(autouse=True)
def _skip_if_unavailable(monkeypatch):
    # These tests cover legacy provider failover, not EVA local-only routing.
    monkeypatch.setattr(mr, "LOCAL_ONLY", False)
    if not mr.PROVIDER_SHADOW_AVAILABLE:  # pragma: no cover
        pytest.skip("provider_shadow not importable")


def _capture_observe(monkeypatch):
    seen = []
    monkeypatch.setattr(mr._provider_shadow, "observe",
                        lambda pid, outcome, latency_ms=None: seen.append(
                            (pid, outcome, latency_ms)))
    monkeypatch.setattr(mr._provider_shadow, "maybe_flush_async", lambda *a, **k: None)
    return seen


def test_a_successful_call_is_observed_with_a_latency(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setattr(mr, "_dispatch", lambda *a, **k: "the answer")
    seen = _capture_observe(monkeypatch)

    out = mr.route_and_call("write some python", intent="code")

    assert out["answer"] == "the answer"
    assert len(seen) == 1
    pid, outcome, latency = seen[0]
    assert outcome == "ok"
    assert isinstance(latency, int) and latency >= 0


def test_a_failed_call_is_observed_with_its_error_code(monkeypatch):
    # Isolate this test to Groq; ignore credentials loaded from .env.
    monkeypatch.setenv("GROQ_API_KEY", "x")
    for key in ("GEMINI_API_KEY", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "OLLAMA_URL"):
        monkeypatch.delenv(key, raising=False)

    def rate_limited(*a, **k):
        raise RuntimeError("429 rate limit")

    monkeypatch.setattr(mr, "_dispatch", rate_limited)
    seen = _capture_observe(monkeypatch)

    mr.route_and_call("hello there", intent="general")

    assert len(seen) == 1
    pid, outcome, latency = seen[0]
    assert outcome == "RATE_LIMITED"
    assert isinstance(latency, int) and latency >= 0


def test_an_empty_response_is_observed_as_empty_response(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(mr, "_dispatch", lambda *a, **k: "   ")   # blank -> failure
    seen = _capture_observe(monkeypatch)

    mr.route_and_call("hi", intent="general")

    assert seen and seen[0][1] == "EMPTY_RESPONSE"


def test_failover_still_records_each_provider_it_tries(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def groq_fails_gemini_ok(pid, *a, **k):
        if pid == "groq":
            raise RuntimeError("timeout")
        return "recovered"

    monkeypatch.setattr(mr, "_dispatch", groq_fails_gemini_ok)
    seen = _capture_observe(monkeypatch)

    out = mr.route_and_call("hello", intent="general")   # groq primary, gemini fallback

    assert out["answer"] == "recovered"
    outcomes = {pid: outcome for pid, outcome, _ in seen}
    assert outcomes.get("groq") == "TIMEOUT"
    assert outcomes.get("gemini") == "ok"


# ── Local Ollama backstop (JARVIS 3) ─────────────────────────────────────────
def test_local_is_last_and_the_cloud_order_is_unchanged():
    assert mr.PROVIDER_ORDER[-1] == "local"
    assert mr.PROVIDER_ORDER[:4] == ["groq", "gemini", "openrouter", "openai"]


def test_local_is_skipped_without_ollama_url(monkeypatch):
    monkeypatch.delenv("OLLAMA_URL", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "x")
    chain = [pid for pid, _ in mr._failover_chain(mr.get_route("general"))]
    assert "local" not in chain


def test_local_joins_the_chain_last_when_configured(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("OLLAMA_URL", "http://mlhost:11434")
    chain = [pid for pid, _ in mr._failover_chain(mr.get_route("general"))]
    assert chain[-1] == "local"


def test_local_dispatch_targets_the_ollama_openai_endpoint(monkeypatch):
    monkeypatch.setenv("OLLAMA_URL", "http://mlhost:11434/")   # trailing slash
    captured = {}

    def fake_compat(prompt, model, system, history, max_tokens, temperature,
                    api_key, base_url):
        captured.update(api_key=api_key, base_url=base_url, model=model)
        return "LOCAL-ML-OK"

    monkeypatch.setattr(mr, "_call_openai_compatible", fake_compat)
    out = mr._dispatch("local", "hi", "llama3.1", "sys", [], 100, 0.3)
    assert out == "LOCAL-ML-OK"
    assert captured["base_url"] == "http://mlhost:11434/v1"    # slash stripped, /v1 appended
    assert captured["api_key"]                                 # non-empty (Ollama ignores it)
    assert captured["model"] == "llama3.1"
