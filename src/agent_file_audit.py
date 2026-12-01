"""Append-only, path-minimized audit events for protected EVA file operations."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone


def _append_registry_audit(*, job_id, actor_id, operation, backup_id, sha256, outcome):
    """Resolve the service-owned durable registry lazily to avoid import cycles."""
    try:
        from .agent_service import _get_agent_registry
    except ImportError:
        from agent_service import _get_agent_registry
    return _get_agent_registry().append_agent_file_operation_audit(
        job_id, actor_id=actor_id, operation=operation,
        backup_id=backup_id, sha256=sha256, outcome=outcome,
    )


def record_file_operation_audit(
    storage,
    *,
    operation: str,
    backup_id: str,
    sha256: str,
    outcome: str,
    job_id: str | None = None,
    actor_id: str | None = None,
) -> dict:
    """Append a protected local event and, for agent jobs, its owner-scoped registry row."""
    if operation not in {"delete", "restore"}:
        raise ValueError("Unsupported file operation audit type.")
    if outcome not in {"attempted", "completed"}:
        raise ValueError("Unsupported file operation audit outcome.")
    if (
        not isinstance(backup_id, str)
        or len(backup_id) != 32
        or any(ch not in "0123456789abcdef" for ch in backup_id)
        or not isinstance(sha256, str)
        or len(sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in sha256)
    ):
        raise ValueError("Invalid file operation audit identifiers.")
    if (job_id is None) != (actor_id is None):
        raise ValueError("File audit job and authenticated actor must be supplied together.")
    if job_id is not None and (
        not isinstance(job_id, str) or not job_id
        or not isinstance(actor_id, str) or not actor_id.strip()
    ):
        raise ValueError("Invalid file audit job context.")

    event = {
        "event_id": uuid.uuid4().hex,
        "operation": operation,
        "backup_id": backup_id,
        "sha256": sha256,
        "outcome": outcome,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    if job_id is not None:
        event["job_id"] = job_id
        event["actor_id"] = actor_id.strip()
    storage.ensure_directory_tree("audit")
    storage.atomic_write(
        f"audit/{event['event_id']}.json",
        json.dumps(event, sort_keys=True).encode("utf-8"),
        replace=False,
    )
    if job_id is not None:
        _append_registry_audit(
            job_id=job_id, actor_id=actor_id.strip(), operation=operation,
            backup_id=backup_id, sha256=sha256, outcome=outcome,
        )
    return event
