"""Read-only retention governance and append-only legal/operational holds.

This module never deletes source files, Governance records, versions, or audit rows.
Expiry is a reporting state only; it is not purge authorization.
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .identity_store import _audit, _connect, _now

_TIME_BASES = frozenset({"imported_at", "updated_at"})
_HOLD_TYPES = frozenset({"legal", "operational"})


def _required(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    return value.strip()

def _require_retention_write_access(
    conn: sqlite3.Connection,
    data_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> sqlite3.Row:
    row = conn.execute(
        """SELECT * FROM data_items
           WHERE data_id=? AND owner_id=? AND workspace_id=?""",
        (data_id, owner_id, workspace_id),
    ).fetchone()

    if row is None:
        raise KeyError(f"Unknown governed Data ID in requested scope: {data_id}")

    try:
        permissions = json.loads(row["permissions_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise PermissionError("Invalid governed Data ID permissions") from exc

    write_principals = permissions.get("write", []) if isinstance(permissions, dict) else []
    if not isinstance(write_principals, list) or actor_id not in write_principals:
        raise PermissionError(
            "Actor is not authorized to modify retention metadata for this Data ID"
        )

    return row

def _parse_utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _initialize_retention_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS retention_policies (
            policy_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            retention_days INTEGER NOT NULL CHECK (retention_days > 0),
            policy_version INTEGER NOT NULL CHECK (policy_version > 0),
            time_basis TEXT NOT NULL CHECK (time_basis IN ('imported_at', 'updated_at')),
            effective_at TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(owner_id, workspace_id, policy_version)
        );
        CREATE INDEX IF NOT EXISTS idx_retention_policy_scope
            ON retention_policies(owner_id, workspace_id, policy_version);

        CREATE TABLE IF NOT EXISTS retention_hold_events (
            event_id TEXT PRIMARY KEY,
            hold_id TEXT NOT NULL,
            data_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            hold_type TEXT NOT NULL CHECK (hold_type IN ('legal', 'operational')),
            action TEXT NOT NULL CHECK (action IN ('created', 'released')),
            actor_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_retention_hold_lookup
            ON retention_hold_events(data_id, hold_id, created_at);
        """
    )


def set_retention_policy(
    *,
    owner_id: str,
    workspace_id: str,
    retention_days: int,
    policy_version: int,
    time_basis: str,
    actor_id: str,
    reason: str,
    effective_at: str | None = None,
) -> dict[str, Any]:
    """Append a versioned retention policy for one owner/workspace scope."""
    owner_id = _required(owner_id, "owner_id")
    workspace_id = _required(workspace_id, "workspace_id")
    actor_id = _required(actor_id, "actor_id")
    reason = _required(reason, "reason")
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
        raise ValueError("retention_days must be a positive integer")
    if isinstance(policy_version, bool) or not isinstance(policy_version, int) or policy_version < 1:
        raise ValueError("policy_version must be a positive integer")
    if time_basis not in _TIME_BASES:
        raise ValueError("time_basis must be imported_at or updated_at")
    effective = _parse_utc(effective_at, "effective_at") if effective_at is not None else datetime.now(timezone.utc)
    effective_text = effective.isoformat()
    created_at = _now()
    policy_id = str(uuid.uuid4())

    with _connect() as conn:
        _initialize_retention_schema(conn)
        if actor_id != owner_id:
            raise PermissionError(
                "Only the workspace owner can set its retention policy"
            )

        rows = conn.execute(
            """SELECT data_id FROM data_items
               WHERE owner_id=? AND workspace_id=?""",
            (owner_id, workspace_id),
        ).fetchall()

        if not rows:
            raise ValueError(
                "Cannot set retention policy for an empty owner/workspace scope"
            )

        for row in rows:
            _require_retention_write_access(
                conn,
                row["data_id"],
                owner_id=owner_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
            )
        latest = conn.execute(
            """SELECT MAX(policy_version) AS version FROM retention_policies
               WHERE owner_id=? AND workspace_id=?""",
            (owner_id, workspace_id),
        ).fetchone()["version"]
        if latest is not None and policy_version <= latest:
            raise ValueError("policy_version must increase for this owner/workspace")
        conn.execute(
            """INSERT INTO retention_policies
               (policy_id, owner_id, workspace_id, retention_days, policy_version,
                time_basis, effective_at, actor_id, reason, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (policy_id, owner_id, workspace_id, retention_days, policy_version,
             time_basis, effective_text, actor_id, reason, created_at),
        )
        # A policy is workspace-scoped; audit it against every currently registered
        # item in that scope so the change remains visible in item-level audit trails.
        rows = conn.execute(
            "SELECT data_id FROM data_items WHERE owner_id=? AND workspace_id=?",
            (owner_id, workspace_id),
        ).fetchall()
        for row in rows:
            _audit(conn, row["data_id"], "retention_policy_set", actor_id, {
                "policy_id": policy_id, "policy_version": policy_version,
                "retention_days": retention_days, "time_basis": time_basis,
                "effective_at": effective_text, "reason": reason,
            })
    return {
        "policy_id": policy_id, "owner_id": owner_id, "workspace_id": workspace_id,
        "retention_days": retention_days, "policy_version": policy_version,
        "time_basis": time_basis, "effective_at": effective_text,
        "actor_id": actor_id, "reason": reason, "created_at": created_at,
    }


def _policy_at(
    conn: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    evaluated_at: datetime,
):
    return conn.execute(
        """SELECT * FROM retention_policies
           WHERE owner_id=? AND workspace_id=? AND effective_at<=?
           ORDER BY effective_at DESC, policy_version DESC LIMIT 1""",
        (owner_id, workspace_id, evaluated_at.isoformat()),
    ).fetchone()


def _next_policy(
    conn: sqlite3.Connection,
    owner_id: str,
    workspace_id: str,
    evaluated_at: datetime,
):
    return conn.execute(
        """SELECT * FROM retention_policies
           WHERE owner_id=? AND workspace_id=? AND effective_at>?
           ORDER BY effective_at ASC, policy_version ASC LIMIT 1""",
        (owner_id, workspace_id, evaluated_at.isoformat()),
    ).fetchone()


def create_retention_hold(
    data_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    hold_type: str,
    actor_id: str,
    reason: str,
) -> dict[str, Any]:
    """Create an append-only legal or operational hold event."""
    data_id = _required(data_id, "data_id")
    owner_id = _required(owner_id, "owner_id")
    workspace_id = _required(workspace_id, "workspace_id")
    actor_id = _required(actor_id, "actor_id")
    reason = _required(reason, "reason")
    if hold_type not in _HOLD_TYPES:
        raise ValueError("hold_type must be legal or operational")
    hold_id = str(uuid.uuid4())
    created_at = _now()
    with _connect() as conn:
        _initialize_retention_schema(conn)
        _require_retention_write_access(
            conn,
            data_id,
            owner_id=owner_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
        )
        conn.execute(
            """INSERT INTO retention_hold_events
               (event_id, hold_id, data_id, owner_id, workspace_id, hold_type,
                action, actor_id, reason, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'created', ?, ?, ?)""",
            (str(uuid.uuid4()), hold_id, data_id, owner_id, workspace_id,
             hold_type, actor_id, reason, created_at),
        )
        _audit(conn, data_id, "retention_hold_created", actor_id, {
            "hold_id": hold_id, "hold_type": hold_type, "reason": reason,
        })
    return {
        "hold_id": hold_id, "data_id": data_id, "owner_id": owner_id,
        "workspace_id": workspace_id, "hold_type": hold_type,
        "action": "created", "actor_id": actor_id, "reason": reason,
        "created_at": created_at,
    }


def release_retention_hold(
    data_id: str,
    hold_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    reason: str,
) -> dict[str, Any]:
    """Append a release event for one active hold; prior events are not modified."""
    data_id = _required(data_id, "data_id")
    hold_id = _required(hold_id, "hold_id")
    owner_id = _required(owner_id, "owner_id")
    workspace_id = _required(workspace_id, "workspace_id")
    actor_id = _required(actor_id, "actor_id")
    reason = _required(reason, "reason")
    created_at = _now()
    with _connect() as conn:
        _initialize_retention_schema(conn)
        _require_retention_write_access(
            conn,
            data_id,
            owner_id=owner_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
        )
        events = conn.execute(
            """SELECT action, hold_type FROM retention_hold_events
               WHERE hold_id=? AND data_id=? AND owner_id=? AND workspace_id=?
               ORDER BY created_at DESC, rowid DESC""",
            (hold_id, data_id, owner_id, workspace_id),
        ).fetchall()
        if not events:
            raise KeyError("Retention hold not found in requested scope")
        if events[0]["action"] != "created":
            raise ValueError("Retention hold is already released")
        hold_type = events[0]["hold_type"]
        conn.execute(
            """INSERT INTO retention_hold_events
               (event_id, hold_id, data_id, owner_id, workspace_id, hold_type,
                action, actor_id, reason, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 'released', ?, ?, ?)""",
            (str(uuid.uuid4()), hold_id, data_id, owner_id, workspace_id,
             hold_type, actor_id, reason, created_at),
        )
        _audit(conn, data_id, "retention_hold_released", actor_id, {
            "hold_id": hold_id, "hold_type": hold_type, "reason": reason,
        })
    return {
        "hold_id": hold_id, "data_id": data_id, "action": "released",
        "actor_id": actor_id, "reason": reason, "created_at": created_at,
    }


def _verified_recovery_match(
    manifest_path: str | Path,
    *,
    data_id: str,
    owner_id: str,
    workspace_id: str,
    version: int,
    sha256: str,
    expected_manifest_sha256: str | None,
) -> dict[str, Any]:
    from .recovery_manifest import verify_coordinated_recovery_manifest

    result = verify_coordinated_recovery_manifest(
        manifest_path, expected_manifest_sha256=expected_manifest_sha256
    )
    matches = []
    for source in result.get("governed_sources", []):
        if (
            source.get("data_id") == data_id
            and source.get("version") == version
            and source.get("sha256") == sha256
        ):
            if (
                source.get("owner_id") == owner_id
                and source.get("workspace_id") == workspace_id
            ):
                matches.append(source)
    if len(matches) != 1:
        raise ValueError("Recovery point does not contain exactly one verified matching Data ID/version/SHA-256/scope")
    return {
        "ok": True,
        "recovery_id": result.get("recovery_id"),
        "manifest_sha256": result.get("manifest_sha256"),
        "source_backup_id": matches[0].get("backup_id"),
    }


def evaluate_retention_eligibility(
    data_id: str,
    *,
    recovery_manifest_path: str | Path | None = None,
    expected_manifest_sha256: str | None = None,
    evaluation_time: str | None = None,
) -> dict[str, Any]:
    """Evaluate expiry and recovery readiness without authorizing or performing deletion."""
    data_id = _required(data_id, "data_id")
    evaluated_at = _parse_utc(evaluation_time, "evaluation_time") if evaluation_time is not None else datetime.now(timezone.utc)

    with _connect() as conn:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT * FROM data_items WHERE data_id=?",
            (data_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown governed Data ID: {data_id}")
        record = dict(row)
        versions = conn.execute(
            """SELECT version, sha256, size_bytes
               FROM data_item_versions WHERE data_id=? ORDER BY version""",
            (data_id,),
        ).fetchall()

        owner_id, workspace_id = record.get("owner_id"), record.get("workspace_id")
        if not all(isinstance(v, str) and v.strip() for v in (owner_id, workspace_id)):
            raise ValueError("Governance owner/workspace identity is invalid")

        matching_versions = [v for v in versions if v["version"] == record.get("version")]
        identity_ok = (
            len(matching_versions) == 1
            and matching_versions[0]["sha256"] == record.get("sha256")
            and matching_versions[0]["size_bytes"] == record.get("size_bytes")
        )
        if not identity_ok:
            raise ValueError("Current Governance version identity does not match immutable version history")
        digest = record.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError("Current Governance SHA-256 is invalid")
        version = record.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("Current Governance version is invalid")

        _initialize_retention_schema(conn)
        policy = _policy_at(conn, owner_id, workspace_id, evaluated_at)
        next_policy = _next_policy(conn, owner_id, workspace_id, evaluated_at)
        hold_events = conn.execute(
            """SELECT hold_id, hold_type, action, actor_id, reason, created_at
               FROM retention_hold_events WHERE data_id=? AND owner_id=? AND workspace_id=?
               ORDER BY created_at, rowid""",
            (data_id, owner_id, workspace_id),
        ).fetchall()

    active_holds: dict[str, dict[str, Any]] = {}
    for event in hold_events:
        if event["action"] == "created":
            active_holds[event["hold_id"]] = dict(event)
        else:
            active_holds.pop(event["hold_id"], None)

    result: dict[str, Any] = {
        "data_id": data_id, "version": version, "sha256": digest.lower(),
        "owner_id": owner_id, "workspace_id": workspace_id,
        "evaluated_at": evaluated_at.isoformat(),
        "retention_expired": False, "active_holds": list(active_holds.values()),
        "recovery_point_verified": False, "deletion_eligible": False,
        "deletion_performed": False,
    }
    if policy is None:
        if next_policy is not None:
            result.update(
                status="policy_not_yet_effective",
                reason="A retention policy exists, but none is effective at the evaluation time.",
                next_policy_version=next_policy["policy_version"],
                next_policy_effective_at=next_policy["effective_at"],
            )
        else:
            result.update(
                status="no_retention_policy",
                reason="No retention policy is configured for this owner/workspace.",
            )
        return result

    effective_at = _parse_utc(policy["effective_at"], "policy.effective_at")
    basis_value = record.get(policy["time_basis"])
    basis_at = _parse_utc(basis_value, f"data_item.{policy['time_basis']}")
    retention_start = max(basis_at, effective_at)
    expiry_at = retention_start + timedelta(days=policy["retention_days"])
    result["policy"] = {
        "policy_id": policy["policy_id"], "policy_version": policy["policy_version"],
        "retention_days": policy["retention_days"], "time_basis": policy["time_basis"],
        "effective_at": effective_at.isoformat(), "basis_at": basis_at.isoformat(),
        "retention_start": retention_start.isoformat(),
        "expires_at": expiry_at.isoformat(),
    }
    if effective_at > evaluated_at:
        result.update(status="policy_not_yet_effective", reason="The current retention policy is not yet effective.")
        return result
    expired = evaluated_at >= expiry_at
    result["retention_expired"] = expired
    if not expired:
        result.update(status="retention_active", reason="The retention period has not expired.")
        return result
    if active_holds:
        result.update(status="expired_on_hold", reason="Retention has expired, but one or more legal/operational holds are active.")
        return result
    if recovery_manifest_path is None:
        result.update(status="expired_recovery_unverified", reason="Retention has expired; no verified matching recovery point was supplied.")
        return result
    try:
        recovery = _verified_recovery_match(
            recovery_manifest_path, data_id=data_id, owner_id=owner_id,
            workspace_id=workspace_id, version=version, sha256=digest.lower(),
            expected_manifest_sha256=expected_manifest_sha256,
        )
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        result.update(status="expired_recovery_unverified", reason=f"Recovery verification failed: {exc}")
        return result
    result.update(
        status="expired_recovery_verified_but_not_purge_authorized",
        reason="Retention has expired and a matching recovery point is verified; separate purge approval is still required.",
        recovery_point_verified=True,
        recovery=recovery,
    )
    return result
