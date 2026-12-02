"""
Update 54 — Model Registry
==========================
Versioned model-routing configuration on Supabase, with real deploy/rollback.

What "a model version" is on this stack, honestly: the chat LLMs are hosted
APIs (Groq/Gemini), so the deployable unit is the ROUTING CONFIGURATION —
which provider/model serves each intent, with which fallback. The registry
stores immutable config versions; exactly one may be ACTIVE; model_router
reads the active config (cached, fail-safe to the code defaults), so a
deploy changes live routing within the cache TTL with no code push, and
rollback re-activates the previously active version.

Evaluation metrics attach to the active version (the backend eval harness
pushes summaries here), giving version -> metrics lineage for comparison.

Read-only elsewhere: LoRA adapter repos (env on the backend) and the
embedder (changing EMBED_MODEL invalidates every stored pgvector embedding,
so it must never be hot-swapped from a dashboard).

Auth: X-Train-Key vs env TRAIN_ADMIN_KEY on mutations, open metadata reads.
"""

import json
import logging
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from hybrid_rag_v2 import _get_db

try:
    from psycopg2.extras import Json
except ImportError:
    Json = None

logger = logging.getLogger(__name__)
router = APIRouter()

ADMIN_KEY = os.getenv("TRAIN_ADMIN_KEY", "")

KNOWN_INTENTS = {"code", "document", "learning", "analysis", "security", "search", "general"}
# eva_local (Phase 2 Step 6) is routable from the registry, but shadow-first:
# selecting it records a shadow decision while the cloud path still serves the
# answer (see model_router.route_and_call). It is NOT in PROVIDER_ORDER and is
# never the default.
ALLOWED_PROVIDERS = {"groq", "gemini", "eva_local"}

STATUS_DRAFT = "DRAFT"
STATUS_ACTIVE = "ACTIVE"
STATUS_RETIRED = "RETIRED"


def require_train_admin(x_train_key: Optional[str] = Header(None, alias="X-Train-Key")) -> bool:
    if ADMIN_KEY and x_train_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="X-Train-Key required")
    return True


def _now() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


_tables_ready = False


def _db():
    global _tables_ready
    conn = _get_db()
    if conn is None:
        raise HTTPException(status_code=503, detail="Registry store (Supabase) unavailable")
    if not _tables_ready:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS model_config_versions (
                    version INTEGER PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    config JSONB NOT NULL,
                    notes TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'DRAFT',
                    activated_at TEXT,
                    retired_at TEXT,
                    metrics JSONB NOT NULL DEFAULT '[]'
                )""")
        _tables_ready = True
    return conn


def fetch_active() -> Optional[Dict[str, Any]]:
    """Used by model_router. Returns {"version": n, "routes": {...},
    "eva_local": {...}|None} or None. Raises nothing — router falls back to code
    defaults on any failure. `eva_local` is additive: existing consumers read
    only `routes`/`version` and are unaffected."""
    try:
        conn = _get_db()
        if conn is None:
            return None
        with conn.cursor() as cur:
            cur.execute(
                "SELECT version, config FROM model_config_versions "
                "WHERE status = %s ORDER BY version DESC LIMIT 1",
                (STATUS_ACTIVE,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        cfg = row[1] or {}
        return {"version": row[0], "routes": cfg.get("routes", {}), "eva_local": cfg.get("eva_local")}
    except Exception as e:
        logger.warning("registry fetch_active failed: %s", type(e).__name__)
        return None


def _validate_config(config: Dict[str, Any]) -> Dict[str, Any]:
    routes = config.get("routes")
    if not isinstance(routes, dict) or not routes:
        raise HTTPException(status_code=400, detail="config.routes must be a non-empty object")
    clean: Dict[str, Any] = {}
    for intent, route in routes.items():
        if intent not in KNOWN_INTENTS:
            raise HTTPException(status_code=400, detail=f"Unknown intent '{intent}'. Known: {sorted(KNOWN_INTENTS)}")
        if not isinstance(route, dict):
            raise HTTPException(status_code=400, detail=f"routes.{intent} must be an object")
        provider = str(route.get("provider") or "")
        model = str(route.get("model") or "")
        fallback = str(route.get("fallback") or "groq_llama")
        if provider not in ALLOWED_PROVIDERS:
            raise HTTPException(status_code=400, detail=f"routes.{intent}.provider must be one of {sorted(ALLOWED_PROVIDERS)}")
        # eva_local resolves its model from the eva_local config block per machine,
        # so a route model is optional for it; every cloud provider still requires one.
        if not model and provider != "eva_local":
            raise HTTPException(status_code=400, detail=f"routes.{intent}.model is required")
        clean[intent] = {"provider": provider, "model": model, "fallback": fallback}
    result: Dict[str, Any] = {"routes": clean}
    # Optional, additive eva_local block (Phase 2 Step 7). Absent => unchanged
    # behaviour: cloud routes only, exactly as before.
    if config.get("eva_local") is not None:
        result["eva_local"] = _validate_eva_local(config["eva_local"])
    return result


_EVA_LOCAL_MACHINES = ("A", "B")


def _validate_eva_local(block: Any) -> Dict[str, Any]:
    """Validate the OPTIONAL eva_local registry block (Phase 2 Step 7).

    Every field is optional (Machine B may be absent; A-only / B-only / A+B are
    all valid). Nothing is defaulted or invented — only what the operator
    supplied is kept. Rejects malformed blocks, bad base_urls (reusing the
    Step-1 SSRF policy), and non-positive context.
    """
    if not isinstance(block, dict):
        raise HTTPException(status_code=400, detail="config.eva_local must be an object")
    clean: Dict[str, Any] = {}

    if "enabled" in block:
        if not isinstance(block["enabled"], bool):
            raise HTTPException(status_code=400, detail="eva_local.enabled must be a boolean")
        clean["enabled"] = block["enabled"]

    if "runtime" in block:
        rt = block["runtime"]
        if not isinstance(rt, str) or not rt.strip():
            raise HTTPException(status_code=400, detail="eva_local.runtime must be a non-empty string")
        clean["runtime"] = rt.strip()

    if "machines" in block:
        machines = block["machines"]
        if not isinstance(machines, dict) or not machines:
            raise HTTPException(status_code=400, detail="eva_local.machines must be a non-empty object")
        # Reuse the Step-1 SSRF validator; import lazily to avoid any import cycle.
        from eva_local.probe import validate_base_url
        clean_machines: Dict[str, Any] = {}
        for mid, mdef in machines.items():
            if mid not in _EVA_LOCAL_MACHINES:
                raise HTTPException(status_code=400,
                                    detail=f"eva_local.machines key must be one of {list(_EVA_LOCAL_MACHINES)}, got '{mid}'")
            if not isinstance(mdef, dict):
                raise HTTPException(status_code=400, detail=f"eva_local.machines.{mid} must be an object")
            cm: Dict[str, Any] = {}
            if "base_url" in mdef:
                safe = validate_base_url(str(mdef.get("base_url") or ""))
                if safe is None:
                    raise HTTPException(status_code=400,
                                        detail=f"eva_local.machines.{mid}.base_url is invalid or not a permitted LAN HTTP(S) URL")
                cm["base_url"] = safe
            if "model" in mdef:
                if not isinstance(mdef["model"], str) or not mdef["model"].strip():
                    raise HTTPException(status_code=400, detail=f"eva_local.machines.{mid}.model must be a non-empty string")
                cm["model"] = mdef["model"].strip()
            if "quant" in mdef:
                if not isinstance(mdef["quant"], str) or not mdef["quant"].strip():
                    raise HTTPException(status_code=400, detail=f"eva_local.machines.{mid}.quant must be a non-empty string")
                cm["quant"] = mdef["quant"].strip()
            if "context" in mdef:
                ctx = mdef["context"]
                if not isinstance(ctx, int) or isinstance(ctx, bool) or ctx <= 0:
                    raise HTTPException(status_code=400, detail=f"eva_local.machines.{mid}.context must be a positive integer")
                cm["context"] = ctx
            clean_machines[mid] = cm
        clean["machines"] = clean_machines

    if "selection" in block:
        sel = block["selection"]
        if not isinstance(sel, dict):
            raise HTTPException(status_code=400, detail="eva_local.selection must be an object")
        cs: Dict[str, Any] = {}
        if "strategy" in sel:
            # Operator-supplied strategy label only. No selection engine / model
            # recommendation is implemented here (Step 7 scope).
            if not isinstance(sel["strategy"], str) or not sel["strategy"].strip():
                raise HTTPException(status_code=400, detail="eva_local.selection.strategy must be a non-empty string")
            cs["strategy"] = sel["strategy"].strip()
        clean["selection"] = cs

    if "health" in block:
        h = block["health"]
        if not isinstance(h, dict):
            raise HTTPException(status_code=400, detail="eva_local.health must be an object")
        ch: Dict[str, Any] = {}
        for key in ("fail_threshold", "recover_threshold"):
            if key in h:
                v = h[key]
                if not isinstance(v, int) or isinstance(v, bool) or v < 1:
                    raise HTTPException(status_code=400, detail=f"eva_local.health.{key} must be an integer >= 1")
                ch[key] = v
        if "cooldown_s" in h:
            v = h["cooldown_s"]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise HTTPException(status_code=400, detail="eva_local.health.cooldown_s must be a non-negative number")
            ch["cooldown_s"] = v
        clean["health"] = ch

    return clean


# ── Endpoints ────────────────────────────────────────────────────────────────

class CreateVersionBody(BaseModel):
    config: Dict[str, Any]
    notes: str = ""


class MetricsBody(BaseModel):
    summary: Dict[str, Any]
    source: str = "eval"


@router.get("")
async def registry_overview():
    """Effective state: code defaults, active overlay, version history."""
    from model_router import MODEL_ROUTES
    active = fetch_active()
    effective = {k: dict(v) for k, v in MODEL_ROUTES.items()}
    if active:
        for intent, route in active["routes"].items():
            effective[intent] = dict(route)
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT version, created_at, status, activated_at, retired_at, notes, "
            "config, metrics FROM model_config_versions ORDER BY version DESC"
        )
        rows = cur.fetchall()
    return {
        "active_version": active["version"] if active else None,
        "effective_routes": effective,
        "code_defaults": MODEL_ROUTES,
        "versions": [
            {
                "version": r[0], "created_at": r[1], "status": r[2],
                "activated_at": r[3], "retired_at": r[4], "notes": r[5],
                "config": r[6], "metrics": r[7],
            }
            for r in rows
        ],
    }


@router.post("/versions")
async def create_version(body: CreateVersionBody, _: bool = Depends(require_train_admin)):
    config = _validate_config(body.config)
    conn = _db()
    with conn.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(version), 0) FROM model_config_versions")
        version = cur.fetchone()[0] + 1
        cur.execute(
            "INSERT INTO model_config_versions (version, created_at, config, notes, status) "
            "VALUES (%s, %s, %s, %s, %s)",
            (version, _now(), Json(config), body.notes[:500], STATUS_DRAFT),
        )
    logger.info("[REGISTRY] created config v%d (DRAFT)", version)
    return {"ok": True, "version": version, "status": STATUS_DRAFT, "config": config}


def _activate(conn, version: int) -> Dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM model_config_versions WHERE version = %s", (version,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Version not found")
        cur.execute(
            "UPDATE model_config_versions SET status = %s, retired_at = %s WHERE status = %s",
            (STATUS_RETIRED, _now(), STATUS_ACTIVE),
        )
        cur.execute(
            "UPDATE model_config_versions SET status = %s, activated_at = %s, retired_at = NULL "
            "WHERE version = %s",
            (STATUS_ACTIVE, _now(), version),
        )
    # Invalidate the router cache so the deploy takes effect immediately
    try:
        import model_router
        model_router.invalidate_registry_cache()
    except Exception:
        pass
    logger.info("[REGISTRY] deployed config v%d", version)
    return {"ok": True, "active_version": version}


@router.post("/versions/{version}/deploy")
async def deploy_version(version: int, _: bool = Depends(require_train_admin)):
    """Deploy = make this version the single ACTIVE config. The previous
    active version is RETIRED (and becomes the rollback target)."""
    return _activate(_db(), version)


@router.post("/rollback")
async def rollback(_: bool = Depends(require_train_admin)):
    """Re-activate the most recently retired version."""
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT version FROM model_config_versions WHERE status = %s "
            "AND activated_at IS NOT NULL ORDER BY retired_at DESC LIMIT 1",
            (STATUS_RETIRED,),
        )
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=409, detail="No previously-active version to roll back to")
    result = _activate(conn, row[0])
    result["rolled_back_to"] = row[0]
    return result


@router.get("/versions/{version}")
async def version_detail(version: int):
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT version, created_at, status, activated_at, retired_at, notes, config, metrics "
            "FROM model_config_versions WHERE version = %s", (version,),
        )
        r = cur.fetchone()
    if r is None:
        raise HTTPException(status_code=404, detail="Version not found")
    return {"version": r[0], "created_at": r[1], "status": r[2], "activated_at": r[3],
            "retired_at": r[4], "notes": r[5], "config": r[6], "metrics": r[7]}


@router.post("/metrics")
async def attach_metrics(body: MetricsBody, _: bool = Depends(require_train_admin)):
    """Attach an evaluation summary to the ACTIVE version (called by the
    backend eval harness when a run finishes)."""
    active = fetch_active()
    if not active:
        raise HTTPException(status_code=404, detail="No active version to attach metrics to")
    entry = {"attached_at": _now(), "source": body.source[:60], "summary": body.summary}
    conn = _db()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE model_config_versions SET metrics = metrics || %s::jsonb WHERE version = %s",
            (json.dumps([entry]), active["version"]),
        )
    return {"ok": True, "version": active["version"], "attached": entry}
