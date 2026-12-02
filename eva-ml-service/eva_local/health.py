"""
Phase 2 · Step 3 — EVA Server Local health / circuit breaker (in-memory).
========================================================================
Request-time failover state for automatic Machine A→B selection. There is NO
background thread and NO synchronous per-request health ping: the breaker learns
from the outcome of the ACTUAL inference calls. Once a machine is failing, the
client skips it (avoiding its timeout on every request) until a cooldown
elapses, when a single half-open trial is allowed so a recovered machine returns
to service on real traffic — no polling required.

Thresholds are operational config (overridable), not model parameters:
  EVA_LOCAL_HEALTH_FAIL_THRESHOLD    consecutive failures that OPEN the breaker   (default 2)
  EVA_LOCAL_HEALTH_RECOVER_THRESHOLD consecutive successes that CLOSE it          (default 1)
  EVA_LOCAL_HEALTH_COOLDOWN_S        seconds an open breaker waits before a
                                     half-open trial                             (default 30)

This module is a leaf: it imports nothing from the eva_local package, so
client.py and probe.py can both use it without an import cycle.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, Optional

_MACHINES = ("A", "B")
_lock = threading.Lock()
_state: Dict[str, Dict[str, Any]] = {}


def _cfg_int(name: str, default: int) -> int:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def _cfg_float(name: str, default: float) -> float:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _thresholds():
    return (
        _cfg_int("EVA_LOCAL_HEALTH_FAIL_THRESHOLD", 2),
        _cfg_int("EVA_LOCAL_HEALTH_RECOVER_THRESHOLD", 1),
        _cfg_float("EVA_LOCAL_HEALTH_COOLDOWN_S", 30.0),
    )


def _get(machine: str) -> Dict[str, Any]:
    return _state.setdefault(machine, {
        "open": False, "opened_at": None,
        "consec_fail": 0, "consec_ok": 0,
        "last_ok_at": None, "last_fail_at": None, "last_error_code": None,
        "requests": 0, "failures": 0,
    })


def _skip_nolock(s: Dict[str, Any], cooldown: float) -> bool:
    if not s["open"]:
        return False
    return (time.monotonic() - (s["opened_at"] or 0.0)) < cooldown


def _status_nolock(s: Dict[str, Any], cooldown: float) -> str:
    if not s["open"]:
        return "closed"
    return "open" if (time.monotonic() - (s["opened_at"] or 0.0)) < cooldown else "half_open"


def record(machine: str, ok: bool, code: Optional[str] = None) -> None:
    """Fold one inference outcome into the breaker. Never raises."""
    fail_threshold, recover_threshold, _ = _thresholds()
    now_mono = time.monotonic()
    now_wall = time.time()
    with _lock:
        s = _get(machine)
        s["requests"] += 1
        if ok:
            s["consec_ok"] += 1
            s["consec_fail"] = 0
            s["last_ok_at"] = now_wall
            if s["open"] and s["consec_ok"] >= recover_threshold:
                s["open"] = False
                s["opened_at"] = None
        else:
            s["failures"] += 1
            s["consec_fail"] += 1
            s["consec_ok"] = 0
            s["last_fail_at"] = now_wall
            s["last_error_code"] = code
            # Open on threshold, or re-open when a half-open trial fails.
            if s["consec_fail"] >= fail_threshold or s["open"]:
                s["open"] = True
                s["opened_at"] = now_mono


def should_skip(machine: str) -> bool:
    """True when the breaker is OPEN and still cooling — skip this machine to
    avoid paying its timeout. False when closed OR the cooldown has elapsed
    (half-open: allow a single trial)."""
    _, _, cooldown = _thresholds()
    with _lock:
        return _skip_nolock(_get(machine), cooldown)


def breaker_status(machine: str) -> str:
    """'closed' | 'open' | 'half_open' — read-only, for the status endpoint."""
    _, _, cooldown = _thresholds()
    with _lock:
        return _status_nolock(_get(machine), cooldown)


def snapshot() -> Dict[str, Dict[str, Any]]:
    """Read-only per-machine breaker view for /admin/eva-local/status."""
    _, _, cooldown = _thresholds()
    now = time.time()
    out: Dict[str, Dict[str, Any]] = {}
    with _lock:
        for m in _MACHINES:
            s = _get(m)
            out[m] = {
                "breaker": _status_nolock(s, cooldown),
                "skipping": _skip_nolock(s, cooldown),
                "consecutive_failures": s["consec_fail"],
                "requests": s["requests"],
                "failures": s["failures"],
                "last_error_code": s["last_error_code"],
                "last_ok_seconds_ago": round(now - s["last_ok_at"]) if s["last_ok_at"] else None,
                "last_fail_seconds_ago": round(now - s["last_fail_at"]) if s["last_fail_at"] else None,
            }
    return out


def reset() -> None:
    """Clear all breaker state (test helper / admin recovery)."""
    with _lock:
        _state.clear()
