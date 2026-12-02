"""Phase 2 Step 2 — tests for the config-driven EVA Server Local client.

All network is mocked. Model ids / URLs below are throwaway fixtures, never
defaults — the whole point is that changing config changes the outgoing request
with no code change. Machine A only; Machine B must never be contacted.
"""
import httpx
import pytest

from eva_local import client as eva_client


# ── Fake sync httpx client ───────────────────────────────────────────────────
class _FakeResp:
    def __init__(self, status_code=200, json_data=None, text="", raise_json=False):
        self.status_code = status_code
        self._json = json_data
        self.text = text
        self._raise = raise_json

    def json(self):
        if self._raise:
            raise ValueError("malformed json")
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

    def factory(*args, **kwargs):
        c = _FakeClient(handler)
        created.append(c)
        return c

    monkeypatch.setattr(eva_client.httpx, "Client", factory)
    return created


def _ok(content="local-answer"):
    return lambda url, headers, body: _FakeResp(200, {"choices": [{"message": {"content": content}}]})


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in (
        "EVA_LOCAL_ENABLED", "EVA_LOCAL_RUNTIME", "EVA_LOCAL_A_URL", "EVA_LOCAL_B_URL",
        "EVA_LOCAL_A_MODEL", "EVA_LOCAL_B_MODEL", "EVA_LOCAL_A_QUANT", "EVA_LOCAL_B_QUANT",
        "EVA_LOCAL_A_CONTEXT", "EVA_LOCAL_B_CONTEXT", "EVA_LOCAL_TEMPERATURE",
        "EVA_LOCAL_MAX_TOKENS", "EVA_LOCAL_TIMEOUT",
    ):
        monkeypatch.delenv(k, raising=False)
    yield


# ── Test 1 — successful local completion, config-driven params ───────────────
def test_successful_local_completion(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.10:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "cfg-model-1")
    monkeypatch.setenv("EVA_LOCAL_MAX_TOKENS", "256")
    monkeypatch.setenv("EVA_LOCAL_TEMPERATURE", "0.1")
    created = _install(monkeypatch, _ok("hello from local"))

    out = eva_client.complete("hi", model="ignored", system="sys",
                              history=[{"role": "user", "content": "prev"}],
                              max_tokens=1024, temperature=0.5)
    assert out == "hello from local"

    post = created[0].posts[0]
    assert post["url"] == "http://192.168.1.10:8000/chat/completions"
    assert post["json"]["model"] == "cfg-model-1"
    assert post["json"]["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prev"},
        {"role": "user", "content": "hi"},
    ]
    # Configured generation params override the caller's.
    assert post["json"]["max_tokens"] == 256
    assert post["json"]["temperature"] == 0.1


def test_generation_params_fall_back_to_caller_then_absent(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.10:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "cfg-model-1")
    # No EVA_LOCAL_MAX_TOKENS / TEMPERATURE → the caller's values are used.
    created = _install(monkeypatch, _ok())
    eva_client.complete("hi", max_tokens=777, temperature=0.9)
    body = created[0].posts[0]["json"]
    assert body["max_tokens"] == 777 and body["temperature"] == 0.9

    # Neither configured nor supplied → the param is not sent (no invented value).
    created2 = _install(monkeypatch, _ok())
    eva_client.complete("hi")
    body2 = created2[0].posts[0]["json"]
    assert "max_tokens" not in body2 and "temperature" not in body2


# ── Test 2 — model substitution via config only ──────────────────────────────
def test_model_substitution_no_code_change(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.10:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "model-alpha")
    created = _install(monkeypatch, _ok())
    eva_client.complete("hi")
    assert created[0].posts[0]["json"]["model"] == "model-alpha"

    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "model-beta")
    created2 = _install(monkeypatch, _ok())
    eva_client.complete("hi")
    assert created2[0].posts[0]["json"]["model"] == "model-beta"


# ── Test 3 — base URL substitution via config only ───────────────────────────
def test_base_url_substitution_no_code_change(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "m")
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.11:9000")
    created = _install(monkeypatch, _ok())
    eva_client.complete("hi")
    assert created[0].posts[0]["url"] == "http://192.168.1.11:9000/chat/completions"

    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.99:1234/v1")
    created2 = _install(monkeypatch, _ok())
    eva_client.complete("hi")
    assert created2[0].posts[0]["url"] == "http://192.168.1.99:1234/v1/chat/completions"


# ── Test 4 — works with NO cloud API keys ────────────────────────────────────
def test_local_completion_without_cloud_keys(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.10:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "m")
    created = _install(monkeypatch, _ok("answer with no cloud keys"))

    out = eva_client.complete("hi")
    assert out == "answer with no cloud keys"
    # No real cloud key is required or sent; the bearer is a static non-secret.
    assert created[0].posts[0]["headers"].get("Authorization") == "Bearer eva-local"


# ── Test 5 — invalid configuration errors clearly (no silent default) ────────
def test_missing_config_raises(monkeypatch):
    created = _install(monkeypatch, _ok())
    # Missing base URL
    with pytest.raises(eva_client.EvaLocalConfigError):
        eva_client.complete("hi")
    # Missing model (URL present)
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.10:8000")
    with pytest.raises(eva_client.EvaLocalConfigError):
        eva_client.complete("hi")
    assert created == []          # nothing was ever posted


# ── Test 6 — the per-machine complete() does NOT fail over ───────────────────
# (Step 3 adds A→B failover in complete_with_failover, tested separately. The
# single-machine primitive must still target exactly one machine.)
def test_single_complete_is_per_machine_no_failover(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.10:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "model-a")
    monkeypatch.setenv("EVA_LOCAL_B_URL", "http://192.168.1.20:8000")
    monkeypatch.setenv("EVA_LOCAL_B_MODEL", "model-b")

    def handler(url, headers, body):
        if "192.168.1.20" in url:                 # Machine B — single complete() must not touch it
            raise AssertionError("complete() (Machine A) must not contact Machine B")
        raise httpx.ConnectError("machine A down")

    created = _install(monkeypatch, handler)
    with pytest.raises(RuntimeError):
        eva_client.complete("hi")                 # default Machine A; no failover
    assert all("192.168.1.20" not in p["url"] for c in created for p in c.posts)

    # Step 3: Machine B is now a valid EXPLICIT per-machine target.
    _install(monkeypatch, _ok("from B directly"))
    assert eva_client.complete("hi", machine_id="B") == "from B directly"


# ── Test 7 — SSRF: unsafe configured base URLs rejected before any request ───
def test_ssrf_unsafe_base_url_rejected(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "m")
    created = _install(monkeypatch, _ok())
    for bad in ("http://8.8.8.8:80", "ftp://192.168.1.5:8000",
                "http://user:pass@192.168.1.5:8000", "http://169.254.169.254/latest"):
        monkeypatch.setenv("EVA_LOCAL_A_URL", bad)
        with pytest.raises(eva_client.EvaLocalConfigError):
            eva_client.complete("hi")
    assert created == []          # never fetched


# ── Malformed / non-200 responses handled safely ─────────────────────────────
def test_bad_responses_raise_safely(monkeypatch):
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.10:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "m")

    _install(monkeypatch, lambda u, h, b: _FakeResp(500, text="boom"))
    with pytest.raises(RuntimeError):
        eva_client.complete("hi")

    _install(monkeypatch, lambda u, h, b: _FakeResp(200, raise_json=True))
    with pytest.raises(RuntimeError):
        eva_client.complete("hi")

    _install(monkeypatch, lambda u, h, b: _FakeResp(200, {"choices": [{"message": {"content": "   "}}]}))
    with pytest.raises(RuntimeError):        # empty content
        eva_client.complete("hi")


# ── Adapter wiring — model_router._dispatch routes eva_local to the client ────
def test_dispatch_routes_eva_local_to_client(monkeypatch):
    import model_router as mr
    monkeypatch.setenv("EVA_LOCAL_A_URL", "http://192.168.1.10:8000")
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "router-model")
    created = _install(monkeypatch, _ok("via dispatch"))

    out = mr._dispatch("eva_local", "hi", "router-model", "sys", None, 128, 0.2)
    assert out == "via dispatch"
    assert created[0].posts[0]["json"]["model"] == "router-model"
    # eva_local is registered but NOT part of the automatic cascade / default.
    assert "eva_local" in mr.PROVIDER_SPECS
    assert "eva_local" not in mr.PROVIDER_ORDER
