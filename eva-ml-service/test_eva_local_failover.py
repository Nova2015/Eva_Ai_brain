"""Phase 2 Step 3 — tests for automatic Machine A→B failover + circuit breaker.

All network mocked. URLs/models are throwaway fixtures. The failover decision is
automatic and health-based (never a user toggle); no synchronous health ping is
made — the breaker learns from the real inference calls.
"""
import httpx
import pytest

from eva_local import client as eva_client
from eva_local import health


# ── Fake sync httpx client ───────────────────────────────────────────────────
class _FakeResp:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text

    def json(self):
        return self._json


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler
        self.posts = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None, json=None):
        self.posts.append({"url": url, "headers": headers or {}, "json": json})
        return self._handler(url, headers, json)


def _install(monkeypatch, handler):
    created = []
    monkeypatch.setattr(eva_client.httpx, "Client",
                        lambda *a, **k: created.append(_FakeClient(handler)) or created[-1])
    return created


def _content(text):
    return _FakeResp(200, {"choices": [{"message": {"content": text}}]})


A = "192.168.1.10"
B = "192.168.1.20"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in (
        "EVA_LOCAL_A_URL", "EVA_LOCAL_B_URL", "EVA_LOCAL_A_MODEL", "EVA_LOCAL_B_MODEL",
        "EVA_LOCAL_TEMPERATURE", "EVA_LOCAL_MAX_TOKENS", "EVA_LOCAL_TIMEOUT",
        "EVA_LOCAL_HEALTH_FAIL_THRESHOLD", "EVA_LOCAL_HEALTH_RECOVER_THRESHOLD",
        "EVA_LOCAL_HEALTH_COOLDOWN_S", "EVA_LOCAL_ADMIN", "TRAIN_ADMIN_KEY",
    ):
        monkeypatch.delenv(k, raising=False)
    health.reset()
    yield
    health.reset()


def _both_configured(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_URL", f"http://{A}:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "model-a")
    monkeypatch.setenv("EVA_LOCAL_B_URL", f"http://{B}:8000")
    monkeypatch.setenv("EVA_LOCAL_B_MODEL", "model-b")


# ── A healthy → A used ───────────────────────────────────────────────────────
def test_healthy_uses_machine_a(monkeypatch):
    _both_configured(monkeypatch)

    def handler(url, h, b):
        if A in url:
            return _content("from A")
        raise AssertionError("B should not be used while A is healthy")

    created = _install(monkeypatch, handler)
    assert eva_client.complete_with_failover("hi") == "from A"
    assert all(A in p["url"] for c in created for p in c.posts)


# ── A down → automatic failover to B ─────────────────────────────────────────
def test_failover_to_b_when_a_fails(monkeypatch):
    _both_configured(monkeypatch)

    def handler(url, h, b):
        if A in url:
            raise httpx.ConnectError("A down")
        return _content("from B")

    created = _install(monkeypatch, handler)
    assert eva_client.complete_with_failover("hi") == "from B"
    urls = [p["url"] for c in created for p in c.posts]
    assert any(A in u for u in urls) and any(B in u for u in urls)   # A tried, then B


# ── Breaker opens → A skipped on later requests (no wasted A attempt) ────────
def test_breaker_opens_and_skips_a(monkeypatch):
    _both_configured(monkeypatch)
    monkeypatch.setenv("EVA_LOCAL_HEALTH_FAIL_THRESHOLD", "1")   # open after one fail
    monkeypatch.setenv("EVA_LOCAL_HEALTH_COOLDOWN_S", "999")     # stay open (no half-open)

    def handler(url, h, b):
        if A in url:
            raise httpx.ConnectError("A down")
        return _content("from B")

    created = _install(monkeypatch, handler)
    assert eva_client.complete_with_failover("hi") == "from B"   # A tried→open, B used
    assert any(A in p["url"] for c in created for p in c.posts)
    assert health.breaker_status("A") == "open"

    created.clear()
    assert eva_client.complete_with_failover("hi") == "from B"   # A now skipped
    urls2 = [p["url"] for c in created for p in c.posts]
    assert all(A not in u for u in urls2) and any(B in u for u in urls2)


# ── A recovers via a half-open trial once the cooldown elapses ───────────────
def test_recovery_half_open_returns_to_a(monkeypatch):
    _both_configured(monkeypatch)
    monkeypatch.setenv("EVA_LOCAL_HEALTH_FAIL_THRESHOLD", "1")
    monkeypatch.setenv("EVA_LOCAL_HEALTH_RECOVER_THRESHOLD", "1")
    monkeypatch.setenv("EVA_LOCAL_HEALTH_COOLDOWN_S", "0")       # immediate half-open

    state = {"a_up": False}

    def handler(url, h, b):
        if A in url:
            if not state["a_up"]:
                raise httpx.ConnectError("A down")
            return _content("from A")
        return _content("from B")

    _install(monkeypatch, handler)
    assert eva_client.complete_with_failover("hi") == "from B"   # A fails → open, B used
    assert health.breaker_status("A") in ("open", "half_open")

    state["a_up"] = True
    assert eva_client.complete_with_failover("hi") == "from A"   # half-open trial → A recovers
    assert health.breaker_status("A") == "closed"


# ── No synchronous health ping: only /chat/completions is called ─────────────
def test_no_health_ping_on_request(monkeypatch):
    _both_configured(monkeypatch)
    created = _install(monkeypatch, lambda u, h, b: _content("from A"))
    eva_client.complete_with_failover("hi")
    for c in created:
        for p in c.posts:
            assert p["url"].endswith("/chat/completions")
            assert "/health" not in p["url"] and "/models" not in p["url"]


# ── Both machines down → raises (no external provider reached here) ──────────
def test_all_local_down_raises(monkeypatch):
    _both_configured(monkeypatch)
    _install(monkeypatch, lambda u, h, b: (_ for _ in ()).throw(httpx.ConnectError("down")))
    with pytest.raises(RuntimeError):
        eva_client.complete_with_failover("hi")


# ── Only A configured + A down → raises; B is never invented ─────────────────
def test_only_a_configured_no_invented_b(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_URL", f"http://{A}:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "model-a")
    assert eva_client._configured_machines() == ["A"]

    created = _install(monkeypatch, lambda u, h, b: (_ for _ in ()).throw(httpx.ConnectError("down")))
    with pytest.raises(RuntimeError):
        eva_client.complete_with_failover("hi")
    assert all(B not in p["url"] for c in created for p in c.posts)


# ── Circuit-breaker unit behavior ────────────────────────────────────────────
def test_breaker_open_close_cycle(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_HEALTH_FAIL_THRESHOLD", "2")
    monkeypatch.setenv("EVA_LOCAL_HEALTH_RECOVER_THRESHOLD", "1")
    monkeypatch.setenv("EVA_LOCAL_HEALTH_COOLDOWN_S", "999")
    health.reset()
    assert not health.should_skip("A")            # closed
    health.record("A", ok=False)
    assert not health.should_skip("A")            # 1 < threshold, still closed
    health.record("A", ok=False)
    assert health.should_skip("A")                # opened + cooling
    assert health.breaker_status("A") == "open"
    health.record("A", ok=True)                   # recover_threshold=1 → close
    assert not health.should_skip("A")
    assert health.breaker_status("A") == "closed"


def test_breaker_half_open_after_cooldown(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_HEALTH_FAIL_THRESHOLD", "1")
    monkeypatch.setenv("EVA_LOCAL_HEALTH_COOLDOWN_S", "0")
    health.reset()
    health.record("A", ok=False)
    assert health.breaker_status("A") == "half_open"   # open but cooldown elapsed
    assert not health.should_skip("A")                 # a trial is allowed


# ── /admin/eva-local/status endpoint ─────────────────────────────────────────
def _app():
    from fastapi import FastAPI
    from eva_local import probe
    app = FastAPI()
    app.include_router(probe.router, prefix="/admin/eva-local")
    return app


def test_status_endpoint_admin_and_flag(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("EVA_LOCAL_A_URL", f"http://{A}:8000")   # A configured, B not
    monkeypatch.setenv("TRAIN_ADMIN_KEY", "k")
    health.reset()
    health.record("A", ok=False)
    health.record("A", ok=False)   # default fail_threshold 2 → open

    client = TestClient(_app())

    # Flag off → hidden
    assert client.get("/admin/eva-local/status", headers={"X-Train-Key": "k"}).status_code == 404

    monkeypatch.setenv("EVA_LOCAL_ADMIN", "true")
    # Bad key → rejected
    assert client.get("/admin/eva-local/status").status_code == 403

    r = client.get("/admin/eva-local/status", headers={"X-Train-Key": "k"})
    assert r.status_code == 200
    body = r.json()
    by_id = {m["machine"]: m for m in body["machines"]}
    assert by_id["A"]["configured"] is True and by_id["B"]["configured"] is False
    assert by_id["A"]["breaker"] in ("open", "half_open")
    assert by_id["A"]["failures"] >= 2
