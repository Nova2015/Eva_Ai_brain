"""Durable per-provider health for the ML service — JARVIS 2B, observe only.

Mirrors the backend's src/provider_shadow.py in SHAPE and LABELS — same table,
same enums, same latency buckets — WITHOUT sharing code. The two services are
separate repos with separate deploys; a shared import would couple them, so each
keeps its own copy of the same contract (the same discipline as the provider
abstraction in JARVIS 1B). The label sets below are byte-identical to the
backend's, and a test pins them so a drift on either side is caught by that
side's own suite.

This side WRITES; the backend reads. Both append to the one provider_shadow_daily
table (the `service` column separates "backend" from "ml"), and the backend's
GET /api/health/providers reads the combined picture.

route_and_call is synchronous, so the flush runs in a background daemon thread
over a DEDICATED short-lived Postgres connection — never the shared RAG
connection (which has no lock), and never on the request's own thread. Best
effort: a failed write puts the counts back so a transient DB error never loses
them.

Enum + counts + latency buckets only: never a prompt, an answer, a key, or a
provider's raw message.
"""

import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

__all__ = [
    "TABLE", "SERVICE", "VALID_PROVIDERS", "VALID_OUTCOMES",
    "VALID_LATENCY_BUCKETS", "latency_bucket", "observe", "flush",
    "flush_due", "maybe_flush_async",
]

TABLE = "provider_shadow_daily"
SERVICE = "ml"

# Byte-identical to the backend's src/provider_shadow.py. The backend derives
# VALID_OUTCOMES from providers.ERROR_CODES; this copy lists the same labels so
# rows from both services share one vocabulary. test_provider_shadow.py pins it.
VALID_PROVIDERS = frozenset({"groq", "gemini", "openai", "openrouter", "local", "eva_local"})
VALID_OUTCOMES = frozenset({
    "ok", "RATE_LIMITED", "AUTH", "TIMEOUT", "MODEL_NOT_FOUND",
    "EMPTY_RESPONSE", "ERROR"})
VALID_LATENCY_BUCKETS = frozenset({
    "lt_500", "lt_1000", "lt_2000", "lt_5000", "gte_5000", "unknown"})

FLUSH_SECONDS = int(os.getenv("PROVIDER_SHADOW_FLUSH_SECONDS", "300"))

_INSERT_SQL = (
    f"INSERT INTO {TABLE} "
    f"(day, service, provider, outcome, latency_bucket, count) VALUES %s"
)

_buffer: Dict[str, int] = {}
_lock = threading.Lock()
_last_flush = [0.0]


def today_key(now: Optional[datetime] = None) -> str:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d")


def latency_bucket(latency_ms: Optional[float]) -> str:
    """Map a latency in ms to its bucket. None / non-numeric -> "unknown"."""
    if latency_ms is None:
        return "unknown"
    try:
        ms = float(latency_ms)
    except (TypeError, ValueError):
        return "unknown"
    if ms < 500:
        return "lt_500"
    if ms < 1000:
        return "lt_1000"
    if ms < 2000:
        return "lt_2000"
    if ms < 5000:
        return "lt_5000"
    return "gte_5000"


def observe(provider: str, outcome: str, latency_ms: Optional[float] = None,
            now: Optional[datetime] = None) -> bool:
    """Record one ML provider call into the buffer. provider and outcome are
    enum-checked; latency is reduced to a bucket. Never raises."""
    try:
        if provider not in VALID_PROVIDERS or outcome not in VALID_OUTCOMES:
            return False
        bucket = latency_bucket(latency_ms)
        key = f"{today_key(now)}|{SERVICE}|{provider}|{outcome}|{bucket}"
        with _lock:
            _buffer[key] = _buffer.get(key, 0) + 1
        return True
    except Exception:
        return False


def _drain() -> List[Tuple[str, str, str, str, str, int]]:
    """Atomically empty the buffer into rows ready for INSERT."""
    with _lock:
        if not _buffer:
            return []
        rows = []
        for key, count in sorted(_buffer.items()):
            day, service, provider, outcome, bucket = key.split("|", 4)
            rows.append((day, service, provider, outcome, bucket, count))
        _buffer.clear()
        return rows


def _rebuffer(rows: List[Tuple[str, str, str, str, str, int]]) -> None:
    with _lock:
        for day, service, provider, outcome, bucket, count in rows:
            key = f"{day}|{service}|{provider}|{outcome}|{bucket}"
            _buffer[key] = _buffer.get(key, 0) + count


def flush_due(now: Optional[float] = None) -> bool:
    """True at most once per FLUSH_SECONDS. Atomically claims the interval so
    only one caller (and therefore one flush thread) fires per window."""
    t = time.time() if now is None else now
    with _lock:
        if t - _last_flush[0] < FLUSH_SECONDS:
            return False
        _last_flush[0] = t
        return True


def _connect_default():
    import psycopg2
    conn = psycopg2.connect(os.getenv("DATABASE_URL", ""))
    conn.autocommit = True
    return conn


def _default_writer(rows: List[Tuple[str, str, str, str, str, int]],
                    _connect: Optional[Callable] = None,
                    _execute: Optional[Callable] = None) -> None:
    """Write rows over a dedicated short-lived connection, then close it. The
    _connect/_execute seams exist only so a test can exercise the SQL wiring
    without a real database or psycopg2 installed."""
    connect = _connect or _connect_default
    if _execute is None:
        from psycopg2.extras import execute_values as _execute
    conn = connect()
    try:
        with conn.cursor() as cur:
            _execute(cur, _INSERT_SQL, rows, template="(%s, %s, %s, %s, %s, %s)")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def flush(writer: Optional[Callable] = None) -> int:
    """Drain the buffer and persist. Best-effort: on any failure the rows go back
    into the buffer so a transient DB error does not lose counts. Returns the
    number of rows written (0 if nothing to do or the write failed)."""
    rows = _drain()
    if not rows:
        return 0
    w = writer or _default_writer
    try:
        w(rows)
        return len(rows)
    except Exception:
        _rebuffer(rows)
        return 0


def maybe_flush_async(writer: Optional[Callable] = None) -> None:
    """If a flush is due, run it in a daemon thread so a synchronous request
    never waits on the database. Claims the interval before spawning, so a
    thread that fails to start simply defers to the next window."""
    if not flush_due():
        return
    try:
        threading.Thread(target=flush, kwargs={"writer": writer},
                         name="provider-shadow-flush", daemon=True).start()
    except Exception:
        pass
