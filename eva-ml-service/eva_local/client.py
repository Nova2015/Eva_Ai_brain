"""
Phase 2 · Step 2 — EVA Server Local inference client (config-driven).
====================================================================
Calls a configured OpenAI-compatible EVA Server Local endpoint. Every value —
base URL, model, runtime, quant, context, temperature, max_tokens, timeout —
comes from configuration; NOTHING is hardcoded and no numeric default is
invented. Returns the assistant content string, matching the existing provider
adapter contract in model_router.py (`_call_*` return a str, raise on failure).

Scope (Step 2): Machine A ONLY. This client never contacts Machine B, even if
Machine B is configured. Automatic A→B failover, circuit breaking, and health
polling are Step 3 and deliberately absent here — see the guard in complete().

Config source (Step 2): environment bootstrap. Resolution is isolated in
resolve_machine_config() so Step 7 can overlay the Supabase registry ahead of
env WITHOUT changing this client's external contract.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

import httpx

from .probe import validate_base_url  # reuse the Step-1 SSRF validator

logger = logging.getLogger(__name__)

# Machine id -> the env var names that hold its config. Machine B is resolvable
# for Step 3 but MUST NOT be used by this Step-2 client.
_MACHINE_ENV: Dict[str, Dict[str, str]] = {
    "A": {"url": "EVA_LOCAL_A_URL", "model": "EVA_LOCAL_A_MODEL",
          "quant": "EVA_LOCAL_A_QUANT", "context": "EVA_LOCAL_A_CONTEXT"},
    "B": {"url": "EVA_LOCAL_B_URL", "model": "EVA_LOCAL_B_MODEL",
          "quant": "EVA_LOCAL_B_QUANT", "context": "EVA_LOCAL_B_CONTEXT"},
}

# Step 2 targets exactly one machine. Step 3 introduces automatic A→B selection.
PRIMARY_MACHINE = "A"

# Matches the request timeout the existing _call_openai_compatible adapter uses
# (httpx.Client(timeout=60)); overridable via EVA_LOCAL_TIMEOUT. Not a
# generation default — a safety bound so a call can never hang forever.
_CONTRACT_TIMEOUT_S = 60.0


class EvaLocalConfigError(RuntimeError):
    """Required EVA Server Local configuration is missing or invalid."""


def _env(name: str) -> Optional[str]:
    v = (os.getenv(name, "") or "").strip()
    return v or None


def _env_int(name: str) -> Optional[int]:
    raw = _env(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        raise EvaLocalConfigError(f"{name} must be an integer")


def _env_float(name: str) -> Optional[float]:
    raw = _env(name)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        raise EvaLocalConfigError(f"{name} must be a number")


def _registry_eva_local() -> Dict[str, Any]:
    """Optional eva_local config from the active model registry (Phase 2 Step 7).
    Fail-safe: any import/lookup error yields {} so the env bootstrap is used and
    behaviour is unchanged when the registry is absent, inactive, or malformed.
    Imported lazily to avoid an import cycle with model_router."""
    try:
        from model_router import get_eva_local_config
        return get_eva_local_config() or {}
    except Exception:
        return {}


def _reg_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def resolve_machine_config(machine_id: str = PRIMARY_MACHINE) -> Dict[str, Any]:
    """Resolve ONE machine's configuration: REGISTRY config first, then the
    environment bootstrap (Phase 2 Step 7).

    Required (raise EvaLocalConfigError if missing/invalid): base_url, model.
    Optional values are None when unset — never invented. With no registry
    override this is exactly the Step-2 env behaviour, so backward compatibility
    is preserved.
    """
    keys = _MACHINE_ENV.get(machine_id)
    if keys is None:
        raise EvaLocalConfigError(f"unknown machine {machine_id!r}")

    reg = _registry_eva_local()
    rmachine = ((reg.get("machines") or {}).get(machine_id)) or {}

    raw_url = _reg_str(rmachine.get("base_url")) or _env(keys["url"])
    if not raw_url:
        raise EvaLocalConfigError(f"{keys['url']} is not configured (registry or env)")
    base_url = validate_base_url(raw_url)
    if base_url is None:
        raise EvaLocalConfigError(f"{keys['url']} is not a valid LAN HTTP(S) URL")

    model = _reg_str(rmachine.get("model")) or _env(keys["model"])
    if not model:
        raise EvaLocalConfigError(f"{keys['model']} is not configured (registry or env)")

    context = rmachine.get("context")
    if context is None:
        context = _env_int(keys["context"])

    return {
        "machine": machine_id,
        "base_url": base_url,
        "model": model,
        "runtime": _reg_str(reg.get("runtime")) or _env("EVA_LOCAL_RUNTIME"),
        "quant": _reg_str(rmachine.get("quant")) or _env(keys["quant"]),
        "context": context,
        # Generation params stay env-only (not part of the registry eva_local
        # schema). A configured value overrides; otherwise None so the caller's
        # value (the existing contract) is used, and unset stays unset.
        "temperature": _env_float("EVA_LOCAL_TEMPERATURE"),
        "max_tokens": _env_int("EVA_LOCAL_MAX_TOKENS"),
        "timeout_s": _env_float("EVA_LOCAL_TIMEOUT"),
    }


def _build_messages(prompt: str, system: str, history: Optional[List[Dict]]) -> List[Dict[str, str]]:
    messages: List[Dict[str, str]] = [{"role": "system", "content": system or ""}]
    for h in (history or []):
        messages.append({"role": h.get("role", "user"), "content": h.get("content", "")})
    messages.append({"role": "user", "content": prompt})
    return messages


def complete(prompt: str, model: Optional[str] = None, system: str = "",
             history: Optional[List[Dict]] = None,
             max_tokens: Optional[int] = None,
             temperature: Optional[float] = None,
             machine_id: str = PRIMARY_MACHINE) -> str:
    """Config-driven OpenAI-compatible completion against the configured EVA
    Server Local machine (Machine A in Step 2).

    Returns the assistant content string (existing provider contract). Raises on
    any failure. This is the PER-MACHINE primitive: it targets exactly the given
    machine and does NOT fail over. Automatic A→B selection lives in
    complete_with_failover() below (Step 3).
    """
    cfg = resolve_machine_config(machine_id)  # raises EvaLocalConfigError (incl. unknown machine)

    # Config is authoritative for the model; the caller's value is only a floor.
    send_model = cfg["model"] or (model or "").strip()
    if not send_model:
        raise EvaLocalConfigError("no EVA Server Local model configured")

    # Configured generation params win; else fall back to the caller's (existing
    # contract). A param is sent ONLY when a value actually exists — no invented
    # numbers.
    send_max_tokens = cfg["max_tokens"] if cfg["max_tokens"] is not None else max_tokens
    send_temperature = cfg["temperature"] if cfg["temperature"] is not None else temperature
    timeout_s = cfg["timeout_s"] if cfg["timeout_s"] is not None else _CONTRACT_TIMEOUT_S

    body: Dict[str, Any] = {"model": send_model, "messages": _build_messages(prompt, system, history)}
    if send_max_tokens is not None:
        body["max_tokens"] = send_max_tokens
    if send_temperature is not None:
        body["temperature"] = send_temperature

    # Local OpenAI-compatible servers ignore the bearer token; a static
    # non-secret value satisfies servers that still require the header. No cloud
    # API key is required or sent. EVA_LOCAL_A_URL must already include any path
    # prefix the runtime needs (e.g. /v1) — no runtime-specific path is assumed.
    headers = {"Authorization": "Bearer eva-local"}
    url = f"{cfg['base_url']}/chat/completions"

    try:
        with httpx.Client(timeout=timeout_s) as client:
            r = client.post(url, headers=headers, json=body)
    except Exception as e:
        # Log the type only — never the body, which contains the user prompt.
        logger.warning("eva_local %s request failed: %s", cfg["machine"], type(e).__name__)
        raise RuntimeError(f"eva_local request failed: {type(e).__name__}")

    if r.status_code != 200:
        # r.text may echo request/prompt fragments; cap it and keep it out of
        # any user-facing surface (route_and_call already puts errors in logs
        # and the admin-only `errors` field, never in `answer`).
        raise RuntimeError(f"eva_local {r.status_code}: {r.text[:200]}")

    try:
        content = r.json()["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError("eva_local malformed response")

    content = (content or "").strip()
    if not content:
        raise RuntimeError("eva_local empty response")
    return content


def _configured_machines() -> List[str]:
    """Machines with a base URL configured (REGISTRY or env), in A-preferred
    order. A machine absent from both is simply not listed — never invented, so
    Machine B stays optional (A-only, B-only, and A+B are all valid)."""
    reg_machines = _registry_eva_local().get("machines") or {}
    out: List[str] = []
    for m in ("A", "B"):
        reg_url = _reg_str((reg_machines.get(m) or {}).get("base_url"))
        if reg_url or _env(_MACHINE_ENV[m]["url"]) is not None:
            out.append(m)
    return out


def complete_with_failover(prompt: str, model: Optional[str] = None, system: str = "",
                           history: Optional[List[Dict]] = None,
                           max_tokens: Optional[int] = None,
                           temperature: Optional[float] = None) -> str:
    """Phase 2 · Step 3 — automatic Machine A→B failover.

    Machine A is preferred; Machine B is used automatically when A is unhealthy
    (its breaker is open and cooling) or when an A request fails at call time.
    The decision is health-based and automatic — never a user toggle. External
    providers are NOT reached here: on total local failure this raises, and
    route_and_call's existing cascade decides what happens next.

    No synchronous health ping: each machine is tried by making the real request;
    the circuit breaker (eva_local.health) remembers outcomes so a failing
    machine is skipped on subsequent requests until a half-open trial.
    """
    from . import health

    configured = _configured_machines()
    if not configured:
        raise EvaLocalConfigError(
            "no EVA Server Local machine configured (set EVA_LOCAL_A_URL and/or EVA_LOCAL_B_URL)"
        )

    # Health-priority order: machines not currently being skipped come first
    # (A-preferred among them); any skipped machine goes last so local is ALWAYS
    # attempted rather than failing straight through to an external provider.
    healthy = [m for m in configured if not health.should_skip(m)]
    skipping = [m for m in configured if health.should_skip(m)]
    order = healthy + skipping

    errors: List[str] = []
    for machine_id in order:
        try:
            answer = complete(prompt, model=model, system=system, history=history,
                              max_tokens=max_tokens, temperature=temperature,
                              machine_id=machine_id)
            health.record(machine_id, ok=True)
            return answer
        except EvaLocalConfigError as e:
            # Misconfiguration of THIS machine (e.g. no model) — not a runtime
            # health failure. Try the next configured machine.
            errors.append(f"{machine_id}: config")
            continue
        except Exception as e:
            health.record(machine_id, ok=False, code=type(e).__name__)
            errors.append(f"{machine_id}: {type(e).__name__}")
            continue

    raise RuntimeError(f"eva_local all machines failed: {'; '.join(errors)}")
