"""
Phase 2 · Step 1 — EVA Server Local discovery probe (READ-ONLY).
================================================================
Discovery only. Probes the configured Machine A / Machine B inference
endpoints for liveness, an OpenAI-compatible model list, and — only when the
runtime actually exposes them — runtime/VRAM metadata. It performs NO
inference, sends NO prompts, sends NO credentials, changes NO routing, and
holds NO secrets.

What this file deliberately is NOT (later, separately-approved steps):
  * no eva_local provider adapter / _call_eva_local
  * no Machine A→B failover, circuit breaker, health poller, or /status
  * no gateway / cloudflared / streaming failover / credential storage
  * no model / quant / context / runtime selection or defaults

Config source (Step 1): environment bootstrap ONLY —
  EVA_LOCAL_ENABLED · EVA_LOCAL_RUNTIME · EVA_LOCAL_A_URL · EVA_LOCAL_B_URL
Nothing is hardcoded (no URL, host, port, model, quant, context, or runtime).
The Supabase model registry does not yet expose an eva_local machine block
(model_registry.fetch_active() returns routing config only); when Step 7 adds
that block, _resolve_config() gains a registry-first path ahead of this env
fallback. Absent config yields a clear "unconfigured" result — never an
invented value.

Admin surface is gated by BOTH:
  * the EVA_LOCAL_ADMIN feature flag (default OFF → 404, surface hidden), and
  * the existing X-Train-Key / TRAIN_ADMIN_KEY admin convention.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException

logger = logging.getLogger(__name__)
router = APIRouter()

_MACHINE_IDS = ("A", "B")
_MACHINE_URL_ENV = {"A": "EVA_LOCAL_A_URL", "B": "EVA_LOCAL_B_URL"}
_ALLOWED_SCHEMES = ("http", "https")
_PROBE_TIMEOUT_S = 3.0


# ── Feature flag + admin auth ────────────────────────────────────────────────
def _flag_enabled(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in ("1", "true", "yes", "on")


def _require_probe_surface() -> bool:
    """The discovery surface is OFF unless EVA_LOCAL_ADMIN is enabled. A 404
    keeps the endpoint invisible when the flag is off — for everyone, before
    auth is even considered (this dependency is listed first)."""
    if not _flag_enabled("EVA_LOCAL_ADMIN"):
        raise HTTPException(status_code=404, detail="Not Found")
    return True


def require_train_admin(x_train_key: Optional[str] = Header(None, alias="X-Train-Key")) -> bool:
    """Same contract as model_registry / dataset_center: open when
    TRAIN_ADMIN_KEY is unset, otherwise the X-Train-Key header must match.
    Defined locally (not imported) so this probe carries no DB/Supabase import
    weight — reuse of the *mechanism*, not duplication of unrelated code."""
    admin_key = os.getenv("TRAIN_ADMIN_KEY", "")
    if admin_key and x_train_key != admin_key:
        raise HTTPException(status_code=403, detail="X-Train-Key required")
    return True


# ── SSRF-safe base-URL validation (reusable by the Step 2 eva_local client) ──
def _host_is_safe(host: str) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # A hostname (LAN names are legitimate targets). Not resolved here — the
        # probe is admin-triggered, read-only, and never sends credentials.
        return True
    # Block link-local (169.254.x — Python counts this as "private", so it must
    # be excluded explicitly to reject the cloud metadata endpoint), plus
    # unspecified/multicast/reserved. A literal IP is otherwise allowed only when
    # private or loopback — never a public address.
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return False
    return ip.is_private or ip.is_loopback


def validate_base_url(raw: Optional[str]) -> Optional[str]:
    """Return a normalized base URL if it is a safe LAN-style HTTP(S) target,
    else None. Rejects non-HTTP(S) schemes, embedded credentials, missing host,
    and public/link-local IP literals. Intentionally strict and NOT a general
    URL fetcher; kept reusable for the later eva_local client."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        u = urlparse(raw)
    except Exception:
        return None
    if u.scheme not in _ALLOWED_SCHEMES:
        return None
    if u.username or u.password:
        return None
    if not u.hostname or not _host_is_safe(u.hostname):
        return None
    return raw.rstrip("/")


# ── Config resolution (Step 1: env bootstrap only) ───────────────────────────
def _resolve_config() -> Dict[str, Any]:
    return {
        "enabled": _flag_enabled("EVA_LOCAL_ENABLED"),
        # Operator-configured runtime label. This is config, not a discovered
        # value; /health may refine it below. None when unset — never invented.
        "runtime": (os.getenv("EVA_LOCAL_RUNTIME", "") or "").strip() or None,
        "urls": {mid: (os.getenv(env, "") or "").strip() for mid, env in _MACHINE_URL_ENV.items()},
    }


# ── Parsing helpers (no fabrication; unknown → None/[]) ──────────────────────
def _parse_models(payload: Any) -> List[str]:
    """OpenAI-compatible model list: {"data":[{"id":...}]}. Also tolerates a
    bare list or {"models":[...]}. Returns [] on anything unexpected."""
    try:
        if isinstance(payload, dict):
            items = payload.get("data")
            if items is None:
                items = payload.get("models")
        else:
            items = payload
        if not isinstance(items, list):
            return []
        out: List[str] = []
        for it in items:
            if isinstance(it, dict):
                mid = it.get("id") or it.get("name") or it.get("model")
                if isinstance(mid, str) and mid:
                    out.append(mid)
            elif isinstance(it, str) and it:
                out.append(it)
        return out
    except Exception:
        return []


def _extract_optional(payload: Any, keys) -> Optional[Any]:
    if isinstance(payload, dict):
        for k in keys:
            v = payload.get(k)
            if v is not None:
                return v
    return None


# ── The probe ────────────────────────────────────────────────────────────────
async def probe_machine(machine_id: str, base_url: Optional[str],
                        configured_runtime: Optional[str] = None,
                        timeout_s: float = _PROBE_TIMEOUT_S) -> Dict[str, Any]:
    """Read-only liveness + model listing for ONE configured machine.

    Never performs inference, never sends a prompt or credentials, never raises.
    Unknown fields are None; an unreachable/unconfigured machine returns
    reachable=False with safe diagnostic metadata only.
    """
    result: Dict[str, Any] = {
        "machine": machine_id,
        "reachable": False,
        "models_available": [],
        "runtime": configured_runtime,  # may be refined by /health if it exposes one
        "vram": None,
        "latency_ms": None,
        "detail": None,
    }

    safe = validate_base_url(base_url)
    if safe is None:
        result["detail"] = "unconfigured" if not (base_url or "").strip() else "invalid_base_url"
        return result

    t0 = time.perf_counter()
    reached = False
    try:
        # No auth headers, no request body: liveness/metadata only.
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            # /health
            try:
                hr = await client.get(f"{safe}/health")
                reached = True
                result["latency_ms"] = int((time.perf_counter() - t0) * 1000)
                if hr.status_code < 400:
                    try:
                        hj = hr.json()
                    except Exception:
                        hj = None
                    rt = _extract_optional(hj, ("runtime", "engine", "server"))
                    if isinstance(rt, str) and rt:
                        result["runtime"] = rt
                    result["vram"] = _extract_optional(hj, ("vram", "vram_mb", "gpu_memory", "gpu_mem"))
            except Exception as e:
                logger.debug("eva_local probe %s /health: %s", machine_id, type(e).__name__)

            # /models (OpenAI-compatible listing)
            try:
                mr = await client.get(f"{safe}/models")
                reached = True
                if result["latency_ms"] is None:
                    result["latency_ms"] = int((time.perf_counter() - t0) * 1000)
                if mr.status_code < 400:
                    try:
                        result["models_available"] = _parse_models(mr.json())
                    except Exception:
                        result["models_available"] = []
            except Exception as e:
                logger.debug("eva_local probe %s /models: %s", machine_id, type(e).__name__)
    except Exception as e:
        logger.debug("eva_local probe %s: %s", machine_id, type(e).__name__)

    result["reachable"] = reached
    result["detail"] = "ok" if reached else "unreachable"
    return result


async def probe_all() -> Dict[str, Any]:
    """Probe every configured machine concurrently. Read-only."""
    cfg = _resolve_config()
    urls = cfg["urls"]
    results = await asyncio.gather(*[
        probe_machine(mid, urls.get(mid), cfg["runtime"]) for mid in _MACHINE_IDS
    ])
    return {"enabled": cfg["enabled"], "machines": list(results)}


@router.get("/probe", dependencies=[Depends(_require_probe_surface), Depends(require_train_admin)])
async def eva_local_probe() -> Dict[str, Any]:
    """GET /admin/eva-local/probe — read-only discovery of the configured
    Machine A / Machine B endpoints. Admin-only, gated by EVA_LOCAL_ADMIN,
    performs NO inference."""
    return await probe_all()


@router.get("/status", dependencies=[Depends(_require_probe_surface), Depends(require_train_admin)])
async def eva_local_status() -> Dict[str, Any]:
    """GET /admin/eva-local/status — read-only view of the automatic A→B
    failover state (Step 3): each machine's circuit-breaker status and whether
    it is currently being skipped. Admin-only, gated by EVA_LOCAL_ADMIN. Reads
    in-memory breaker state only — sends NO request and performs NO inference."""
    from . import health
    cfg = _resolve_config()
    snap = health.snapshot()
    machines = []
    for mid in _MACHINE_IDS:
        entry = dict(snap.get(mid, {}))
        entry["machine"] = mid
        entry["configured"] = bool((cfg["urls"].get(mid) or "").strip())
        machines.append(entry)
    return {"enabled": cfg["enabled"], "machines": machines}
