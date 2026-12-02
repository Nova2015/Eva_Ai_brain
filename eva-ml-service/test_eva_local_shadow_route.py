"""Phase 2 Step 6 — eva_local shadow-first route integration.

Proves that a registry route selecting eva_local is RECORDED as a shadow
decision (enforced=False) while the cloud path still serves the actual answer,
with no local inference and no prompt/PII in telemetry. Default cloud routes are
inert. Network/model calls are mocked.
"""
import pytest
from fastapi import HTTPException

import model_router as mr
import model_registry as mreg

SAFE_KEYS = {"provider", "machine", "intent", "config_version", "eligible", "selected", "enforced", "ts"}


def _quiet_provider_shadow(monkeypatch):
    if mr.PROVIDER_SHADOW_AVAILABLE and mr._provider_shadow is not None:
        monkeypatch.setattr(mr._provider_shadow, "observe", lambda *a, **k: None)
        monkeypatch.setattr(mr._provider_shadow, "maybe_flush_async", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    mr._eva_local_shadow_log.clear()
    monkeypatch.setattr(mr, "LOCAL_ONLY", False)
    for k in ("EVA_LOCAL_A_URL", "EVA_LOCAL_A_MODEL", "EVA_LOCAL_B_URL",
              "EVA_LOCAL_B_MODEL", "EVA_LOCAL_RUNTIME", "GROQ_API_KEY",
              "GEMINI_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    yield
    mr._eva_local_shadow_log.clear()


def _eva_route(config_version=7):
    return lambda intent: {"provider": "eva_local", "model": "", "fallback": "gemini",
                           "config_version": config_version}


# ── registry route provider="eva_local" resolves (model optional) ────────────
def test_registry_accepts_eva_local_route_model_optional():
    out = mreg._validate_config({"routes": {"general": {"provider": "eva_local", "fallback": "gemini"}}})
    assert out["routes"]["general"]["provider"] == "eva_local"
    assert out["routes"]["general"]["model"] == ""          # optional for eva_local
    # every cloud provider still requires a model
    with pytest.raises(HTTPException):
        mreg._validate_config({"routes": {"general": {"provider": "groq"}}})


# ── shadow recorded, enforced=false, cloud serves, no local inference ────────
def test_eva_local_route_is_shadow_recorded_not_served(monkeypatch):
    _quiet_provider_shadow(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "gemma3:12b")
    monkeypatch.setattr(mr, "get_route", _eva_route(config_version=7))

    called = []

    def fake_dispatch(pid, *a, **k):
        called.append(pid)
        if pid == "eva_local":
            raise AssertionError("eva_local must NOT be dispatched in shadow mode")
        return "cloud answer"

    monkeypatch.setattr(mr, "_dispatch", fake_dispatch)

    out = mr.route_and_call("hello prompt", intent="general")

    # actual answer comes from the cloud path; no local inference happened
    assert out["answer"] == "cloud answer"
    assert out["provider"] == "groq"
    assert "eva_local" not in called

    # shadow recorded, enforced False
    log = mr.get_eva_local_shadow_log()
    assert len(log) == 1
    rec = log[0]
    assert rec["provider"] == "eva_local" and rec["enforced"] is False
    assert rec["selected"] is True and rec["eligible"] is True and rec["machine"] == "A"
    assert rec["config_version"] == 7 and rec["intent"] == "general"

    # additive telemetry on the result (machine + config_version)
    assert out["eva_local_shadow"]["provider"] == "eva_local"
    assert out["eva_local_shadow"]["machine"] == "A"
    assert out["eva_local_shadow"]["config_version"] == 7

    # NO prompt / response / PII in the telemetry
    assert set(rec) <= SAFE_KEYS
    assert "hello prompt" not in str(rec) and "cloud answer" not in str(rec)


# ── default cloud route: no shadow, cloud serves (critical acceptance) ───────
def test_cloud_route_records_no_shadow(monkeypatch):
    _quiet_provider_shadow(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setattr(mr, "get_route",
                        lambda intent: {"provider": "groq", "model": "llama", "fallback": "gemini", "config_version": None})
    monkeypatch.setattr(mr, "_dispatch", lambda pid, *a, **k: "cloud")

    out = mr.route_and_call("hi", intent="general")
    assert out["provider"] == "groq" and out["answer"] == "cloud"
    assert out["eva_local_shadow"] is None
    assert mr.get_eva_local_shadow_log() == []             # nothing recorded on the cloud path


# ── /rag/chat re-derivation helper is pure and cloud-safe ────────────────────
def test_eva_local_shadow_decision_rederivation(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "m")
    monkeypatch.setattr(mr, "get_route", _eva_route(config_version=9))
    d = mr.eva_local_shadow_decision("general")
    assert d["provider"] == "eva_local" and d["machine"] == "A"
    assert d["config_version"] == 9 and d["enforced"] is False and d["intent"] == "general"

    monkeypatch.setattr(mr, "get_route",
                        lambda intent: {"provider": "groq", "model": "x", "config_version": None})
    assert mr.eva_local_shadow_decision("general") is None   # cloud path exposes nothing


# ── eligible=false when eva_local selected but no machine configured ─────────
def test_shadow_eligible_false_without_machine(monkeypatch):
    _quiet_provider_shadow(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setattr(mr, "get_route", _eva_route(config_version=3))
    monkeypatch.setattr(mr, "get_eva_local_config", lambda: None)     # no registry machines; env cleared
    monkeypatch.setattr(mr, "_dispatch", lambda pid, *a, **k: "cloud")

    out = mr.route_and_call("hi", intent="general")
    assert out["provider"] == "groq"                       # cloud still serves
    rec = mr.get_eva_local_shadow_log()[0]
    assert rec["eligible"] is False and rec["machine"] is None and rec["enforced"] is False


# ── cloud provider set / order / default unchanged ───────────────────────────
def test_provider_order_and_default_unchanged():
    assert mr.PROVIDER_ORDER == ["groq", "gemini", "openrouter", "openai", "local"]
    assert "eva_local" not in mr.PROVIDER_ORDER
    assert mr.MODEL_ROUTES["general"]["provider"] == "groq"

def test_local_only_route_marks_eva_local_as_enforced(monkeypatch):
    from eva_local import client as local_client

    monkeypatch.setattr(mr, "LOCAL_ONLY", True)
    monkeypatch.setattr(local_client, "_configured_machines", lambda: ["A"])

    decision = mr._eva_local_decision_from_route({
        "provider": "eva_local",
        "config_version": 11,
    })

    assert decision["provider"] == "eva_local"
    assert decision["machine"] == "A"
    assert decision["eligible"] is True
    assert decision["selected"] is True
    assert decision["enforced"] is True
    assert decision["config_version"] == 11
