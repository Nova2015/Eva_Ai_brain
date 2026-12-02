"""Fail-closed CAD execution approval and Docker sandbox policy.

This module deliberately builds, but does not launch, a sandbox command. A
runtime adapter must stage container-native input/output paths and validate
artifacts before invoking subprocess; prepared FreeCAD/Gmsh files are not
directly executable through this policy helper.
"""
from __future__ import annotations

import os
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from ..data_governance import (
    authorize_data_action, get_record, record_governance_event, sha256_file,
)
from . import tool_registry


_IMAGE_DIGEST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[0-9a-f]{64}$")
_ARTIFACT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ALLOWED_TOOL_COMMANDS = {
    "gmsh": ("gmsh", "-3"),
}
_DEFAULT_MEMORY = "2g"
_DEFAULT_CPUS = "2"
_DEFAULT_PIDS = "128"


def _connect() -> sqlite3.Connection:
    path = tool_registry._db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _init(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS engineering_execution_approvals (
            approval_id TEXT PRIMARY KEY,
            artifact_data_id TEXT NOT NULL,
            artifact_sha256 TEXT NOT NULL,
            tool_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            approved_by TEXT NOT NULL,
            approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            consumed_at TEXT,
            revoked_at TEXT
        )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_execution_approval_scope
           ON engineering_execution_approvals
           (artifact_data_id, owner_id, workspace_id, tool_id)"""
    )
    conn.commit()


def _validate_artifact_scope(
    artifact_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str
) -> dict[str, Any]:
    values = (artifact_data_id, owner_id, workspace_id, actor_id)
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("artifact_data_id, owner_id, workspace_id and actor_id are required")
    if actor_id != owner_id:
        raise PermissionError("Only the governed data owner may approve CAD execution")
    record = get_record(artifact_data_id)
    if record is None:
        raise KeyError("Governed execution artifact was not found")
    if record.get("owner_id") != owner_id or record.get("workspace_id") != workspace_id:
        raise PermissionError("Execution artifact is outside the requested owner/workspace scope")
    if not authorize_data_action(
        artifact_data_id, actor_id=actor_id, workspace_id=workspace_id, action="execute"
    ):
        raise PermissionError("Execute permission is required for the governed artifact")
    path = Path(record["file_path"])
    if path.is_symlink() or not path.is_file():
        raise PermissionError("Governed execution artifact must be a regular, non-symlink file")
    if sha256_file(path) != record.get("sha256"):
        raise ValueError("Governed artifact SHA-256 changed; refresh governance before approval")
    return record


def approve_execution(
    artifact_data_id: str,
    *,
    tool_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    approved: bool,
) -> dict[str, str]:
    """Create a one-use approval bound to the exact governed artifact hash and tool."""
    if approved is not True:
        raise PermissionError("Separate explicit approval is required for CAD execution")
    if tool_id not in {"freecad", "gmsh"}:
        raise ValueError("Only the FreeCAD and Gmsh execution adapters are supported")
    record = _validate_artifact_scope(
        artifact_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id
    )
    approval_id = "EVA-EXEC-" + uuid.uuid4().hex.upper()
    with _connect() as conn:
        _init(conn)
        conn.execute(
            """INSERT INTO engineering_execution_approvals
               (approval_id, artifact_data_id, artifact_sha256, tool_id,
                owner_id, workspace_id, approved_by)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (approval_id, artifact_data_id, record["sha256"], tool_id,
             owner_id, workspace_id, actor_id),
        )
        conn.commit()
    record_governance_event(
        artifact_data_id, "cad_execution_approval_granted",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "tool_id": tool_id,
                 "artifact_sha256": record["sha256"]},
    )
    return {
        "approval_id": approval_id,
        "artifact_data_id": artifact_data_id,
        "artifact_sha256": record["sha256"],
        "tool_id": tool_id,
        "approved_by": actor_id,
        "status": "approved_once",
    }


def consume_execution_approval(
    approval_id: str,
    artifact_data_id: str,
    *,
    tool_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, str]:
    """Atomically consume a one-use approval after rechecking governance and hash."""
    if not isinstance(approval_id, str) or not approval_id.startswith("EVA-EXEC-"):
        raise ValueError("A valid execution approval ID is required")
    record = _validate_artifact_scope(
        artifact_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id
    )
    with _connect() as conn:
        _init(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT * FROM engineering_execution_approvals
               WHERE approval_id=? AND artifact_data_id=? AND tool_id=?
                 AND owner_id=? AND workspace_id=?""",
            (approval_id, artifact_data_id, tool_id, owner_id, workspace_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise PermissionError("Execution approval does not match this artifact, tool or scope")
        if row["approved_by"] != actor_id:
            conn.rollback()
            raise PermissionError("Execution approval belongs to a different actor")
        if row["revoked_at"] is not None or row["consumed_at"] is not None:
            conn.rollback()
            raise PermissionError("Execution approval is revoked or already consumed")
        if row["artifact_sha256"] != record["sha256"]:
            conn.rollback()
            raise PermissionError("Artifact changed after approval; a new approval is required")
        cursor = conn.execute(
            """UPDATE engineering_execution_approvals SET consumed_at=CURRENT_TIMESTAMP
               WHERE approval_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
            (approval_id,),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise PermissionError("Execution approval was concurrently consumed")
        conn.commit()
    record_governance_event(
        artifact_data_id, "cad_execution_approval_consumed",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "tool_id": tool_id,
                 "artifact_sha256": record["sha256"]},
    )
    return {
        "approval_id": approval_id,
        "artifact_data_id": artifact_data_id,
        "tool_id": tool_id,
        "status": "consumed",
    }


def build_gmsh_sandbox_argv(
    *,
    docker_executable: str,
    image_digest: str,
    input_directory: str | os.PathLike[str],
    output_directory: str | os.PathLike[str],
    input_filename: str,
    output_filename: str,
) -> list[str]:
    """Build a restricted Docker argv for a staged Gmsh job; never invoke a shell."""
    if not isinstance(image_digest, str) or not _IMAGE_DIGEST.fullmatch(image_digest):
        raise ValueError("CAD sandbox image must be pinned by an immutable sha256 digest")
    if not isinstance(docker_executable, str) or not docker_executable.strip():
        raise ValueError("docker_executable is required")
    executable = Path(docker_executable).expanduser().resolve(strict=True)
    if not executable.is_file():
        raise ValueError("Docker executable must be an existing regular file")
    if not _ARTIFACT_NAME.fullmatch(input_filename) or not input_filename.lower().endswith(".geo"):
        raise ValueError("Gmsh input must be a safe .geo filename")
    if not _ARTIFACT_NAME.fullmatch(output_filename) or not output_filename.lower().endswith(".msh"):
        raise ValueError("Gmsh output must be a safe .msh filename")

    source = Path(input_directory).expanduser()
    destination = Path(output_directory).expanduser()
    if source.is_symlink() or destination.is_symlink():
        raise ValueError("Sandbox mount directories must not be symlinks")
    source = source.resolve(strict=True)
    destination = destination.resolve(strict=True)
    if not source.is_dir() or not destination.is_dir():
        raise ValueError("Sandbox input and output mounts must be existing directories")
    if source == destination or source in destination.parents or destination in source.parents:
        raise ValueError("Sandbox input and output directories must be separate and non-nested")
    if any("," in str(path) or any(ord(ch) < 32 for ch in str(path))
           for path in (source, destination)):
        raise ValueError("Sandbox mount paths contain unsupported characters")
    staged_input = source / input_filename
    if staged_input.is_symlink() or not staged_input.is_file():
        raise ValueError("Staged Gmsh input must be an existing regular file")

    return [
        str(executable), "run", "--rm", "--pull=never",
        "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=" + _DEFAULT_PIDS,
        "--memory=" + _DEFAULT_MEMORY, "--cpus=" + _DEFAULT_CPUS,
        "--user=1000:1000", "--tmpfs=/tmp:rw,noexec,nosuid,size=64m",
        "--mount", f"type=bind,src={source},dst=/input,readonly",
        "--mount", f"type=bind,src={destination},dst=/output",
        image_digest, *_ALLOWED_TOOL_COMMANDS["gmsh"],
        "/input/" + input_filename, "-o", "/output/" + output_filename,
    ]
