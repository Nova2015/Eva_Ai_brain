"""Append-only, path-minimized audit events for protected EVA file operations."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone


def record_file_operation_audit(
    storage,
    *,
    operation: str,
    backup_id: str,
    sha256: str,
    outcome: str,
) -> dict:
    """Durably append one immutable event inside the protected backup root."""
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

    event = {
        "event_id": uuid.uuid4().hex,
        "operation": operation,
        "backup_id": backup_id,
        "sha256": sha256,
        "outcome": outcome,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    storage.ensure_directory_tree("audit")
    storage.atomic_write(
        f"audit/{event['event_id']}.json",
        json.dumps(event, sort_keys=True).encode("utf-8"),
        replace=False,
    )
    return event
