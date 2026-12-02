"""Phase 2 Step 1 — tests for the READ-ONLY EVA Server Local discovery probe.

Everything is mocked; no network, no inference. Model ids used below are
throwaway fixtures ("probe-model-*"), NOT defaults — the probe never chooses or
hardcodes a model.
"""
import asyncio
import json

import httpx
import pytest

from eva_local import probe


# ── Fake httpx client (no network) ───────────────────────────────────────────
class _FakeResp:
    def __init__(self, status_code=200, json_data=None, raise_json=False):
        self.status_code = status_code
        self._json_data = json_data
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("malformed json")
        return self._json_data


class _FakeClient:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.get_kwargs = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, *args, **kwargs):
        self.calls.append(url)
        self.get_kwargs.append(kwargs)
        for suffix, resp in self.routes.items():
            if url.endswith(suffix):
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise httpx.ConnectError("no route")


def _install_fake(monkeypatch, routes):
    created = []

    def factory(*args, **kwargs):
        client = _FakeClient(routes)
        created.append(client)
        return client

    monkeypatch.setattr(probe.httpx, "AsyncClient", factory)
    return created


def _run(coro):
    return asyncio.run(coro)


# ── Test 1 — healthy OpenAI-compatible endpoint ──────────────────────────────
def test_healthy_openai_compatible_endpoint(monkeypatch):
    routes = {
        "/health": _FakeResp(200, {"status": "ok"}),
        "/models": _FakeResp(200, {"data": [{"id": "probe-model-x"}, {"id": "probe-model-y"}]}),
    }
    created = _install_fake(monkeypatch, routes)
    res = _run(probe.probe_machine("A", "http://192.168.1.50:8000", "probe-runtime"))

    assert res["reachable"] is True
    assert res["models_available"] == ["probe-model-x", "probe-model-y"]
    assert isinstance(res["latency_ms"], int)
    # No inference: only GET /health and /models; nothing that generates text.
    calls = created[0].calls
    assert any(c.endswith("/health") for c in calls)
    assert any(c.endswith("/models") for c in calls)
    assert not any(("chat" in c or "completion" in c or "generate" in c) for c in calls)


# ── Test 2 — unreachable machine ─────────────────────────────────────────────
def test_unreachable_machine(monkeypatch):
    routes = {"/health": httpx.ConnectError("down"), "/models": httpx.ConnectError("down")}
    _install_fake(monkeypatch, routes)
    res = _run(probe.probe_machine("B", "http://10.0.0.9:9999"))

    assert res["reachable"] is False
    assert res["detail"] == "unreachable"
    assert res["models_available"] == []
    assert res["latency_ms"] is None


# ── Test 3 — malformed responses handled gracefully ──────────────────────────
def test_malformed_models_response(monkeypatch):
    routes = {"/health": _FakeResp(200, {"status": "ok"}), "/models": _FakeResp(200, None, raise_json=True)}
    _install_fake(monkeypatch, routes)
    res = _run(probe.probe_machine("A", "http://192.168.1.50:8000"))
    assert res["reachable"] is True          # server responded
    assert res["models_available"] == []     # but bad JSON degrades to empty

    # Non-list payload shape is also tolerated.
    routes2 = {"/health": _FakeResp(200, {}), "/models": _FakeResp(200, {"data": "not-a-list"})}
    _install_fake(monkeypatch, routes2)
    res2 = _run(probe.probe_machine("A", "http://192.168.1.50:8000"))
    assert res2["models_available"] == []


# ── Test 4 — missing configuration: no invented URL, no request ──────────────
def test_missing_configuration_makes_no_request(monkeypatch):
    created = _install_fake(monkeypatch, {})
    res = _run(probe.probe_machine("A", ""))
    assert res["reachable"] is False
    assert res["detail"] == "unconfigured"
    assert created == []          # no client constructed => no request attempted

    res_none = _run(probe.probe_machine("B", None))
    assert res_none["detail"] == "unconfigured"


# ── Test 4b — SSRF / unsafe base URLs rejected before any request ────────────
def test_unsafe_base_urls_rejected(monkeypatch):
    created = _install_fake(monkeypatch, {})
    cases = [
        "http://8.8.8.8:80",                 # public IP literal
        "ftp://192.168.1.5:8000",            # bad scheme
        "http://user:pass@192.168.1.5:8000", # embedded credentials
        "http://169.254.169.254/latest",     # cloud metadata (link-local)
        "not a url",                          # malformed
    ]
    for url in cases:
        res = _run(probe.probe_machine("A", url))
        assert res["reachable"] is False
        assert res["detail"] == "invalid_base_url", url
    assert created == []          # nothing was ever fetched

    # Sanity: a private LAN target IS accepted by the validator.
    assert probe.validate_base_url("http://192.168.1.5:8000/") == "http://192.168.1.5:8000"
    assert probe.validate_base_url("http://eva-machine-a.lan:8000") == "http://eva-machine-a.lan:8000"


# ── Test 5 — no secrets exposed in result or outbound request ────────────────
def test_no_secrets_exposed(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_SUPERSECRET")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza_SUPERSECRET")
    monkeypatch.setenv("TRAIN_ADMIN_KEY", "admin_SUPERSECRET")
    routes = {"/health": _FakeResp(200, {"status": "ok"}), "/models": _FakeResp(200, {"data": [{"id": "m"}]})}
    created = _install_fake(monkeypatch, routes)
    res = _run(probe.probe_machine("A", "http://192.168.1.50:8000"))

    blob = json.dumps(res)
    for secret in ("gsk_SUPERSECRET", "AIza_SUPERSECRET", "admin_SUPERSECRET"):
        assert secret not in blob
    # No Authorization / auth headers were sent to the probed machine.
    for kwargs in created[0].get_kwargs:
        headers = {k.lower() for k in (kwargs.get("headers") or {})}
        assert "authorization" not in headers


# ── Endpoint tests ───────────────────────────────────────────────────────────
def _app_with_probe():
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(probe.router, prefix="/admin/eva-local")
    return app


# ── Test 6 — admin authentication enforced ───────────────────────────────────
def test_admin_authentication_enforced(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("EVA_LOCAL_ADMIN", "true")
    monkeypatch.setenv("TRAIN_ADMIN_KEY", "the-admin-key")
    monkeypatch.delenv("EVA_LOCAL_A_URL", raising=False)
    monkeypatch.delenv("EVA_LOCAL_B_URL", raising=False)
    client = TestClient(_app_with_probe())

    # Missing/incorrect admin header → rejected by the existing convention.
    assert client.get("/admin/eva-local/probe").status_code == 403
    assert client.get("/admin/eva-local/probe", headers={"X-Train-Key": "wrong"}).status_code == 403

    # Correct admin header → allowed; two machines reported (unconfigured here).
    ok = client.get("/admin/eva-local/probe", headers={"X-Train-Key": "the-admin-key"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["enabled"] is False
    assert [m["machine"] for m in body["machines"]] == ["A", "B"]
    assert all(m["reachable"] is False for m in body["machines"])


# ── Test 7 — feature flag OFF hides the surface ──────────────────────────────
def test_feature_flag_off_hides_surface(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.delenv("EVA_LOCAL_ADMIN", raising=False)   # default OFF
    monkeypatch.setenv("TRAIN_ADMIN_KEY", "the-admin-key")
    client = TestClient(_app_with_probe())

    # Even a valid admin key gets 404 while the flag is off.
    r = client.get("/admin/eva-local/probe", headers={"X-Train-Key": "the-admin-key"})
    assert r.status_code == 404
