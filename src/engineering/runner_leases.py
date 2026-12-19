"""Lease protocol for trusted local engineering runners.

This module coordinates job ownership only; it never launches tools or processes.
Raw lease tokens are returned once to the claiming runner and are never persisted.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import execution_adapters, job_manager, tool_registry

from ..data_governance import authorize_data_action, get_record, register_import


_MIN_LEASE_SECONDS = 15
_MAX_LEASE_SECONDS = 3600


def _ensure_lease_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS engineering_runner_leases (
            job_id TEXT PRIMARY KEY REFERENCES engineering_jobs(job_id),
            runner_id TEXT,
            lease_token_hash TEXT,
            lease_expires_at TEXT,
            heartbeat_at TEXT,
            generation INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )


def _validate_identity(value: str, field: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError(f"{field} must be a non-empty string of at most 200 characters")


def _validate_ttl(lease_seconds: int) -> None:
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int):
        raise ValueError("lease_seconds must be an integer")
    if not _MIN_LEASE_SECONDS <= lease_seconds <= _MAX_LEASE_SECONDS:
        raise ValueError(
            f"lease_seconds must be between {_MIN_LEASE_SECONDS} and {_MAX_LEASE_SECONDS}"
        )


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Stored lease timestamp must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _token_hash(token: str) -> str:
    if not isinstance(token, str) or not token or len(token) > 512:
        raise PermissionError("A valid runner lease token is required")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _active_lease(conn, job_id: str):
    return conn.execute(
        "SELECT * FROM engineering_runner_leases WHERE job_id=?", (job_id,)
    ).fetchone()


def claim_runner_job(
    job_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    machine_id: str,
    runner_id: str,
    actor_id: str,
    lease_seconds: int = 60,
) -> dict[str, Any]:
    """Atomically claim a queued job and issue a one-time bearer lease token."""
    for value, field in (
        (machine_id, "machine_id"), (runner_id, "runner_id"),
        (owner_id, "owner_id"), (workspace_id, "workspace_id"),
    ):
        _validate_identity(value, field)
    job_manager._require_actor(actor_id)
    _validate_ttl(lease_seconds)

    token = secrets.token_urlsafe(32)
    token_digest = _token_hash(token)
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(seconds=lease_seconds)).isoformat()

    with job_manager._connect(initialize=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_lease_table(conn)
        row = conn.execute(
            """SELECT * FROM engineering_jobs
               WHERE job_id=? AND owner_id=? AND workspace_id=?""",
            (job_id, owner_id, workspace_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"Engineering job not found: {job_id}")
        if row["machine_id"] != machine_id:
            raise PermissionError(
                "Job is bound to its selected machine; automatic machine failover is disabled"
            )
        if row["status"] != "queued":
            raise ValueError(f"Job cannot be claimed from status {row['status']!r}")
        dependencies = json.loads(row["depends_on_json"] or "[]")
        dependency_artifacts = []
        if dependencies:
            dependency_rows = conn.execute(
                """SELECT job_id, step_id, status, output_manifest_json
                   FROM engineering_jobs
                   WHERE workflow_id=? AND owner_id=? AND workspace_id=?""",
                (row["workflow_id"], owner_id, workspace_id),
            ).fetchall()
            dependency_by_step = {item["step_id"]: item for item in dependency_rows}
            blocked = [
                step for step in dependencies
                if dependency_by_step.get(step) is None
                or dependency_by_step[step]["status"] != "succeeded"
            ]
            if blocked:
                raise ValueError("Workflow dependencies are not complete: " + ", ".join(blocked))
            for dependency in dependencies:
                dependency_job = dependency_by_step[dependency]
                manifest = json.loads(dependency_job["output_manifest_json"] or "{}")
                artifacts = manifest.get("artifacts")
                if not isinstance(artifacts, list) or not artifacts:
                    raise PermissionError(
                        f"Workflow dependency {dependency} has no governed output artifacts"
                    )
                for artifact in artifacts:
                    if not isinstance(artifact, dict):
                        raise PermissionError("Workflow dependency contains malformed artifact metadata")
                    data_id = artifact.get("data_id")
                    digest = artifact.get("sha256")
                    name = artifact.get("name")
                    if not all(isinstance(value, str) and value for value in (data_id, digest, name)):
                        raise PermissionError("Workflow dependency artifact is missing its governed identity")
                    if not authorize_data_action(
                        data_id, actor_id=owner_id, workspace_id=workspace_id, action="execute"
                    ):
                        raise PermissionError("Execute permission is required for a workflow dependency artifact")
                    data_record = get_record(data_id)
                    if (
                        data_record is None
                        or data_record.get("owner_id") != owner_id
                        or data_record.get("workspace_id") != workspace_id
                        or data_record.get("sha256") != digest
                    ):
                        raise PermissionError("Workflow dependency Data ID does not match its output manifest")
                    source_rank = job_manager._CLASSIFICATION_RANK.get(
                        data_record.get("classification"), 99
                    )
                    target_rank = job_manager._CLASSIFICATION_RANK.get(
                        row["classification"], -1
                    )
                    if target_rank < source_rank:
                        raise PermissionError(
                            "Workflow job classification cannot be lower than a dependency artifact"
                        )
                    dependency_dir = job_manager._resolve_configured_artifact_dir(
                        dependency_job["job_id"]
                    )
                    artifact_path = Path(data_record["file_path"])
                    if artifact_path.is_symlink():
                        raise PermissionError("Workflow dependency artifact cannot be a symlink")
                    try:
                        resolved_artifact_path = artifact_path.resolve(strict=True)
                    except OSError as exc:
                        raise PermissionError("Workflow dependency artifact is missing") from exc
                    if (
                        resolved_artifact_path.parent != dependency_dir
                        or resolved_artifact_path.name != name
                    ):
                        raise PermissionError(
                            "Workflow dependency artifact path is outside its trusted job directory"
                        )
                    if job_manager._hash_regular_file(resolved_artifact_path) != digest:
                        raise PermissionError(
                            f"Workflow dependency artifact changed after registration: {name}"
                        )
                    dependency_artifacts.append({
                        "step_id": dependency,
                        "name": name,
                        "data_id": data_id,
                        "sha256": digest,
                        "classification": data_record["classification"],
                        "file_path": str(resolved_artifact_path),
                    })
        adapter = execution_adapters.resolve_execution_adapter(
            row["tool_id"], row["job_type"]
        )
        if adapter["handler_status"] != "implemented":
            raise PermissionError(
                "No executable adapter handler is available for this tool/job type; "
                "planning-only and unimplemented steps cannot be claimed"
            )
        if adapter["execution_mode"] == "human_review_only":
            raise PermissionError(
                "This workflow step is a human review gate and cannot be claimed by an execution runner"
            )
        runtime_tool_id = adapter.get("runtime_tool_id", row["tool_id"])
        tool = tool_registry.resolve_tool(runtime_tool_id, conn=conn)
        if tool["machine_start_allowed"]:
            raise PermissionError("Automatic machine start is prohibited")

        lease = _active_lease(conn, job_id)
        generation = (lease["generation"] if lease else 0) + 1
        conn.execute(
            """INSERT INTO engineering_runner_leases
               (job_id, runner_id, lease_token_hash, lease_expires_at,
                heartbeat_at, generation, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(job_id) DO UPDATE SET
                 runner_id=excluded.runner_id,
                 lease_token_hash=excluded.lease_token_hash,
                 lease_expires_at=excluded.lease_expires_at,
                 heartbeat_at=excluded.heartbeat_at,
                 generation=excluded.generation,
                 updated_at=excluded.updated_at""",
            (job_id, runner_id, token_digest, expires, now.isoformat(), generation, now.isoformat()),
        )
        cursor = conn.execute(
            """UPDATE engineering_jobs SET status='running', started_at=?
               WHERE job_id=? AND owner_id=? AND workspace_id=? AND status='queued'""",
            (now.isoformat(), job_id, owner_id, workspace_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("Job was already claimed by another runner")
        job_manager._event(conn, job_id, "runner_lease_claimed", actor_id, {
            "machine_id": machine_id, "runner_id": runner_id,
            "lease_generation": generation, "lease_expires_at": expires,
        })

    job = job_manager.get_job(job_id, owner_id=owner_id, workspace_id=workspace_id)
    job["dependency_artifacts"] = dependency_artifacts
    tool_identity = {
        "tool_id": tool["tool_id"],
        "requested_tool_id": row["tool_id"],
        "executable_path": str(Path(tool["executable_path"]).resolve(strict=True)),
        "executable_sha256": tool["executable_sha256"],
        "version": tool.get("version"),
        "machine_start_allowed": False,
    }
    return {
        "job": job,
        "tool_identity": tool_identity,
        "execution_adapter": adapter,
        "lease_token": token,
        "lease_expires_at": expires,
        "lease_generation": generation,
        "execution_performed": False,
        "machine_started": False,
    }


def heartbeat_runner_job(
    job_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    machine_id: str,
    runner_id: str,
    lease_token: str,
    actor_id: str,
    lease_seconds: int = 60,
) -> dict[str, Any]:
    """Renew an unexpired lease only for its exact runner, machine, and token."""
    for value, field in (
        (machine_id, "machine_id"), (runner_id, "runner_id"),
        (owner_id, "owner_id"), (workspace_id, "workspace_id"),
    ):
        _validate_identity(value, field)
    job_manager._require_actor(actor_id)
    _validate_ttl(lease_seconds)
    supplied_hash = _token_hash(lease_token)
    now = datetime.now(timezone.utc)
    expires = (now + timedelta(seconds=lease_seconds)).isoformat()

    with job_manager._connect(initialize=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_lease_table(conn)
        job = conn.execute(
            """SELECT status, machine_id FROM engineering_jobs
               WHERE job_id=? AND owner_id=? AND workspace_id=?""",
            (job_id, owner_id, workspace_id),
        ).fetchone()
        if job is None:
            raise KeyError(f"Engineering job not found: {job_id}")
        lease = _active_lease(conn, job_id)
        if job["status"] != "running" or job["machine_id"] != machine_id or lease is None:
            raise PermissionError("No active runner lease exists for this job")
        if (
            lease["runner_id"] != runner_id
            or not lease["lease_token_hash"]
            or not hmac.compare_digest(lease["lease_token_hash"], supplied_hash)
        ):
            raise PermissionError("Runner lease identity or token is invalid")
        if _parse_utc(lease["lease_expires_at"]) <= now:
            raise PermissionError("Runner lease has expired")
        conn.execute(
            """UPDATE engineering_runner_leases
               SET lease_expires_at=?, heartbeat_at=?, updated_at=? WHERE job_id=?""",
            (expires, now.isoformat(), now.isoformat(), job_id),
        )
        job_manager._event(conn, job_id, "runner_lease_heartbeat", actor_id, {
            "runner_id": runner_id, "lease_expires_at": expires,
            "lease_generation": lease["generation"],
        })
        generation = lease["generation"]
    return {"job": job_manager.get_job(
        job_id, owner_id=owner_id, workspace_id=workspace_id
    ), "lease_expires_at": expires, "lease_generation": generation}


def recover_expired_runner_job(
    job_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    machine_id: str,
    actor_id: str,
) -> dict[str, Any]:
    """Requeue one expired lease on its original machine; never fail over."""
    _validate_identity(machine_id, "machine_id")
    job_manager._require_actor(actor_id)
    now = datetime.now(timezone.utc)
    with job_manager._connect(initialize=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_lease_table(conn)
        job = conn.execute(
            """SELECT status, machine_id FROM engineering_jobs
               WHERE job_id=? AND owner_id=? AND workspace_id=?""",
            (job_id, owner_id, workspace_id),
        ).fetchone()
        if job is None:
            raise KeyError(f"Engineering job not found: {job_id}")
        if job["machine_id"] != machine_id:
            raise PermissionError(
                "Expired job remains bound to its selected machine; automatic machine failover is disabled"
            )
        lease = _active_lease(conn, job_id)
        if job["status"] != "running" or lease is None or not lease["lease_expires_at"]:
            raise ValueError("Job has no recoverable runner lease")
        if _parse_utc(lease["lease_expires_at"]) > now:
            raise ValueError("Runner lease has not expired")
        conn.execute(
            """UPDATE engineering_runner_leases
               SET runner_id=NULL, lease_token_hash=NULL, lease_expires_at=NULL,
                   heartbeat_at=NULL, updated_at=? WHERE job_id=?""",
            (now.isoformat(), job_id),
        )
        conn.execute(
            """UPDATE engineering_jobs SET status='queued', started_at=NULL
               WHERE job_id=? AND owner_id=? AND workspace_id=? AND status='running'""",
            (job_id, owner_id, workspace_id),
        )
        job_manager._event(conn, job_id, "runner_lease_expired_recovered", actor_id, {
            "machine_id": machine_id, "previous_runner_id": lease["runner_id"],
            "lease_generation": lease["generation"],
        })
    return job_manager.get_job(job_id, owner_id=owner_id, workspace_id=workspace_id)


def complete_runner_job(
    job_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    machine_id: str,
    runner_id: str,
    lease_token: str,
    actor_id: str,
    output_manifest: dict[str, Any],
    verify_dir=None,
) -> dict[str, Any]:
    """Complete a job only while the exact runner's bearer lease is active."""
    for value, field in (
        (machine_id, "machine_id"), (runner_id, "runner_id"),
        (owner_id, "owner_id"), (workspace_id, "workspace_id"),
    ):
        _validate_identity(value, field)
    job_manager._require_actor(actor_id)
    supplied_hash = _token_hash(lease_token)
    if verify_dir is None:
        raise ValueError(
            "A trusted on-disk artifact directory is required before a runner job can complete"
        )
    trusted_dir = job_manager.resolve_job_artifact_dir(
        job_id, owner_id=owner_id, workspace_id=workspace_id
    )
    supplied_dir = Path(verify_dir)
    if supplied_dir.is_symlink():
        raise PermissionError("Runner output directory cannot be a symlink")
    try:
        supplied_dir = supplied_dir.resolve(strict=True)
    except OSError as exc:
        raise ValueError("Runner output directory does not exist") from exc
    if supplied_dir != trusted_dir:
        raise PermissionError(
            "Runner output directory must match the server-configured job artifact location"
        )
    verify_dir = trusted_dir
    output_json = job_manager._validate_output_manifest(output_manifest, verify_dir)
    now = datetime.now(timezone.utc)

    with job_manager._connect(initialize=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_lease_table(conn)
        job = conn.execute(
            """SELECT status, machine_id, job_type, classification FROM engineering_jobs
               WHERE job_id=? AND owner_id=? AND workspace_id=?""",
            (job_id, owner_id, workspace_id),
        ).fetchone()
        if job is None:
            raise KeyError(f"Engineering job not found: {job_id}")
        lease = _active_lease(conn, job_id)
        if job["status"] != "running" or job["machine_id"] != machine_id or lease is None:
            raise PermissionError("No active runner lease exists for this job")
        if (
            lease["runner_id"] != runner_id
            or not lease["lease_token_hash"]
            or not hmac.compare_digest(lease["lease_token_hash"], supplied_hash)
        ):
            raise PermissionError("Runner lease identity or token is invalid")
        if _parse_utc(lease["lease_expires_at"]) <= now:
            raise PermissionError("Runner lease has expired")
        artifact_data_ids = []
        completed_manifest = json.loads(json.dumps(output_manifest))
        governance_classification = {
            "public": "public",
            "internal": "internal",
            "private": "confidential",
            "ip": "restricted",
            "confidential": "confidential",
            "sensitive": "restricted",
            "restricted": "restricted",
        }.get(job["classification"])
        if governance_classification is None:
            raise ValueError("Job classification cannot be mapped to Data Governance")
        artifact_root = Path(verify_dir)
        for artifact in completed_manifest["artifacts"]:
            artifact_path = artifact_root / artifact["name"]
            digest = artifact["sha256"]
            size_bytes = artifact_path.stat().st_size
            record = register_import(
                artifact_path,
                source=f"engineering_job:{job_id}:{job['job_type']}",
                owner_id=owner_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                classification=governance_classification,
                permissions={
                    "read": [owner_id], "write": [owner_id],
                    "execute": [owner_id], "delete": [],
                },
                content_sha256=digest,
                content_size_bytes=size_bytes,
            )
            # Detect a file changed during Data Governance registration.
            if job_manager._hash_regular_file(artifact_path) != digest:
                raise ValueError(
                    f"Artifact changed during Data Governance registration: {artifact['name']}"
                )
            artifact["data_id"] = record["data_id"]
            artifact["classification"] = governance_classification
            artifact_data_ids.append(record["data_id"])
        output_json = json.dumps(completed_manifest, sort_keys=True)
        cursor = conn.execute(
            """UPDATE engineering_jobs
               SET status='succeeded', output_manifest_json=?, finished_at=?
               WHERE job_id=? AND owner_id=? AND workspace_id=? AND status='running'""",
            (output_json, now.isoformat(), job_id, owner_id, workspace_id),
        )
        if cursor.rowcount != 1:
            raise ValueError("Job completion was already processed")
        conn.execute(
            """UPDATE engineering_runner_leases
               SET runner_id=NULL, lease_token_hash=NULL, lease_expires_at=NULL,
                   heartbeat_at=NULL, updated_at=? WHERE job_id=?""",
            (now.isoformat(), job_id),
        )
        job_manager._event(conn, job_id, "job_completed", actor_id, {
            "output_keys": sorted(completed_manifest),
            "artifact_data_ids": artifact_data_ids,
            "runner_id": runner_id, "lease_generation": lease["generation"],
        })
    return job_manager.get_job(job_id, owner_id=owner_id, workspace_id=workspace_id)
