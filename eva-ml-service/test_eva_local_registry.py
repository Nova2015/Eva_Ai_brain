"""Phase 2 Step 7 — registry eva_local schema + registry-first resolution.

Validation is pure. Activation/rollback use a tiny in-memory fake of the
Supabase store (no DB required). Client resolution mocks
model_router.get_eva_local_config. Everything is additive and fail-safe.
"""
import asyncio

import pytest
from fastapi import HTTPException

import model_registry as mreg
import model_router as mr
from eva_local import client as eva_client

VALID_ROUTES = {"general": {"provider": "groq", "model": "some-cloud-model"}}
A_URL = "http://127.0.0.1:11434/v1"
B_URL = "http://192.168.1.20:11434/v1"


# ══════════════════════ 1. Validation (pure) ══════════════════════
def test_valid_eva_local_config_accepted():
    out = mreg._validate_config({"routes": VALID_ROUTES, "eva_local": {
        "enabled": True, "runtime": "ollama",
        "machines": {"A": {"base_url": A_URL, "model": "gemma3:12b", "quant": "q4", "context": 8192}},
        "selection": {"strategy": "configured"},
        "health": {"fail_threshold": 2, "recover_threshold": 1, "cooldown_s": 30},
    }})
    assert out["routes"]["general"]["provider"] == "groq"          # cloud routes intact
    el = out["eva_local"]
    assert el["enabled"] is True and el["runtime"] == "ollama"
    assert el["machines"]["A"] == {"base_url": A_URL, "model": "gemma3:12b", "quant": "q4", "context": 8192}
    assert el["selection"]["strategy"] == "configured"
    assert el["health"] == {"fail_threshold": 2, "recover_threshold": 1, "cooldown_s": 30}


def test_old_config_without_eva_local_still_loads():
    out = mreg._validate_config({"routes": VALID_ROUTES})
    assert out == {"routes": {"general": {"provider": "groq", "model": "some-cloud-model", "fallback": "groq_llama"}}}
    assert "eva_local" not in out


def test_malformed_eva_local_rejected():
    for bad in (
        {"routes": VALID_ROUTES, "eva_local": "not-a-dict"},
        {"routes": VALID_ROUTES, "eva_local": {"machines": "nope"}},
        {"routes": VALID_ROUTES, "eva_local": {"machines": {}}},                 # empty
        {"routes": VALID_ROUTES, "eva_local": {"machines": {"C": {"base_url": A_URL}}}},  # bad key
        {"routes": VALID_ROUTES, "eva_local": {"machines": {"A": "not-a-dict"}}},
        {"routes": VALID_ROUTES, "eva_local": {"enabled": "yes"}},               # not bool
        {"routes": VALID_ROUTES, "eva_local": {"runtime": ""}},                  # empty str
        {"routes": VALID_ROUTES, "eva_local": {"selection": {"strategy": 5}}},   # not str
        {"routes": VALID_ROUTES, "eva_local": {"health": {"fail_threshold": 0}}},  # < 1
        {"routes": VALID_ROUTES, "eva_local": {"health": {"cooldown_s": -1}}},   # negative
    ):
        with pytest.raises(HTTPException):
            mreg._validate_config(bad)


def test_invalid_base_url_rejected():
    for bad_url in ("http://8.8.8.8/v1", "ftp://127.0.0.1", "http://169.254.169.254/v1", "http://u:p@127.0.0.1/v1"):
        with pytest.raises(HTTPException):
            mreg._validate_config({"routes": VALID_ROUTES,
                                   "eva_local": {"machines": {"A": {"base_url": bad_url, "model": "m"}}}})


def test_negative_or_invalid_context_rejected():
    for bad_ctx in (0, -1, 1.5, "8192", True):
        with pytest.raises(HTTPException):
            mreg._validate_config({"routes": VALID_ROUTES,
                                   "eva_local": {"machines": {"A": {"context": bad_ctx}}}})


def test_machine_b_optional_and_recognized_in_config():
    a_only = mreg._validate_config({"routes": VALID_ROUTES,
                                    "eva_local": {"machines": {"A": {"base_url": A_URL, "model": "ma"}}}})
    assert set(a_only["eva_local"]["machines"]) == {"A"}          # B absent, not invented

    both = mreg._validate_config({"routes": VALID_ROUTES, "eva_local": {"machines": {
        "A": {"base_url": A_URL, "model": "ma"}, "B": {"base_url": B_URL, "model": "mb"}}}})
    assert set(both["eva_local"]["machines"]) == {"A", "B"}       # B present, recognized

    b_only = mreg._validate_config({"routes": VALID_ROUTES,
                                    "eva_local": {"machines": {"B": {"base_url": B_URL, "model": "mb"}}}})
    assert set(b_only["eva_local"]["machines"]) == {"B"}          # B-only is valid


# ══════════════════════ 2. Activation / rollback / fetch_active (fake DB) ══════════════════════
class _FakeCursor:
    def __init__(self, store):
        self.store = store
        self._rows = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.split()).strip()
        self._rows = None
        if s.startswith("CREATE TABLE"):
            return
        if "COALESCE(MAX(version), 0)" in s:
            self._rows = [(max([v["version"] for v in self.store], default=0),)]
        elif s.startswith("INSERT INTO model_config_versions"):
            version, created_at, config, notes, status = params
            self.store.append({"version": version, "created_at": created_at, "config": config,
                               "notes": notes, "status": status, "activated_at": None, "retired_at": None})
        elif s.startswith("SELECT status FROM model_config_versions WHERE version"):
            (ver,) = params
            m = [v for v in self.store if v["version"] == ver]
            self._rows = [(m[0]["status"],)] if m else []
        elif "SET status = %s, retired_at = %s WHERE status = %s" in s:
            new_status, retired_at, where_status = params
            for v in self.store:
                if v["status"] == where_status:
                    v["status"], v["retired_at"] = new_status, retired_at
        elif "SET status = %s, activated_at = %s, retired_at = NULL" in s:
            new_status, activated_at, ver = params
            for v in self.store:
                if v["version"] == ver:
                    v["status"], v["activated_at"], v["retired_at"] = new_status, activated_at, None
        elif "WHERE status = %s AND activated_at IS NOT NULL ORDER BY retired_at DESC" in s:
            (where_status,) = params
            c = [v for v in self.store if v["status"] == where_status and v["activated_at"] is not None]
            c.sort(key=lambda v: v["retired_at"] or "", reverse=True)
            self._rows = [(c[0]["version"],)] if c else []
        elif s.startswith("SELECT version, config FROM model_config_versions WHERE status = %s ORDER BY version DESC"):
            (where_status,) = params
            c = [v for v in self.store if v["status"] == where_status]
            c.sort(key=lambda v: v["version"], reverse=True)
            self._rows = [(c[0]["version"], c[0]["config"])] if c else []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows or []


class _FakeConn:
    def __init__(self, store):
        self.store = store

    def cursor(self):
        return _FakeCursor(self.store)


@pytest.fixture
def fake_db(monkeypatch):
    store = []
    monkeypatch.setattr(mreg, "_get_db", lambda: _FakeConn(store))
    monkeypatch.setattr(mreg, "Json", lambda x: x)   # store config as a plain dict
    return store


def test_create_activate_fetch_and_rollback(fake_db):
    v1 = asyncio.run(mreg.create_version(mreg.CreateVersionBody(config={"routes": VALID_ROUTES}), _=True))["version"]
    v2 = asyncio.run(mreg.create_version(mreg.CreateVersionBody(config={
        "routes": VALID_ROUTES,
        "eva_local": {"runtime": "ollama", "machines": {"A": {"base_url": A_URL, "model": "gemma3:12b"}}},
    }), _=True))["version"]

    # Activate v2 → fetch_active exposes eva_local
    asyncio.run(mreg.deploy_version(v2, _=True))
    active = mreg.fetch_active()
    assert active["version"] == v2
    assert active["eva_local"]["machines"]["A"]["model"] == "gemma3:12b"

    # Activate v1 (no eva_local) → v2 retired
    asyncio.run(mreg.deploy_version(v1, _=True))
    assert mreg.fetch_active()["version"] == v1
    assert mreg.fetch_active()["eva_local"] is None          # old config → no eva_local

    # Rollback → v2 re-activated
    rb = asyncio.run(mreg.rollback(_=True))
    assert rb["rolled_back_to"] == v2
    assert mreg.fetch_active()["version"] == v2
    assert mreg.fetch_active()["eva_local"]["machines"]["A"]["model"] == "gemma3:12b"


def test_registry_unavailable_fetch_active_none_and_route_fallback(monkeypatch):
    monkeypatch.setattr(mreg, "_get_db", lambda: None)     # registry down
    assert mreg.fetch_active() is None
    # Router falls back to code defaults, unchanged.
    monkeypatch.setattr(mr, "_registry_cache", {"at": 0.0, "active": None})
    mr.invalidate_registry_cache()
    route = mr.get_route("general")
    assert route["provider"] == mr.MODEL_ROUTES["general"]["provider"]
    assert route["config_version"] is None


# ══════════════════════ 3. Client registry-first resolution ══════════════════════
def _clear_a_env(monkeypatch):
    for k in ("EVA_LOCAL_A_URL", "EVA_LOCAL_A_MODEL", "EVA_LOCAL_RUNTIME",
              "EVA_LOCAL_A_QUANT", "EVA_LOCAL_A_CONTEXT", "EVA_LOCAL_B_URL", "EVA_LOCAL_B_MODEL"):
        monkeypatch.delenv(k, raising=False)


def test_resolve_registry_first(monkeypatch):
    _clear_a_env(monkeypatch)   # nothing in env — prove registry alone works
    monkeypatch.setattr(mr, "get_eva_local_config", lambda: {
        "runtime": "ollama",
        "machines": {"A": {"base_url": A_URL, "model": "reg-model-1", "quant": "q4", "context": 8192}}})
    cfg = eva_client.resolve_machine_config("A")
    assert cfg["base_url"] == A_URL and cfg["model"] == "reg-model-1"
    assert cfg["runtime"] == "ollama" and cfg["quant"] == "q4" and cfg["context"] == 8192


def test_registry_absent_falls_back_to_env(monkeypatch):
    _clear_a_env(monkeypatch)
    monkeypatch.setattr(mr, "get_eva_local_config", lambda: None)   # no registry
    monkeypatch.setenv("EVA_LOCAL_A_URL", A_URL)
    monkeypatch.setenv("EVA_LOCAL_A_MODEL", "env-model")
    cfg = eva_client.resolve_machine_config("A")
    assert cfg["base_url"] == A_URL and cfg["model"] == "env-model"


# httpx mock (sync) for the outgoing-request tests
class _Resp:
    status_code = 200

    def json(self):
        return {"choices": [{"message": {"content": "ok"}}]}


def _install_httpx(monkeypatch, posts):
    class _C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            posts.append({"url": url, "json": json})
            return _Resp()

    monkeypatch.setattr(eva_client.httpx, "Client", lambda *a, **k: _C())


def test_registry_change_changes_outgoing_request_no_code_change(monkeypatch):
    _clear_a_env(monkeypatch)
    posts = []
    _install_httpx(monkeypatch, posts)

    monkeypatch.setattr(mr, "get_eva_local_config",
                        lambda: {"machines": {"A": {"base_url": A_URL, "model": "model-X"}}})
    eva_client.complete("hi")
    assert posts[-1]["url"] == A_URL + "/chat/completions"
    assert posts[-1]["json"]["model"] == "model-X"

    # Change ONLY the registry (model + base_url) — no source edit.
    monkeypatch.setattr(mr, "get_eva_local_config",
                        lambda: {"machines": {"A": {"base_url": "http://192.168.1.50:9000/v1", "model": "model-Y"}}})
    eva_client.complete("hi")
    assert posts[-1]["url"] == "http://192.168.1.50:9000/v1/chat/completions"
    assert posts[-1]["json"]["model"] == "model-Y"


def test_registry_machine_b_recognized_and_absent_not_invented(monkeypatch):
    _clear_a_env(monkeypatch)
    monkeypatch.setattr(mr, "get_eva_local_config", lambda: {"machines": {
        "A": {"base_url": A_URL, "model": "ma"}, "B": {"base_url": B_URL, "model": "mb"}}})
    assert eva_client._configured_machines() == ["A", "B"]

    monkeypatch.setattr(mr, "get_eva_local_config", lambda: {"machines": {"A": {"base_url": A_URL, "model": "ma"}}})
    assert eva_client._configured_machines() == ["A"]     # B not invented


# ══════════════════════ 4. Cloud/default unchanged ══════════════════════
def test_cloud_providers_routes_and_defaults_unchanged():
    assert mr.PROVIDER_ORDER == ["groq", "gemini", "openrouter", "openai", "local"]
    assert "eva_local" not in mr.PROVIDER_ORDER          # never in the cloud cascade / never default
    assert mr.MODEL_ROUTES["general"]["provider"] == "groq"
    # Step 6: eva_local is now registry-routable (shadow-first), but the cloud
    # providers and default are unchanged.
    assert mreg.ALLOWED_PROVIDERS == {"groq", "gemini", "eva_local"}
