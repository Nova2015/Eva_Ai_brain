"""Fail-closed engineering execution approvals, local FreeCAD CLI runtime, and restricted Docker runtimes.

FreeCAD uses owner-approved local CLI execution. Gmsh and CalculiX use staged, digest-pinned,
offline Docker jobs with one-use governance approval. Physical machine start is prohibited."""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..data_governance import (
    authorize_data_action, get_record, record_governance_event, register_import, sha256_file,
)
from . import tool_registry
from .domain_validation import validate_step_file


_IMAGE_DIGEST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[0-9a-f]{64}$")
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")


def _is_immutable_image_ref(value: str) -> bool:
    """Accept only a registry RepoDigest or a local immutable Docker image ID."""
    return isinstance(value, str) and bool(
        _IMAGE_DIGEST.fullmatch(value) or _IMAGE_ID.fullmatch(value)
    )
_ARTIFACT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ALLOWED_TOOL_COMMANDS = {
    "gmsh": ("gmsh", "-3", "-format", "msh2"),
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
    columns = {
        row["name"] for row in conn.execute(
            "PRAGMA table_info(engineering_execution_approvals)"
        ).fetchall()
    }
    if "execution_identity" not in columns:
        conn.execute(
            "ALTER TABLE engineering_execution_approvals ADD COLUMN execution_identity TEXT"
        )
    if "revoked_at" not in columns:
        conn.execute(
            "ALTER TABLE engineering_execution_approvals ADD COLUMN revoked_at TEXT"
        )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_execution_approval_scope
           ON engineering_execution_approvals
           (artifact_data_id, owner_id, workspace_id, tool_id)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS engineering_execution_approval_audit (
            approval_id TEXT PRIMARY KEY,
            artifact_data_id TEXT NOT NULL,
            tool_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            event_action TEXT NOT NULL,
            governance_audit_status TEXT NOT NULL,
            audit_error TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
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
    execution_identity: str | None = None,
) -> dict[str, str]:
    """Create a one-use approval only when its grant audit is durable."""
    if approved is not True:
        raise PermissionError("Separate explicit approval is required for CAD execution")
    if tool_id not in {"freecad", "gmsh", "gmsh_geometry_preflight", "topology_optimization_2d", "topology_optimization_3d_hex8", "calculix"}:
        raise ValueError("Unsupported governed engineering execution tool")
    record = _validate_artifact_scope(
        artifact_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id
    )
    approval_id = "EVA-EXEC-" + uuid.uuid4().hex.upper()
    with _connect() as conn:
        _init(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO engineering_execution_approvals
               (approval_id, artifact_data_id, artifact_sha256, tool_id,
                owner_id, workspace_id, approved_by, execution_identity)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (approval_id, artifact_data_id, record["sha256"], tool_id,
             owner_id, workspace_id, actor_id, execution_identity),
        )
        conn.execute(
            """INSERT INTO engineering_execution_approval_audit
               (approval_id, artifact_data_id, tool_id, owner_id, workspace_id,
                actor_id, event_action, governance_audit_status)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')""",
            (approval_id, artifact_data_id, tool_id, owner_id, workspace_id,
             actor_id, "cad_execution_approval_granted"),
        )
        conn.commit()
    try:
        record_governance_event(
            artifact_data_id, "cad_execution_approval_granted",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"approval_id": approval_id, "tool_id": tool_id,
                     "artifact_sha256": record["sha256"],
                     "execution_identity": execution_identity},
            idempotency_key=f"{approval_id}:grant",
        )
    except Exception as audit_error:
        try:
            with _connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """UPDATE engineering_execution_approvals
                       SET revoked_at=CURRENT_TIMESTAMP
                       WHERE approval_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
                    (approval_id,),
                )
                conn.execute(
                    """UPDATE engineering_execution_approval_audit
                       SET governance_audit_status='failed', audit_error=?
                       WHERE approval_id=? AND event_action='cad_execution_approval_granted'
                         AND governance_audit_status='pending'""",
                    (f"{type(audit_error).__name__}: {audit_error}", approval_id),
                )
                conn.commit()
        except Exception as status_error:
            if hasattr(audit_error, "add_note"):
                audit_error.add_note(
                    "Approval grant audit failed. The approval may remain present; "
                    "manual reconciliation is required before any execution: "
                    f"{type(status_error).__name__}: {status_error}"
                )
        raise
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """UPDATE engineering_execution_approval_audit
               SET governance_audit_status='recorded', audit_error=NULL
               WHERE approval_id=? AND event_action='cad_execution_approval_granted'
                 AND governance_audit_status='pending'""",
            (approval_id,),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                "Execution approval grant audit changed during finalization; "
                "inspect lifecycle state before retrying"
            )
        conn.commit()
    return {
        "approval_id": approval_id,
        "artifact_data_id": artifact_data_id,
        "artifact_sha256": record["sha256"],
        "tool_id": tool_id,
        "approved_by": actor_id,
        "status": "approved_once",
    }



def revoke_execution_approval(
    approval_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, str]:
    """Revoke an unused approval permanently, retaining fail-closed audit state."""
    if not isinstance(approval_id, str) or not approval_id.startswith("EVA-EXEC-"):
        raise ValueError("A valid execution approval ID is required")
    if any(not isinstance(value, str) or not value.strip()
           for value in (owner_id, workspace_id, actor_id)):
        raise ValueError("owner_id, workspace_id and actor_id are required")
    if actor_id != owner_id:
        raise PermissionError("Only the governed data owner may revoke execution approval")

    with _connect() as conn:
        _init(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT * FROM engineering_execution_approvals
               WHERE approval_id=? AND owner_id=? AND workspace_id=?""",
            (approval_id, owner_id, workspace_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise KeyError("Execution approval was not found in this owner/workspace scope")
        if row["approved_by"] != actor_id:
            conn.rollback()
            raise PermissionError("Execution approval belongs to a different actor")
        if row["consumed_at"] is not None:
            conn.rollback()
            raise PermissionError("Consumed execution approval cannot be revoked")
        if row["revoked_at"] is not None:
            conn.rollback()
            raise PermissionError("Execution approval is already revoked")
        grant_audit = conn.execute(
            """SELECT artifact_data_id, tool_id, owner_id, workspace_id, actor_id,
                      event_action, governance_audit_status
               FROM engineering_execution_approval_audit WHERE approval_id=?""",
            (approval_id,),
        ).fetchone()
        if grant_audit is None or (
            grant_audit["artifact_data_id"] != row["artifact_data_id"]
            or grant_audit["tool_id"] != row["tool_id"]
            or grant_audit["owner_id"] != row["owner_id"]
            or grant_audit["workspace_id"] != row["workspace_id"]
            or grant_audit["actor_id"] != row["approved_by"]
        ):
            conn.rollback()
            raise PermissionError("Execution approval grant audit is missing or mismatched")
        if (
            grant_audit["event_action"] != "cad_execution_approval_granted"
            or grant_audit["governance_audit_status"] != "recorded"
        ):
            conn.rollback()
            raise PermissionError(
                "Execution approval grant audit is not durably recorded; recover audit before revoking"
            )
        cursor = conn.execute(
            """UPDATE engineering_execution_approvals SET revoked_at=CURRENT_TIMESTAMP
               WHERE approval_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
            (approval_id,),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise PermissionError("Execution approval could not be revoked atomically")
        conn.execute(
            """INSERT INTO engineering_execution_approval_audit
               (approval_id, artifact_data_id, tool_id, owner_id, workspace_id,
                actor_id, event_action, governance_audit_status, audit_error)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL)
               ON CONFLICT(approval_id) DO UPDATE SET
                 actor_id=excluded.actor_id,
                 event_action=excluded.event_action,
                 governance_audit_status='pending',
                 audit_error=NULL""",
            (approval_id, row["artifact_data_id"], row["tool_id"], owner_id,
             workspace_id, actor_id, "cad_execution_approval_revoked"),
        )
        conn.commit()

    try:
        record_governance_event(
            row["artifact_data_id"], "cad_execution_approval_revoked",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"approval_id": approval_id, "tool_id": row["tool_id"]},
            idempotency_key=f"{approval_id}:revoke",
        )
    except Exception as audit_error:
        try:
            with _connect() as conn:
                conn.execute(
                    """UPDATE engineering_execution_approval_audit
                       SET governance_audit_status='failed', audit_error=?
                       WHERE approval_id=? AND event_action='cad_execution_approval_revoked'
                         AND governance_audit_status='pending'""",
                    (f"{type(audit_error).__name__}: {audit_error}", approval_id),
                )
        except Exception as status_error:
            if hasattr(audit_error, "add_note"):
                audit_error.add_note(
                    "Approval remains revoked. Local revoke-audit status update failed; "
                    "manual reconciliation is required: "
                    f"{type(status_error).__name__}: {status_error}"
                )
        if hasattr(audit_error, "add_note"):
            audit_error.add_note(
                "Approval remains revoked and cannot be consumed, despite the governance "
                "audit failure. Repair audit storage before issuing a new approval."
            )
        raise

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """UPDATE engineering_execution_approval_audit
               SET governance_audit_status='recorded', audit_error=NULL
               WHERE approval_id=? AND event_action='cad_execution_approval_revoked'
                 AND governance_audit_status='pending'""",
            (approval_id,),
        )
        if cursor.rowcount != 1:
            current = conn.execute(
                """SELECT event_action, governance_audit_status
                   FROM engineering_execution_approval_audit WHERE approval_id=?""",
                (approval_id,),
            ).fetchone()
            if (
                current is None
                or current["event_action"] != "cad_execution_approval_revoked"
                or current["governance_audit_status"] != "recorded"
            ):
                conn.rollback()
                raise RuntimeError(
                    "Execution approval revoke audit changed during finalization; inspect lifecycle state"
                )
        conn.commit()
    return {
        "approval_id": approval_id,
        "artifact_data_id": row["artifact_data_id"],
        "tool_id": row["tool_id"],
        "status": "revoked",
    }


def consume_execution_approval(
    approval_id: str,
    artifact_data_id: str,
    *,
    tool_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    execution_identity: str | None = None,
) -> dict[str, str]:
    """Atomically consume approval after rechecking governance, hash and runtime identity."""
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
        grant_audit = conn.execute(
            """SELECT artifact_data_id, tool_id, owner_id, workspace_id, actor_id,
                      event_action, governance_audit_status
               FROM engineering_execution_approval_audit WHERE approval_id=?""",
            (approval_id,),
        ).fetchone()
        if grant_audit is None or (
            grant_audit["artifact_data_id"] != row["artifact_data_id"]
            or grant_audit["tool_id"] != row["tool_id"]
            or grant_audit["owner_id"] != row["owner_id"]
            or grant_audit["workspace_id"] != row["workspace_id"]
            or grant_audit["actor_id"] != row["approved_by"]
        ):
            conn.rollback()
            raise PermissionError("Execution approval grant audit is missing or mismatched")
        if (
            grant_audit["event_action"] != "cad_execution_approval_granted"
            or grant_audit["governance_audit_status"] != "recorded"
        ):
            conn.rollback()
            raise PermissionError(
                "Execution approval grant audit is missing or not durably recorded"
            )
        if row["artifact_sha256"] != record["sha256"]:
            conn.rollback()
            raise PermissionError("Artifact changed after approval; a new approval is required")
        if row["execution_identity"] != execution_identity:
            conn.rollback()
            raise PermissionError("Execution runtime identity differs from the approved identity")
        cursor = conn.execute(
            """UPDATE engineering_execution_approvals SET consumed_at=CURRENT_TIMESTAMP
               WHERE approval_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
            (approval_id,),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            raise PermissionError("Execution approval was concurrently consumed")
        conn.execute(
            """INSERT INTO engineering_execution_approval_audit
               (approval_id, artifact_data_id, tool_id, owner_id, workspace_id,
                actor_id, event_action, governance_audit_status, audit_error)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL)
               ON CONFLICT(approval_id) DO UPDATE SET
                 event_action=excluded.event_action,
                 governance_audit_status='pending',
                 audit_error=NULL""",
            (approval_id, artifact_data_id, tool_id, owner_id, workspace_id,
             actor_id, "cad_execution_approval_consumed"),
        )
        conn.commit()
    try:
        record_governance_event(
            artifact_data_id, "cad_execution_approval_consumed",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"approval_id": approval_id, "tool_id": tool_id,
                     "artifact_sha256": record["sha256"],
                     "execution_identity": execution_identity},
            idempotency_key=f"{approval_id}:consume",
        )
    except Exception as audit_error:
        try:
            with _connect() as conn:
                conn.execute(
                    """UPDATE engineering_execution_approval_audit
                       SET governance_audit_status='failed', audit_error=?
                       WHERE approval_id=? AND event_action='cad_execution_approval_consumed'
                         AND governance_audit_status='pending'""",
                    (f"{type(audit_error).__name__}: {audit_error}", approval_id),
                )
        except Exception as status_error:
            if hasattr(audit_error, "add_note"):
                audit_error.add_note(
                    "Approval was consumed and its local audit row was committed; "
                    "recording the governance-audit failure status also failed: "
                    f"{type(status_error).__name__}: {status_error}"
                )
        if hasattr(audit_error, "add_note"):
            audit_error.add_note(
                "Execution approval remains consumed. The solver/CAD process must not "
                "start; obtain a new explicit approval only after audit storage is repaired."
            )
        raise
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """UPDATE engineering_execution_approval_audit
               SET governance_audit_status='recorded', audit_error=NULL
               WHERE approval_id=? AND event_action='cad_execution_approval_consumed'
                 AND governance_audit_status='pending'""",
            (approval_id,),
        )
        if cursor.rowcount != 1:
            current = conn.execute(
                """SELECT event_action, governance_audit_status
                   FROM engineering_execution_approval_audit WHERE approval_id=?""",
                (approval_id,),
            ).fetchone()
            if (
                current is None
                or current["event_action"] != "cad_execution_approval_consumed"
                or current["governance_audit_status"] != "recorded"
            ):
                conn.rollback()
                raise RuntimeError(
                    "Execution approval consume audit changed during finalization; inspect lifecycle state"
                )
        conn.commit()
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
    if not _is_immutable_image_ref(image_digest):
        raise ValueError("CAD sandbox image must use an immutable sha256 image identity")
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



def stage_gmsh_geometry_preflight(
    source_data_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    staging_root: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Stage a governed STEP copy and isolated OpenCASCADE metrics script."""
    if actor_id != owner_id or not all(
        isinstance(value, str) and value.strip()
        for value in (source_data_id, owner_id, workspace_id, actor_id)
    ):
        raise PermissionError("Authenticated owner and governed STEP Data ID are required")

    record = get_record(source_data_id)
    if record is None:
        raise KeyError("Governed STEP Data ID was not found")
    if record.get("owner_id") != owner_id or record.get("workspace_id") != workspace_id:
        raise PermissionError("Governed STEP is outside the requested owner/workspace scope")
    if not authorize_data_action(
        source_data_id, actor_id=actor_id, workspace_id=workspace_id, action="execute"
    ):
        raise PermissionError("Execute permission is required for the governed STEP")
    source_path = Path(record["file_path"])
    if source_path.is_symlink() or not source_path.is_file():
        raise PermissionError("Governed STEP must be a regular non-symlink file")
    if source_path.suffix.lower() not in {".step", ".stp"}:
        raise ValueError("Geometry preflight requires a governed .step or .stp file")
    if sha256_file(source_path) != record.get("sha256"):
        raise ValueError("Governed STEP SHA-256 changed")
    validation = validate_step_file(source_path)
    if not validation["ok"]:
        raise ValueError("STEP header validation failed: " + "; ".join(validation["issues"]))

    configured_root = Path(staging_root).expanduser() if staging_root else (
        Path(os.getenv("EVA_ENGINEERING_SANDBOX_DIR", str(
            Path(__file__).resolve().parents[2] / "data" / "engineering" / "sandbox"
        )))
    )
    if configured_root.is_symlink():
        raise ValueError("Geometry preflight staging root must not be a symlink")
    configured_root.mkdir(parents=True, exist_ok=True)
    root = configured_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Geometry preflight staging root must be a directory")

    job_id = "gmsh-geometry-" + uuid.uuid4().hex
    job_root = Path(tempfile.mkdtemp(prefix=job_id + "-", dir=str(root)))
    try:
        source_dir = job_root / "source"
        work_dir = job_root / "work"
        source_dir.mkdir(mode=0o700)
        work_dir.mkdir(mode=0o700)

        staged_step = source_dir / "source.step"
        with source_path.open("rb") as source, staged_step.open("xb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
        if sha256_file(staged_step) != record["sha256"]:
            raise ValueError("Staged STEP SHA-256 does not match governed source")

        staged_geo = work_dir / "preflight.geo"
        script = "\n".join([
            'SetFactory("OpenCASCADE");',
            'Geometry.OCCTargetUnit = "MM";',
            'Merge "/source/source.step";',
            "vols[] = Volume{:};",
            'Printf("EVA_VOLUME_COUNT=%g", #vols[]);',
            "For i In {0:#vols[]-1}",
            "    bb() = BoundingBox Volume {vols(i)};",
            "    vol = Mass Volume {vols(i)};",
            '    Printf("EVA_VOLUME tag=%g mass=%.17g bbox=%.17g,%.17g,%.17g,%.17g,%.17g,%.17g",',
            "        vols(i), vol, bb(0), bb(1), bb(2), bb(3), bb(4), bb(5));",
            "EndFor",
            "",
        ])
        with staged_geo.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(script)

        try:
            staged_step.chmod(0o400)
            staged_geo.chmod(0o400)
            source_dir.chmod(0o500)
            work_dir.chmod(0o700)
            job_root.chmod(0o700)
        except OSError:
            pass

        record_governance_event(
            source_data_id, "gmsh_geometry_preflight_staged",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={
                "job_id": job_id,
                "source_sha256": record["sha256"],
                "staged_step_sha256": sha256_file(staged_step),
                "staged_geo_sha256": sha256_file(staged_geo),
                "source_length_unit": validation["length_unit"],
                "scale_to_mm": validation["scale_to_mm"],
                "target_length_unit": validation["target_length_unit"],
            },
        )
        return {
            "job_id": job_id,
            "source_data_id": source_data_id,
            "source_sha256": record["sha256"],
            "job_directory": str(job_root),
            "source_directory": str(source_dir),
            "work_directory": str(work_dir),
            "staged_step_sha256": sha256_file(staged_step),
            "staged_geo_sha256": sha256_file(staged_geo),
            "source_length_unit": validation["length_unit"],
            "scale_to_mm": validation["scale_to_mm"],
            "target_length_unit": validation["target_length_unit"],
            "status": "staged_not_executed",
        }
    except Exception:
        shutil.rmtree(job_root, ignore_errors=True)
        raise

def stage_gmsh_job(
    script_data_id: str,
    source_data_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    staging_root: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Stage a governed Gmsh script and STEP input using container-only paths.

    The host paths embedded in the prepared .geo file are never passed into
    Docker. Only the strict EVA-generated directive format is accepted.
    """
    if actor_id != owner_id or not all(
        isinstance(value, str) and value.strip()
        for value in (script_data_id, source_data_id, owner_id, workspace_id, actor_id)
    ):
        raise PermissionError("Authenticated owner and governed Data IDs are required")
    script_record = get_record(script_data_id)
    source_record = get_record(source_data_id)
    for record, label in ((script_record, "Gmsh script"), (source_record, "STEP input")):
        if record is None:
            raise KeyError(f"Governed {label} Data ID was not found")
        if record.get("owner_id") != owner_id or record.get("workspace_id") != workspace_id:
            raise PermissionError(f"Governed {label} is outside the requested owner/workspace scope")
        if not authorize_data_action(
            record["data_id"], actor_id=actor_id, workspace_id=workspace_id, action="execute"
        ):
            raise PermissionError(f"Execute permission is required for the governed {label}")
        path = Path(record["file_path"])
        if path.is_symlink() or not path.is_file():
            raise PermissionError(f"Governed {label} must be a regular non-symlink file")
        if sha256_file(path) != record.get("sha256"):
            raise ValueError(f"Governed {label} SHA-256 changed")

    script_path = Path(script_record["file_path"])
    source_path = Path(source_record["file_path"])
    if script_path.suffix.lower() != ".geo" or source_path.suffix.lower() not in {".step", ".stp"}:
        raise ValueError("Gmsh staging requires a governed .geo script and STEP/STP input")
    validation = validate_step_file(source_path)
    if not validation["ok"]:
        raise ValueError("STEP header validation failed: " + "; ".join(validation["issues"]))

    lines = script_path.read_text(encoding="utf-8").splitlines()
    if len(lines) != 11 or lines[0] != "// Generated by EVA Gmsh Adapter. Review before running.":
        raise ValueError("Gmsh script is not in the supported EVA-generated format")
    if lines[1] != 'SetFactory("OpenCASCADE");':
        raise ValueError("Unsupported Gmsh geometry factory directive")
    merge = re.fullmatch(r'Merge "((?:[^"\\]|\\.)*)";', lines[2])
    save = re.fullmatch(r'Save "((?:[^"\\]|\\.)*)";', lines[9])
    if merge is None or save is None:
        raise ValueError("Gmsh script must contain exactly one quoted Merge and Save directive")
    expected_source = str(source_path.resolve()).replace("\\", "/")
    if merge.group(1) != expected_source:
        raise ValueError("Gmsh script source path does not match the governed STEP Data ID")
    expected_mesh = (script_path.parent / (script_path.stem + ".msh")).resolve()
    if Path(save.group(1)).resolve() != expected_mesh:
        raise ValueError("Gmsh script output path does not match its prepared manifest naming")

    min_match = re.fullmatch(r"Mesh\.CharacteristicLengthMin = ([0-9.eE+-]+);", lines[3])
    max_match = re.fullmatch(r"Mesh\.CharacteristicLengthMax = ([0-9.eE+-]+);", lines[4])
    algorithm_match = re.fullmatch(r"Mesh\.Algorithm3D = ([0-9]+);", lines[5])
    order_match = re.fullmatch(r"Mesh\.ElementOrder = ([0-9]+);", lines[6])
    if not all((min_match, max_match, algorithm_match, order_match)):
        raise ValueError("Gmsh script contains unsupported mesh settings")
    size_min, size_max = float(min_match.group(1)), float(max_match.group(1))
    algorithm, order = int(algorithm_match.group(1)), int(order_match.group(1))
    if (not math.isfinite(size_min) or not math.isfinite(size_max)
            or size_min <= 0 or size_max < size_min
            or algorithm not in {1, 4, 7, 10} or order not in {1, 2}
            or lines[7] != "Mesh.MshFileVersion = 2.2;"
            or lines[8] != "Mesh 3;"
            or lines[10] != "// No solver or physical machine is started by EVA."):
        raise ValueError("Gmsh script mesh settings or directives failed strict validation")

    configured_root = Path(staging_root).expanduser() if staging_root else (
        Path(os.getenv("EVA_ENGINEERING_SANDBOX_DIR", str(
            Path(__file__).resolve().parents[2] / "data" / "engineering" / "sandbox"
        )))
    )
    if configured_root.is_symlink():
        raise ValueError("Sandbox staging root must not be a symlink")
    configured_root.mkdir(parents=True, exist_ok=True)
    root = configured_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Sandbox staging root must be a directory")
    job_id = "gmsh-" + uuid.uuid4().hex
    job_root = Path(tempfile.mkdtemp(prefix=job_id + "-", dir=str(root)))
    try:
        input_dir = job_root / "input"
        output_dir = job_root / "output"
        input_dir.mkdir(mode=0o700)
        output_dir.mkdir(mode=0o700)
        staged_step = input_dir / "source.step"
        with source_path.open("rb") as source, staged_step.open("xb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
        if sha256_file(staged_step) != source_record["sha256"]:
            raise ValueError("Staged STEP SHA-256 does not match the governed source")
        staged_geo = input_dir / "job.geo"
        safe_geo = "\n".join([
            'SetFactory("OpenCASCADE");',
            'Merge "/input/source.step";',
            f"Mesh.CharacteristicLengthMin = {size_min:.12g};",
            f"Mesh.CharacteristicLengthMax = {size_max:.12g};",
            f"Mesh.Algorithm3D = {algorithm};",
            f"Mesh.ElementOrder = {order};",
            "Mesh.MshFileVersion = 2.2;",
            "Mesh 3;",
            'Save "/output/mesh.msh";',
            "",
        ])
        with staged_geo.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(safe_geo)
        try:
            # Docker runs as UID 1000, which may differ from the host CI
            # runner. The private job root protects the mount; make only the
            # read-only input mount traversable/readable by the container user.
            staged_step.chmod(0o444)
            staged_geo.chmod(0o444)
            input_dir.chmod(0o555)
            output_dir.chmod(0o700)
            job_root.chmod(0o700)
        except OSError:
            # Windows does not expose POSIX mode semantics; ACLs remain controlled
            # by the user-owned staging root and Docker Desktop bind mount.
            pass
        staged_manifest = {
            "job_id": job_id,
            "script_data_id": script_data_id,
            "source_data_id": source_data_id,
            "owner_id": owner_id,
            "workspace_id": workspace_id,
            "job_directory": str(job_root),
            "input_directory": str(input_dir),
            "output_directory": str(output_dir),
            "input_filename": "job.geo",
            "output_filename": "mesh.msh",
            "staged_geo_sha256": sha256_file(staged_geo),
            "staged_step_sha256": sha256_file(staged_step),
            "status": "staged_not_executed",
        }
        manifest_path = job_root / "staged_job.json"
        with manifest_path.open("x", encoding="utf-8") as handle:
            json.dump(staged_manifest, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            manifest_path.chmod(0o400)
        except OSError:
            pass
        record_governance_event(
            script_data_id, "gmsh_job_staged",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"source_data_id": source_data_id,
                     "script_sha256": script_record["sha256"],
                     "source_sha256": source_record["sha256"],
                     "job_id": job_id},
        )
        return staged_manifest
    except Exception:
        shutil.rmtree(job_root, ignore_errors=True)
        raise



def load_staged_gmsh_job(
    job_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    script_data_id: str,
    source_data_id: str,
) -> dict[str, str]:
    """Load a server-persisted staged manifest; callers never provide filesystem paths."""
    if not isinstance(job_id, str) or not re.fullmatch(r"gmsh-[0-9a-f]{32}", job_id):
        raise ValueError("Invalid staged Gmsh job ID")
    if not all(isinstance(value, str) and value.strip() for value in
               (owner_id, workspace_id, script_data_id, source_data_id)):
        raise ValueError("Authenticated owner, workspace and governed Data IDs are required")
    configured_root = Path(os.getenv("EVA_ENGINEERING_SANDBOX_DIR", str(
        Path(__file__).resolve().parents[2] / "data" / "engineering" / "sandbox"
    ))).expanduser()
    if configured_root.is_symlink() or not configured_root.is_dir():
        raise ValueError("Gmsh staging root is missing or unsafe")
    root = configured_root.resolve(strict=True)
    matches = [p for p in root.glob(job_id + "-*") if p.is_dir() and not p.is_symlink()]
    if len(matches) != 1:
        raise KeyError("Staged Gmsh job was not found")
    job_root = matches[0].resolve(strict=True)
    if job_root.parent != root or not job_root.name.startswith(job_id + "-"):
        raise PermissionError("Staged Gmsh job is outside the configured sandbox")
    manifest_path = job_root / "staged_job.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Persisted Gmsh job manifest is missing or unsafe")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Persisted Gmsh job manifest is invalid") from exc
    if not isinstance(manifest, dict):
        raise ValueError("Persisted Gmsh job manifest is invalid")
    expected = {
        "job_id": job_id,
        "owner_id": owner_id,
        "workspace_id": workspace_id,
        "script_data_id": script_data_id,
        "source_data_id": source_data_id,
        "job_directory": str(job_root),
        "input_directory": str(job_root / "input"),
        "output_directory": str(job_root / "output"),
        "input_filename": "job.geo",
        "output_filename": "mesh.msh",
        "status": "staged_not_executed",
    }
    if any(manifest.get(key) != value for key, value in expected.items()):
        raise PermissionError("Persisted Gmsh job manifest does not match the requested scope")
    for key in ("staged_geo_sha256", "staged_step_sha256"):
        if not isinstance(manifest.get(key), str) or not re.fullmatch(r"[0-9a-f]{64}", manifest[key]):
            raise ValueError("Persisted Gmsh staged input hash is invalid")
    return manifest


_GMSH_IMAGE_INSPECT_TIMEOUT_SECONDS = 15
_GMSH_DEFAULT_TIMEOUT_SECONDS = 900
_GMSH_CLEANUP_TIMEOUT_SECONDS = 15


def build_gmsh_execution_identity(staged_job: dict[str, str], image_digest: str) -> str:
    """Bind approval to the exact staged job, governed inputs and pinned image."""
    required = (
        "job_id", "script_data_id", "source_data_id",
        "staged_geo_sha256", "staged_step_sha256",
    )
    if not isinstance(staged_job, dict) or any(
        not isinstance(staged_job.get(key), str) or not staged_job[key].strip()
        for key in required
    ):
        raise ValueError("A complete governed Gmsh staging manifest is required")
    if not _is_immutable_image_ref(image_digest):
        raise ValueError("Gmsh image must use an immutable sha256 image identity")
    for key in ("staged_geo_sha256", "staged_step_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", staged_job[key]):
            raise ValueError("Staged Gmsh input SHA-256 is invalid")
    return "|".join((
        "eva-gmsh-v1", image_digest, staged_job["job_id"],
        staged_job["script_data_id"], staged_job["source_data_id"],
        staged_job["staged_geo_sha256"], staged_job["staged_step_sha256"],
    ))



def build_gmsh_geometry_preflight_identity(
    staged_job: dict[str, str], image_digest: str
) -> str:
    """Bind geometry-preflight approval to its own staged inputs and image."""
    required = (
        "job_id", "source_data_id",
        "staged_geo_sha256", "staged_step_sha256",
    )
    if not isinstance(staged_job, dict) or any(
        not isinstance(staged_job.get(key), str) or not staged_job[key].strip()
        for key in required
    ):
        raise ValueError("A complete geometry-preflight staging manifest is required")
    if not _is_immutable_image_ref(image_digest):
        raise ValueError("Gmsh image must use an immutable sha256 image identity")
    for key in ("staged_geo_sha256", "staged_step_sha256"):
        if not re.fullmatch(r"[0-9a-f]{64}", staged_job[key]):
            raise ValueError("Geometry-preflight staged input SHA-256 is invalid")
    return "|".join((
        "eva-gmsh-geometry-preflight-v1",
        image_digest,
        staged_job["job_id"],
        staged_job["source_data_id"],
        staged_job["staged_geo_sha256"],
        staged_job["staged_step_sha256"],
    ))


_FREECAD_MAX_MACRO_BYTES = 2 * 1024 * 1024
_FREECAD_MAX_LOG_BYTES = 10 * 1024 * 1024
_FREECAD_DEFAULT_TIMEOUT_SECONDS = 300
_FREECAD_STREAM_JOIN_SECONDS = 5
_FREECAD_FORBIDDEN_MACRO_TOKENS = (
    "import os", "import subprocess", "import socket", "import sys",
    "import shutil", "import pathlib", "import urllib", "import requests",
    "exec(", "eval(", "__import__(", "os.system", "subprocess.",
    "doc.saveas", "doc.save(", "import.export",
    "open(", "sendto(", "connect(",
)


def _resolve_freecad_cli() -> tuple[Path, dict[str, Any]]:
    tool = tool_registry.resolve_tool("freecad")
    executable_value = tool.get("executable_path")
    if not isinstance(executable_value, str) or not executable_value.strip():
        raise PermissionError("Validated FreeCAD CLI executable is unavailable")
    candidate = Path(executable_value).expanduser()
    if candidate.is_symlink() or not candidate.is_file():
        raise PermissionError("Validated FreeCAD CLI must be a regular, non-symlink file")
    executable = candidate.resolve(strict=True)
    if executable.name.casefold() not in {"freecadcmd.exe", "freecadcmd"}:
        raise PermissionError(
            "FreeCAD runtime must be the command-line executable (freecadcmd), not the GUI"
        )
    return executable, tool


def build_freecad_execution_identity(
    macro_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str
) -> str:
    """Bind approval to the governed macro and the exact validated FreeCAD CLI binary."""
    record = _validate_artifact_scope(
        macro_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id
    )
    _validate_freecad_macro_file(record)
    executable, tool = _resolve_freecad_cli()
    identity = {
        "schema": "eva-freecad-runtime-v1",
        "macro_data_id": macro_data_id,
        "macro_sha256": record["sha256"],
        "executable_path": str(executable),
        "executable_sha256": tool.get("executable_sha256"),
        "executable_version": tool.get("version") or "",
    }
    if not re.fullmatch(r"[0-9a-f]{64}", str(identity["executable_sha256"] or "")):
        raise PermissionError("FreeCAD executable SHA-256 is not registered")
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return "eva-freecad-v1:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()



def _validate_freecad_macro_source(source: str) -> None:
    """Accept only the small Python AST emitted by the EVA FreeCAD adapter.

    A marker/comment and a substring blacklist are not a provenance or safety
    boundary. Restrict imports, syntax nodes, attributes and call targets so a
    modified macro cannot add arbitrary Python execution.
    """
    try:
        tree = ast.parse(source, mode="exec")
    except SyntaxError as exc:
        raise PermissionError("FreeCAD macro is not valid generated Python") from exc

    allowed_nodes = {
        ast.Module, ast.Import, ast.alias, ast.Assign, ast.Name, ast.Call,
        ast.Attribute, ast.Constant, ast.List, ast.For, ast.If, ast.Raise,
        ast.Compare, ast.Is, ast.BoolOp, ast.Or, ast.UnaryOp, ast.Not,
        ast.BinOp, ast.Add, ast.Expr, ast.Load, ast.Store,
        ast.Gt, ast.GtE, ast.Lt, ast.LtE, ast.Eq, ast.NotEq,
        ast.Sub, ast.Mult, ast.Div,
    }
    for node in ast.walk(tree):
        if type(node) not in allowed_nodes:
            raise PermissionError(
                f"FreeCAD macro contains unsupported Python syntax: {type(node).__name__}"
            )

    imported: set[str] = set()
    for node in (item for item in ast.walk(tree) if isinstance(item, ast.Import)):
        for alias in node.names:
            expected_alias = {"FreeCAD": "App", "Part": None, "math": None}
            if alias.name not in expected_alias:
                raise PermissionError("FreeCAD macro imports a non-allowlisted module")
            if alias.asname != expected_alias[alias.name]:
                raise PermissionError("FreeCAD macro uses an invalid import alias")
            imported.add(alias.asname or alias.name)

    stored_names = {
        node.id for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    allowed_names = imported | stored_names | {
        "print", "float", "RuntimeError", "None", "True", "False",
        "abs", "max", "repr",
    }
    for node in (item for item in ast.walk(tree) if isinstance(item, ast.Name)):
        if isinstance(node.ctx, ast.Load) and node.id not in allowed_names:
            raise PermissionError(f"FreeCAD macro references a non-allowlisted name: {node.id}")

    allowed_attributes = {
        "newDocument", "makeBox", "makeCylinder", "makeSphere", "makeCone",
        "Vector", "addObject", "recompute", "getObject", "Shape",
        "isNull", "isValid", "isfinite", "Volume", "Visibility",
        "BoundBox", "XLength", "YLength", "ZLength",
        "XMin", "YMin", "ZMin",
    }
    attribute_parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }

    for node in (item for item in ast.walk(tree) if isinstance(item, ast.Attribute)):
        governed_export = (
            node.attr == "export"
            and isinstance(node.value, ast.Name)
            and node.value.id == "Part"
            and isinstance(attribute_parents.get(node), ast.Call)
            and attribute_parents[node].func is node
        )
        if node.attr not in allowed_attributes and not governed_export:
            raise PermissionError(
                f"FreeCAD macro uses a non-allowlisted attribute: {node.attr}"
            )
    allowed_name_calls = {
        "print", "float", "RuntimeError", "abs", "max", "repr",
    }
    allowed_attribute_calls = {
        ("App", "newDocument"), ("App", "Vector"),
        ("Part", "makeBox"), ("Part", "makeCylinder"),
        ("Part", "makeSphere"), ("Part", "makeCone"),
        ("doc", "addObject"), ("doc", "recompute"), ("doc", "getObject"),
        ("_eva_shape", "isNull"), ("_eva_shape", "isValid"),
        ("math", "isfinite"),
    }
    print_calls = []
    created_object_names: list[str] = []
    for node in (item for item in ast.walk(tree) if isinstance(item, ast.Call)):
        if node.keywords:
            raise PermissionError("FreeCAD macro calls may not use keyword arguments")
        if isinstance(node.func, ast.Name):
            if node.func.id not in allowed_name_calls:
                raise PermissionError("FreeCAD macro calls a non-allowlisted function")
            if node.func.id == "print":
                print_calls.append(node)
        elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            call_key = (node.func.value.id, node.func.attr)
            if call_key == ("Part", "export"):
                valid_step_export = (
                    len(node.args) == 2
                    and isinstance(node.args[0], ast.List)
                    and bool(node.args[0].elts)
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == "_eva_export.step"
                    and not node.keywords
                    and all(
                        isinstance(item, ast.Call)
                        and isinstance(item.func, ast.Attribute)
                        and isinstance(item.func.value, ast.Name)
                        and item.func.value.id == "doc"
                        and item.func.attr == "getObject"
                        and len(item.args) == 1
                        and isinstance(item.args[0], ast.Constant)
                        and isinstance(item.args[0].value, str)
                        and bool(item.args[0].value.strip())
                        and not item.keywords
                        for item in node.args[0].elts
                    )
                )
                if not valid_step_export:
                    raise PermissionError(
                        "FreeCAD STEP export call is not governed"
                    )
            elif call_key not in allowed_attribute_calls:
                raise PermissionError(
                    "FreeCAD macro calls a non-allowlisted method"
                )
            if call_key == ("doc", "addObject"):
                if (len(node.args) != 2
                        or not isinstance(node.args[0], ast.Constant)
                        or node.args[0].value not in {
                            "Part::Feature", "Part::Cut", "Part::Fuse", "Part::Common"
                        }
                        or not isinstance(node.args[1], ast.Constant)
                        or not isinstance(node.args[1].value, str)):
                    raise PermissionError("FreeCAD macro requests a non-allowlisted CAD object type")

                object_name = node.args[1].value
                if not object_name.strip():
                    raise PermissionError("FreeCAD macro CAD object name must not be empty")
                created_object_names.append(object_name)
            if call_key == ("App", "newDocument"):
                if len(node.args) != 1 or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                    raise PermissionError("FreeCAD macro document name must be a literal string")
        else:
            raise PermissionError("FreeCAD macro uses a dynamic or indirect function call")


    # Exactly one literal execution marker is required.
    execution_markers = []
    geometry_markers = []

    for call in print_calls:
        if len(call.args) != 1:
            raise PermissionError("FreeCAD print calls must have one argument")
        arg = call.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            execution_markers.append(arg.value)
        else:
            geometry_markers.append(ast.unparse(call))

    if (
        len(execution_markers) != 1
        or not re.fullmatch(
            r"EVA_FREECAD_EXECUTION_OK:EVA-FCAD-[A-F0-9]{32}",
            execution_markers[0],
        )
    ):
        raise PermissionError("FreeCAD macro execution marker is invalid")

    box_assignments = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Attribute)
        and node.targets[0].attr == "Shape"
        and isinstance(node.targets[0].value, ast.Name)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and isinstance(node.value.func.value, ast.Name)
        and node.value.func.value.id == "Part"
        and node.value.func.attr == "makeBox"
    ]


    box_assignments.sort(key=lambda node: node.lineno)

    expected_bbox_names = set()

    if box_assignments:
        volume_assignments = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and re.fullmatch(
                r"_eva_(expected_volume|actual_volume|volume_tolerance)(?:_\d+)?",
                node.targets[0].id,
            )
        ]

        by_name = {
            node.targets[0].id: node
            for node in volume_assignments
        }

        if len(volume_assignments) != 3 * len(box_assignments):
            raise PermissionError("FreeCAD box volume assignments are incomplete")

        expected_names = set()
        expected_geometry_markers = []

        bbox_assignments = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and re.fullmatch(
                r"_eva_(bbox|actual_(xlength|ylength|zlength|xmin|ymin|zmin))(?:_\d+)?",
                node.targets[0].id,
            )
        ]
        bbox_by_name = {
            node.targets[0].id: node for node in bbox_assignments
        }

        if len(bbox_assignments) != 7 * len(box_assignments):
            raise PermissionError("FreeCAD bounding-box assignments are incomplete")

        for index, box in enumerate(box_assignments):
            box_name = box.targets[0].value.id
            dims = box.value.args

            if len(dims) != 4 or any(
                not isinstance(x, ast.Constant)
                or isinstance(x.value, bool)
                or not isinstance(x.value, (int, float))
                or not math.isfinite(float(x.value))
                or float(x.value) <= 0
                for x in dims[:3]
            ):
                raise PermissionError("FreeCAD box dimensions are invalid")

            vector = dims[3]
            if (
                not isinstance(vector, ast.Call)
                or not isinstance(vector.func, ast.Attribute)
                or not isinstance(vector.func.value, ast.Name)
                or vector.func.value.id != "App"
                or vector.func.attr != "Vector"
                or vector.keywords
                or len(vector.args) != 3
                or any(
                    not isinstance(x, ast.Constant)
                    or isinstance(x.value, bool)
                    or not isinstance(x.value, (int, float))
                    or not math.isfinite(float(x.value))
                    for x in vector.args
                )
            ):
                raise PermissionError("FreeCAD box placement vector is invalid")

            expected_bounds = [
                float(dims[0].value), float(dims[1].value),
                float(dims[2].value),
                *(float(x.value) for x in vector.args),
            ]

            expected_volume = (
                expected_bounds[0] * expected_bounds[1] * expected_bounds[2]
            )

            suffix = "" if index == 0 else f"_{index}"
            expected_var = f"_eva_expected_volume{suffix}"
            actual_var = f"_eva_actual_volume{suffix}"
            tolerance_var = f"_eva_volume_tolerance{suffix}"

            expected_names.update({
                expected_var,
                actual_var,
                tolerance_var,
            })

            if not {expected_var, actual_var, tolerance_var}.issubset(by_name):
                raise PermissionError("FreeCAD box volume assignments are incomplete")

            expected_node = by_name[expected_var].value
            if (
                not isinstance(expected_node, ast.Constant)
                or isinstance(expected_node.value, bool)
                or not isinstance(expected_node.value, (int, float))
                or float(expected_node.value) != expected_volume
            ):
                raise PermissionError(
                    "FreeCAD expected volume does not match box dimensions"
                )

            actual_expr = f"float({box_name}.Shape.Volume)"
            if ast.unparse(by_name[actual_var].value) != actual_expr:
                raise PermissionError("FreeCAD actual volume expression is invalid")

            tolerance_expr = (
                f"max(1e-07, abs({expected_var}) * 1e-09)"
            )
            if ast.unparse(by_name[tolerance_var].value) != tolerance_expr:
                raise PermissionError("FreeCAD volume tolerance expression is invalid")

            suffix_bbox = "" if index == 0 else f"_{index}"
            bbox_var = f"_eva_bbox{suffix_bbox}"
            actual_bbox_vars = [
                f"_eva_actual_{axis}{suffix_bbox}"
                for axis in ("xlength", "ylength", "zlength", "xmin", "ymin", "zmin")
            ]
            bbox_names = {bbox_var, *actual_bbox_vars}
            if not bbox_names.issubset(bbox_by_name):
                raise PermissionError("FreeCAD bounding-box assignments are incomplete")

            expected_bbox_expr = f"{box_name}.Shape.BoundBox"
            if ast.unparse(bbox_by_name[bbox_var].value) != expected_bbox_expr:
                raise PermissionError("FreeCAD bounding-box source is invalid")

            bbox_attributes = [
                "XLength", "YLength", "ZLength", "XMin", "YMin", "ZMin"
            ]
            for actual_name, attribute in zip(actual_bbox_vars, bbox_attributes):
                expected_expr = f"float({bbox_var}.{attribute})"
                if ast.unparse(bbox_by_name[actual_name].value) != expected_expr:
                    raise PermissionError("FreeCAD bounding-box measurement is invalid")

            expected_bbox_terms = [
                f"abs({actual_name} - {expected!r}) > "
                f"max(1e-07, abs({expected!r}) * 1e-09)"
                for actual_name, expected in zip(actual_bbox_vars, expected_bounds)
            ]

            def _matches_bbox_assertion(node):
                def flatten_or(value):
                    if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
                        terms = []
                        for child in value.values:
                            terms.extend(flatten_or(child))
                        return terms
                    return [value]

                actual_terms = [
                    ast.unparse(term)
                    for term in flatten_or(node)
                ]
                return actual_terms == expected_bbox_terms
            bbox_conditions = [
                node for node in ast.walk(tree)
                if isinstance(node, ast.If)
                and _matches_bbox_assertion(node.test)
            ]
            if len(bbox_conditions) != 1:
                raise PermissionError("FreeCAD bounding-box assertion is missing")

            bbox_body = bbox_conditions[0].body
            if (
                len(bbox_body) != 1
                or not isinstance(bbox_body[0], ast.Raise)
                or not isinstance(bbox_body[0].exc, ast.Call)
                or not isinstance(bbox_body[0].exc.func, ast.Name)
                or bbox_body[0].exc.func.id != "RuntimeError"
                or len(bbox_body[0].exc.args) != 1
                or not isinstance(bbox_body[0].exc.args[0], ast.Constant)
                or bbox_body[0].exc.args[0].value
                    != f"EVA bounding-box validation failed for {box_name}"
            ):
                raise PermissionError("FreeCAD bounding-box failure path is invalid")

            condition_expr = (
                f"abs({actual_var} - {expected_var}) > {tolerance_var}"
            )

            volume_conditions = [
                node for node in ast.walk(tree)
                if isinstance(node, ast.If)
                and ast.unparse(node.test) == condition_expr
            ]

            if len(volume_conditions) != 1:
                raise PermissionError(
                    "FreeCAD expected-volume assertion is missing"
                )

            body = volume_conditions[0].body
            if (
                len(body) != 1
                or not isinstance(body[0], ast.Raise)
                or not isinstance(body[0].exc, ast.Call)
                or not isinstance(body[0].exc.func, ast.Name)
                or body[0].exc.func.id != "RuntimeError"
            ):
                raise PermissionError(
                    "FreeCAD volume assertion failure path is invalid"
                )

            expected_bounds_literal = repr(expected_bounds)
            actual_bounds_literal = "[" + ", ".join(actual_bbox_vars) + "]"
            marker_source = (
                "print('EVA_GEOMETRY_VALIDATION_OK:" + box_name
                + ":expected_volume=' + repr(" + expected_var + ")"
                + " + ':actual_volume=' + repr(" + actual_var + ")"
                + " + ':expected_bounds=' + repr(" + expected_bounds_literal + ")"
                + " + ':actual_bounds=' + repr(" + actual_bounds_literal + "))"
            )
            expected_geometry_markers.append(
                ast.unparse(ast.parse(marker_source).body[0])
            )

        if set(by_name) != expected_names:
            raise PermissionError("FreeCAD box volume assignments are invalid")

        for index in range(len(box_assignments)):
            suffix_bbox = "" if index == 0 else f"_{index}"
            expected_bbox_names.add(f"_eva_bbox{suffix_bbox}")
            expected_bbox_names.update(
                f"_eva_actual_{axis}{suffix_bbox}"
                for axis in ("xlength", "ylength", "zlength", "xmin", "ymin", "zmin")
            )

        if (
            len(bbox_by_name) != len(bbox_assignments)
            or set(bbox_by_name) != expected_bbox_names
        ):
            raise PermissionError("FreeCAD bounding-box assignments are invalid")

        if geometry_markers != expected_geometry_markers:
            raise PermissionError("FreeCAD geometry validation marker is invalid")

        if len(print_calls) != len(box_assignments) + 1:
            raise PermissionError("FreeCAD macro contains an unexpected print call")

        conditional_count = sum(
            isinstance(node, ast.If) for node in ast.walk(tree)
        )
        if conditional_count != 3 + 2 * len(box_assignments):
            raise PermissionError("FreeCAD macro contains an unexpected conditional")

    else:
        if geometry_markers or len(print_calls) != 1:
            raise PermissionError("FreeCAD macro contains an unexpected print call")

        conditional_count = sum(
            isinstance(node, ast.If) for node in ast.walk(tree)
        )
        if conditional_count == 0:
            raise PermissionError("FreeCAD macro geometry validation is missing")
        if conditional_count != 3:
            raise PermissionError("FreeCAD macro contains an unexpected conditional")
    validation_pattern = (
        r"(?m)^doc\.recompute\(\)\r?\n"
        r"^_eva_expected_objects = \[[^\r\n]*\]\r?\n"
        r"^for _eva_name in _eva_expected_objects:\r?\n"
        r"^    _eva_obj = doc\.getObject\(_eva_name\)\r?\n"
        r"^    if _eva_obj is None:\r?\n"
        r"^        raise RuntimeError\('EVA validation failed: missing CAD object ' \+ _eva_name\)\r?\n"
        r"^    _eva_shape = _eva_obj\.Shape\r?\n"
        r"^    if _eva_shape is None or _eva_shape\.isNull\(\) or not _eva_shape\.isValid\(\):\r?\n"
        r"^        raise RuntimeError\('EVA validation failed: invalid CAD shape ' \+ _eva_name\)\r?\n"
        r"^    _eva_volume = float\(_eva_shape\.Volume\)\r?\n"
        r"^    if not math\.isfinite\(_eva_volume\):\r?\n"
        r"^        raise RuntimeError\('EVA validation failed: non-finite volume ' \+ _eva_name\)\r?$"
    )
    if not re.search(validation_pattern, source):
        raise PermissionError(
            "FreeCAD macro geometry validation block is incomplete or modified"
        )

    expected_assignments = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name)
            and target.id == "_eva_expected_objects"
            for target in node.targets
        )
    ]

    if len(expected_assignments) != 1:
        raise PermissionError(
            "FreeCAD macro must define exactly one expected CAD object list"
        )

    expected_assignment = expected_assignments[0]
    if (
        len(expected_assignment.targets) != 1
        or not isinstance(expected_assignment.targets[0], ast.Name)
        or expected_assignment.targets[0].id != "_eva_expected_objects"
        or not isinstance(expected_assignment.value, ast.List)
    ):
        raise PermissionError("FreeCAD macro expected CAD object list is invalid")

    expected_elements = expected_assignment.value.elts
    expected_object_names: list[str] = []
    if not expected_elements:
        raise PermissionError("FreeCAD macro expected CAD object list must be non-empty")

    for item in expected_elements:
        if not isinstance(item, ast.Constant):
            raise PermissionError(
                "FreeCAD macro expected CAD object list must be non-empty"
            )
        value = item.value
        if not isinstance(value, str) or not value.strip():
            raise PermissionError(
                "FreeCAD macro expected CAD object list must be non-empty"
            )
        expected_object_names.append(value)

    if (
        not created_object_names
        or len(created_object_names) != len(set(created_object_names))
        or len(expected_object_names) != len(set(expected_object_names))
        or set(expected_object_names) != set(created_object_names)
    ):
        raise PermissionError(
            "FreeCAD macro expected CAD objects do not match created CAD objects"
        )

    # Restrict every assignment target to the exact structure emitted by EVA.
    created_names = set(created_object_names)
    expected_names = set(expected_object_names)
    volume_targets = set()
    for index in range(len(box_assignments)):
        suffix = "" if index == 0 else f"_{index}"
        volume_targets.update({
            f"_eva_expected_volume{suffix}",
            f"_eva_actual_volume{suffix}",
            f"_eva_volume_tolerance{suffix}",
        })

    simple_targets = {
        "doc", "_eva_expected_objects", "_eva_obj",
        "_eva_shape", "_eva_volume",
    } | created_names | volume_targets | expected_bbox_names

    def _is_doc_get_object_call(value, *, require_known_name=True):
        return (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == "doc"
            and value.func.attr == "getObject"
            and len(value.args) == 1
            and isinstance(value.args[0], ast.Constant)
            and isinstance(value.args[0].value, str)
            and not value.keywords
            and (
                not require_known_name
                or value.args[0].value in expected_names
            )
        )

    export_calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "Part"
        and node.func.attr == "export"
    ]
    export_markers = re.findall(
        r"(?m)^# EVA_STEP_EXPORT_NAME:([A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.(?:step|stp))$",
        source, flags=re.IGNORECASE,
    )
    if len(export_calls) > 1 or len(export_markers) > 1:
        raise PermissionError("FreeCAD macro may contain only one governed STEP export")
    if bool(export_calls) != bool(export_markers):
        raise PermissionError("FreeCAD STEP export metadata does not match the export call")
    if export_calls:
        export_call = export_calls[0]
        if (
            len(tree.body) < 2
            or not isinstance(tree.body[-2], ast.Expr)
            or tree.body[-2].value is not export_call
            or not isinstance(tree.body[-1], ast.Expr)
            or not isinstance(tree.body[-1].value, ast.Call)
            or not isinstance(tree.body[-1].value.func, ast.Name)
            or tree.body[-1].value.func.id != "print"
            or len(export_call.args) != 2
            or not isinstance(export_call.args[0], ast.List)
            or not export_call.args[0].elts
            or not isinstance(export_call.args[1], ast.Constant)
            or export_call.args[1].value != "_eva_export.step"
            or export_call.keywords
        ):
            raise PermissionError("FreeCAD STEP export must be the final validated staging operation")
        selected_export_names = []
        for value in export_call.args[0].elts:
            if not _is_doc_get_object_call(value):
                raise PermissionError("STEP export may reference only known document objects")
            selected_export_names.append(value.args[0].value)
        if (
            not selected_export_names
            or len(selected_export_names) != len(set(selected_export_names))
        ):
            raise PermissionError("STEP export object list must be non-empty and unique")

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if len(node.targets) != 1:
                raise PermissionError(
                    "FreeCAD macro assignment must have exactly one target"
                )

            target = node.targets[0]
            value = node.value

            if isinstance(target, ast.Name):
                if target.id not in simple_targets:
                    raise PermissionError(
                        "FreeCAD macro assigns a non-allowlisted variable"
                    )

                if target.id == "doc":
                    valid = (
                        isinstance(value, ast.Call)
                        and isinstance(value.func, ast.Attribute)
                        and isinstance(value.func.value, ast.Name)
                        and value.func.value.id == "App"
                        and value.func.attr == "newDocument"
                    )
                    if not valid:
                        raise PermissionError(
                            "FreeCAD document assignment is invalid"
                        )

                elif target.id in created_names:
                    valid = (
                        isinstance(value, ast.Call)
                        and isinstance(value.func, ast.Attribute)
                        and isinstance(value.func.value, ast.Name)
                        and value.func.value.id == "doc"
                        and value.func.attr == "addObject"
                        and len(value.args) == 2
                        and isinstance(value.args[1], ast.Constant)
                        and value.args[1].value == target.id
                    )
                    if not valid:
                        raise PermissionError(
                            "FreeCAD CAD object assignment is invalid"
                        )

            elif isinstance(target, ast.Attribute):
                if (
                    isinstance(target.value, ast.Name)
                    and target.attr == "Shape"
                    and target.value.id in created_names
                ):
                    valid = (
                        isinstance(value, ast.Call)
                        and isinstance(value.func, ast.Attribute)
                        and isinstance(value.func.value, ast.Name)
                        and value.func.value.id == "Part"
                        and value.func.attr in {
                            "makeBox", "makeCylinder", "makeSphere", "makeCone"
                        }
                    )
                elif (
                    isinstance(target.value, ast.Name)
                    and target.attr in {"Base", "Tool"}
                    and target.value.id in created_names
                ):
                    valid = _is_doc_get_object_call(value)
                elif (
                    target.attr == "Visibility"
                    and _is_doc_get_object_call(target.value)
                ):
                    valid = (
                        isinstance(value, ast.Constant)
                        and value.value is False
                    )
                else:
                    valid = False

                if not valid:
                    raise PermissionError(
                        "FreeCAD macro uses a non-allowlisted assignment target"
                    )
            else:
                raise PermissionError(
                    "FreeCAD macro uses an unsupported assignment target"
                )

        elif isinstance(node, ast.For):
            if not (
                isinstance(node.target, ast.Name)
                and node.target.id == "_eva_name"
                and isinstance(node.iter, ast.Name)
                and node.iter.id == "_eva_expected_objects"
            ):
                raise PermissionError(
                    "FreeCAD macro uses a non-allowlisted loop target"
                )


def _stage_freecad_macro_copy(
    macro: Path, record: dict[str, Any], log_root: Path
) -> Path:
    """Copy the approved bytes to a private run directory and verify the copy."""
    try:
        if macro.is_symlink() or not macro.is_file():
            raise PermissionError("Governed FreeCAD macro is no longer a regular file")
        if macro.stat().st_size <= 0 or macro.stat().st_size > _FREECAD_MAX_MACRO_BYTES:
            raise PermissionError("Governed FreeCAD macro changed size before execution staging")
        payload = macro.read_bytes()
    except OSError as exc:
        raise PermissionError("Governed FreeCAD macro could not be read for staging") from exc
    if not payload or len(payload) > _FREECAD_MAX_MACRO_BYTES:
        raise PermissionError("Governed FreeCAD macro changed size before execution staging")
    digest = hashlib.sha256(payload).hexdigest()
    if digest != record.get("sha256"):
        raise PermissionError("FreeCAD macro changed before execution staging; new approval is required")
    try:
        source = payload.decode("utf-8")
    except UnicodeError as exc:
        raise PermissionError("FreeCAD macro must be UTF-8 text") from exc
    _validate_freecad_macro_source(source)

    staged = log_root / "approved_macro.FCMacro"
    try:
        with staged.open("xb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            staged.chmod(0o400)
        except OSError:
            # Windows read-only attribute is best-effort; the private temp
            # directory and immediate digest check remain the primary controls.
            pass
    except OSError as exc:
        raise RuntimeError("Could not create the private FreeCAD execution copy") from exc
    if sha256_file(staged) != digest:
        raise PermissionError("Staged FreeCAD macro hash does not match the approved artifact")
    return staged


def _validate_freecad_macro_file(record: dict[str, Any]) -> Path:
    macro = Path(record["file_path"])
    if macro.is_symlink() or not macro.is_file() or macro.suffix.casefold() != ".fcmacro":
        raise PermissionError("Governed FreeCAD macro must be a regular .FCMacro file")
    macro = macro.resolve(strict=True)
    size = macro.stat().st_size
    if size <= 0 or size > _FREECAD_MAX_MACRO_BYTES:
        raise ValueError("FreeCAD macro size is empty or exceeds the 2 MiB limit")
    try:
        source = macro.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError("FreeCAD macro must be readable UTF-8 text") from exc
    if "# Generated by EVA FreeCAD Adapter." not in source:
        raise PermissionError("Only macros generated by the EVA FreeCAD adapter may execute")
    if "EVA_FREECAD_EXECUTION_OK:EVA-FCAD-" not in source:
        raise PermissionError("FreeCAD macro is missing the EVA execution verification marker")
    lowered = source.casefold()
    if any(token in lowered for token in _FREECAD_FORBIDDEN_MACRO_TOKENS):
        raise PermissionError("FreeCAD macro contains a prohibited file, network or process operation")
    _validate_freecad_macro_source(source)
    return macro


def _pump_freecad_stream(
    stream: Any, handle: Any, limit_hit: threading.Event,
    errors: list[BaseException],
) -> None:
    written = 0
    try:
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            remaining = _FREECAD_MAX_LOG_BYTES - written
            if len(chunk) > remaining:
                if remaining:
                    handle.write(chunk[:remaining])
                handle.flush()
                limit_hit.set()
                break
            handle.write(chunk)
            written += len(chunk)
        handle.flush()
    except BaseException as exc:
        errors.append(exc)
    finally:
        try:
            stream.close()
        except OSError:
            pass


def run_freecad_macro(
    macro_data_id: str, *, approval_id: str, owner_id: str,
    workspace_id: str, actor_id: str,
    timeout_seconds: int = _FREECAD_DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run one approved EVA-generated FreeCAD macro using the local CLI only."""
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
        raise ValueError("FreeCAD timeout must be an integer")
    if not 1 <= timeout_seconds <= 3600:
        raise ValueError("FreeCAD timeout must be between 1 and 3600 seconds")
    if actor_id != owner_id:
        raise PermissionError("Only the governed data owner may execute a FreeCAD macro")

    record = _validate_artifact_scope(
        macro_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id
    )
    macro = _validate_freecad_macro_file(record)
    macro_source = macro.read_text(encoding="utf-8")
    export_match = re.findall(
        r"(?m)^# EVA_STEP_EXPORT_NAME:([A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.(?:step|stp))$",
        macro_source, flags=re.IGNORECASE,
    )
    if len(export_match) > 1:
        raise PermissionError("FreeCAD macro contains ambiguous STEP export metadata")
    export_filename = export_match[0] if export_match else None
    export_object_names = []
    if export_filename is not None:
        export_tree = ast.parse(macro_source, mode="exec")
        for node in ast.walk(export_tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "Part"
                and node.func.attr == "export"
            ):
                export_object_names = [
                    value.args[0].value for value in node.args[0].elts
                ]
    staged_export_path = None
    executable, _tool = _resolve_freecad_cli()
    execution_identity = build_freecad_execution_identity(
        macro_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id
    )

    log_root = Path(tempfile.mkdtemp(prefix="eva-freecad-run-"))
    staged_export_path = (
        log_root / "_eva_export.step" if export_filename is not None else None
    )
    try:
        execution_macro = _stage_freecad_macro_copy(macro, record, log_root)
        # Consume the one-use approval only after the exact execution copy is staged.
        consume_execution_approval(
            approval_id, macro_data_id, tool_id="freecad",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            execution_identity=execution_identity,
        )
    except BaseException:
        shutil.rmtree(log_root, ignore_errors=True)
        raise

    stdout_path = log_root / "stdout.log"
    stderr_path = log_root / "stderr.log"
    process = None
    try:
        record_governance_event(
            macro_data_id, "freecad_execution_started",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"executable_sha256": sha256_file(executable),
                     "macro_sha256": record["sha256"], "log_directory": str(log_root)},
        )
        with stdout_path.open("xb") as stdout_handle, stderr_path.open("xb") as stderr_handle:
            if sha256_file(execution_macro) != record["sha256"]:
                raise PermissionError("Staged FreeCAD macro changed immediately before launch")

            # Re-resolve and re-hash the CLI immediately before process creation.
            launch_executable, launch_tool = _resolve_freecad_cli()
            expected_executable_hash = _tool.get("executable_sha256")
            if (
                launch_executable.resolve(strict=True)
                != executable.resolve(strict=True)
                or not expected_executable_hash
                or launch_tool.get("executable_sha256") != expected_executable_hash
                or sha256_file(launch_executable) != expected_executable_hash
            ):
                raise PermissionError(
                    "Validated FreeCAD executable changed immediately before launch"
                )
            executable = launch_executable

            process = subprocess.Popen(
                [str(executable), str(execution_macro)],
                shell=False, cwd=str(log_root), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            limit_hit = threading.Event()
            stream_errors: list[BaseException] = []
            readers = [
                threading.Thread(
                    target=_pump_freecad_stream,
                    args=(process.stdout, stdout_handle, limit_hit, stream_errors),
                    daemon=True,
                ),
                threading.Thread(
                    target=_pump_freecad_stream,
                    args=(process.stderr, stderr_handle, limit_hit, stream_errors),
                    daemon=True,
                ),
            ]
            for reader in readers:
                reader.start()

            deadline = time.monotonic() + timeout_seconds
            timed_out = False
            while process.poll() is None:
                if limit_hit.is_set():
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                time.sleep(0.05)

            if timed_out or limit_hit.is_set():
                try:
                    process.kill()
                except OSError:
                    pass
            try:
                return_code = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                return_code = process.wait(timeout=5)

            join_deadline = time.monotonic() + _FREECAD_STREAM_JOIN_SECONDS
            for reader in readers:
                reader.join(max(0.0, join_deadline - time.monotonic()))
            if any(reader.is_alive() for reader in readers):
                raise RuntimeError("FreeCAD log capture did not stop after process exit")
            if stream_errors:
                raise RuntimeError("FreeCAD stdout/stderr capture failed") from stream_errors[0]

        if timed_out:
            raise subprocess.TimeoutExpired([str(executable), str(execution_macro)], timeout_seconds)
        if limit_hit.is_set():
            raise RuntimeError("FreeCAD stdout or stderr exceeded the 10 MiB log limit")
        stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace")
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")
        sentinel = re.search(r"^EVA_FREECAD_EXECUTION_OK:(EVA-FCAD-[A-F0-9]+)$",
                             stdout_text, flags=re.MULTILINE)
        if return_code != 0:
            raise RuntimeError(f"FreeCAD CLI exited with code {return_code}")
        if sentinel is None:
            raise RuntimeError("FreeCAD macro did not emit the required successful geometry-validation marker")

        export_result = None
        if export_filename is not None:
            from .freecad_adapter import publish_freecad_step_export

            export_result = publish_freecad_step_export(
                staged_export_path, export_filename,
                owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
                object_names=export_object_names,
                source_macro_data_id=macro_data_id,
                source_macro_sha256=record["sha256"],
            )
            staged_export_path.unlink(missing_ok=True)

        result = {
            "status": "completed",
            "macro_data_id": macro_data_id,
            "macro_sha256": record["sha256"],
            "macro_id": sentinel.group(1),
            "execution_performed": True,
            "machine_started": False,
            "export_performed": export_result is not None,
            "step_export": export_result,
            "return_code": return_code,
            "stdout_log": str(stdout_path),
            "stderr_log": str(stderr_path),
            "log_directory": str(log_root),
        }
        record_governance_event(
            macro_data_id, "freecad_execution_completed",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"macro_id": result["macro_id"], "return_code": return_code,
                     "stdout_sha256": sha256_file(stdout_path),
                     "stderr_sha256": sha256_file(stderr_path),
                     "step_export_data_id": export_result["data_id"] if export_result else None,
                     "step_export_sha256": export_result["sha256"] if export_result else None},
        )
        return result
    except BaseException as exc:
        if staged_export_path is not None:
            try:
                staged_export_path.unlink(missing_ok=True)
            except OSError:
                pass
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                pass
        try:
            record_governance_event(
                macro_data_id, "freecad_execution_failed",
                owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
                details={"error_type": type(exc).__name__, "log_directory": str(log_root)},
            )
        except Exception as audit_error:
            if hasattr(exc, "add_note"):
                exc.add_note(
                    "FreeCAD execution failure audit could not be recorded: "
                    f"{type(audit_error).__name__}: {audit_error}"
                )
        raise



def build_gmsh_geometry_preflight_argv(
    *,
    docker_executable: str,
    image_digest: str,
    source_directory: str | os.PathLike[str],
    work_directory: str | os.PathLike[str],
) -> list[str]:
    """Build an offline, read-only-input Gmsh OpenCASCADE preflight command."""
    if not _is_immutable_image_ref(image_digest):
        raise ValueError("CAD sandbox image must use an immutable sha256 image identity")
    if not isinstance(docker_executable, str) or not docker_executable.strip():
        raise ValueError("docker_executable is required")

    executable_path = Path(docker_executable).expanduser()
    if executable_path.is_symlink():
        raise ValueError("Docker executable must not be a symlink")
    executable = executable_path.resolve(strict=True)
    if not executable.is_file():
        raise ValueError("Docker executable must be an existing regular file")

    source = Path(source_directory).expanduser()
    work = Path(work_directory).expanduser()
    if source.is_symlink() or work.is_symlink():
        raise ValueError("Geometry-preflight mount directories must not be symlinks")
    source = source.resolve(strict=True)
    work = work.resolve(strict=True)
    if not source.is_dir() or not work.is_dir():
        raise ValueError("Geometry-preflight mounts must be existing directories")
    if source == work or source in work.parents or work in source.parents:
        raise ValueError("Geometry-preflight mounts must be separate and non-nested")
    if any("," in str(item) or any(ord(ch) < 32 for ch in str(item))
           for item in (source, work)):
        raise ValueError("Geometry-preflight mount paths contain unsupported characters")

    staged_step = source / "source.step"
    staged_geo = work / "preflight.geo"
    for staged, label in (
        (staged_step, "STEP input"),
        (staged_geo, "geometry script"),
    ):
        if staged.is_symlink() or not staged.is_file():
            raise ValueError(
                f"Staged geometry-preflight {label} must be a regular non-symlink file"
            )

    return [
        str(executable), "run", "--rm", "--pull=never",
        "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=" + _DEFAULT_PIDS,
        "--memory=" + _DEFAULT_MEMORY, "--cpus=" + _DEFAULT_CPUS,
        "--user=1000:1000", "--tmpfs=/tmp:rw,noexec,nosuid,size=64m",
        "--mount", f"type=bind,src={source},dst=/source,readonly",
        "--mount", f"type=bind,src={work},dst=/work",
        image_digest, "gmsh", "/work/preflight.geo", "-0", "-v", "4",
    ]


def run_gmsh_job(
    staged_job: dict[str, str],
    *,
    image_digest: str,
    approval_id: str,
    script_data_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    timeout_seconds: int = _GMSH_DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute one staged Gmsh job in a verified, offline Docker sandbox.

    Docker must be registered, SHA-256 validated, and explicitly enabled.
    The local image must already exist under the exact RepoDigest or immutable
    local Image ID; this function never pulls images or invokes a shell.
    """
    required = (
        "job_id", "job_directory", "input_directory", "output_directory",
        "input_filename", "output_filename", "staged_geo_sha256", "staged_step_sha256",
        "script_data_id", "source_data_id",
    )
    if not isinstance(staged_job, dict) or any(
        not isinstance(staged_job.get(key), str) or not staged_job[key].strip()
        for key in required
    ):
        raise ValueError("A complete staged Gmsh job manifest is required")
    if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool) or not 1 <= timeout_seconds <= 7200:
        raise ValueError("Gmsh execution timeout must be between 1 and 7200 seconds")
    if (not isinstance(script_data_id, str) or not script_data_id.strip()
            or staged_job["script_data_id"] != script_data_id):
        raise PermissionError("Gmsh staging manifest does not match the approved script Data ID")

    job_root = Path(staged_job["job_directory"]).expanduser()
    input_dir = Path(staged_job["input_directory"]).expanduser()
    output_dir = Path(staged_job["output_directory"]).expanduser()
    if any(path.is_symlink() for path in (job_root, input_dir, output_dir)):
        raise ValueError("Gmsh job and mount directories must not be symlinks")
    job_root = job_root.resolve(strict=True)
    input_dir = input_dir.resolve(strict=True)
    output_dir = output_dir.resolve(strict=True)
    if (input_dir.parent != job_root or output_dir.parent != job_root
            or input_dir == output_dir):
        raise ValueError("Staged Gmsh directories do not match the job manifest")
    staged_geo = input_dir / staged_job["input_filename"]
    staged_step = input_dir / "source.step"
    for path, expected_hash, label in (
        (staged_geo, staged_job["staged_geo_sha256"], "Gmsh script"),
        (staged_step, staged_job["staged_step_sha256"], "STEP input"),
    ):
        if path.is_symlink() or not path.is_file():
            raise PermissionError(f"Staged {label} must be a regular non-symlink file")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise ValueError(f"Staged {label} SHA-256 manifest is invalid")
        if sha256_file(path) != expected_hash:
            raise PermissionError(f"Staged {label} changed after staging")
    cid_file = job_root / "container.cid"
    if cid_file.exists() or cid_file.is_symlink():
        raise ValueError("Gmsh Docker container ID file already exists")
    output_path = output_dir / staged_job["output_filename"]
    if output_path.exists() or output_path.is_symlink():
        raise ValueError("Gmsh output path must be absent before execution")

    docker_tool = tool_registry.resolve_tool("docker")
    docker_path = docker_tool["executable_path"]
    docker = Path(docker_path)
    if docker.is_symlink() or not docker.is_file():
        raise PermissionError("Validated Docker executable is no longer a regular file")

    if not _is_immutable_image_ref(image_digest):
        raise ValueError("CAD sandbox image must use an immutable sha256 image identity")
    if _IMAGE_ID.fullmatch(image_digest):
        inspect_format = "{{.Id}}"
        expected_identity = image_digest
        identity_kind = "Image ID"
    else:
        inspect_format = "{{json .RepoDigests}}"
        expected_identity = image_digest
        identity_kind = "RepoDigest"
    inspect = subprocess.run(
        [str(docker), "image", "inspect", image_digest, "--format", inspect_format],
        shell=False, check=False, capture_output=True, text=True,
        timeout=_GMSH_IMAGE_INSPECT_TIMEOUT_SECONDS,
    )
    if inspect.returncode != 0:
        raise RuntimeError("Pinned Gmsh image is not available locally; image pulls are disabled")
    if identity_kind == "Image ID":
        actual_identity = inspect.stdout.strip()
        if actual_identity != expected_identity:
            raise PermissionError("Local Docker image ID does not match the approved Gmsh image")
    else:
        try:
            repo_digests = json.loads(inspect.stdout)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Docker returned an invalid local image identity response") from exc
        if not isinstance(repo_digests, list) or expected_identity not in repo_digests:
            raise PermissionError("Local Docker image RepoDigest does not match the approved Gmsh image")

    # Re-resolve immediately before approval consumption to catch executable replacement.
    docker_tool = tool_registry.resolve_tool("docker")
    if Path(docker_tool["executable_path"]).resolve(strict=True) != docker.resolve(strict=True):
        raise PermissionError("Validated Docker executable path changed during preflight")
    argv = build_gmsh_sandbox_argv(
        docker_executable=str(docker), image_digest=image_digest,
        input_directory=input_dir, output_directory=output_dir,
        input_filename=staged_job["input_filename"],
        output_filename=staged_job["output_filename"],
    )
    # Add a host-side container ID file so timeout cleanup can target only this job.
    argv[3:3] = ["--cidfile=" + str(cid_file), "--label=eva.gmsh.job=" + staged_job["job_id"]]

    source_record = get_record(staged_job["source_data_id"])
    if (
        source_record is None
        or source_record.get("owner_id") != owner_id
        or source_record.get("workspace_id") != workspace_id
        or source_record.get("sha256") != staged_job["staged_step_sha256"]
    ):
        raise PermissionError("Gmsh source STEP Data ID no longer matches the staged mesh job")
    source_path = Path(source_record["file_path"])
    if (
        source_path.is_symlink() or not source_path.is_file()
        or sha256_file(source_path) != source_record["sha256"]
    ):
        raise PermissionError("Governed Gmsh source STEP changed after registration")
    if not authorize_data_action(
        staged_job["source_data_id"], actor_id=actor_id,
        workspace_id=workspace_id, action="execute",
    ):
        raise PermissionError("Execute permission is required for the governed Gmsh source STEP")

    # Consume approval only after all non-mutating preflight checks have passed.
    consume_execution_approval(
        approval_id, script_data_id, tool_id="gmsh",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        execution_identity=build_gmsh_execution_identity(staged_job, image_digest),
    )

    process = None
    try:
        record_governance_event(
            script_data_id, "gmsh_execution_started",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"job_id": staged_job["job_id"], "image_digest": image_digest,
                     "timeout_seconds": timeout_seconds},
        )
        # The hardened Gmsh container runs as UID/GID 1000. Keep the job
        # private and grant write access only to its output bind mount.
        output_dir.chmod(0o777)
        stdout_path = job_root / "gmsh.stdout.log"
        stderr_path = job_root / "gmsh.stderr.log"
        output_limit_hit = threading.Event()
        capture_errors: list[BaseException] = []
        with stdout_path.open("xb") as stdout_handle, stderr_path.open("xb") as stderr_handle:
            process = subprocess.Popen(
                argv, shell=False, cwd=str(job_root),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0,
            )
            readers = [
                threading.Thread(
                    target=_pump_limited_stream,
                    args=(stream, handle, _MAX_GMSH_GEOMETRY_LOG_BYTES,
                          output_limit_hit, capture_errors),
                    daemon=True,
                )
                for stream, handle in (
                    (process.stdout, stdout_handle),
                    (process.stderr, stderr_handle),
                )
            ]
            for reader in readers:
                reader.start()

            timed_out = False
            deadline = time.monotonic() + timeout_seconds
            while process.poll() is None:
                if output_limit_hit.is_set() or capture_errors:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                output_limit_hit.wait(_GMSH_POLL_SECONDS)

            if timed_out or output_limit_hit.is_set() or capture_errors:
                _stop_runner_process(process)

            join_deadline = time.monotonic() + _GMSH_STREAM_JOIN_SECONDS
            for reader in readers:
                reader.join(timeout=max(0.0, join_deadline - time.monotonic()))

            streams_open = any(reader.is_alive() for reader in readers)
            if timed_out or output_limit_hit.is_set() or capture_errors or streams_open:
                _stop_runner_process(process)
                if cid_file.is_file() and not cid_file.is_symlink():
                    container_id = cid_file.read_text(encoding="ascii").strip()
                    if re.fullmatch(r"[0-9a-f]{64}", container_id):
                        cleanup = subprocess.run(
                            [str(docker), "rm", "--force", container_id],
                            shell=False, check=False, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=_GMSH_CLEANUP_TIMEOUT_SECONDS,
                        )
                        if cleanup.returncode != 0:
                            raise RuntimeError("Gmsh runner stopped and Docker container cleanup failed")
                    else:
                        raise RuntimeError("Gmsh runner stopped; Docker returned an invalid container ID")
                else:
                    raise RuntimeError("Gmsh runner stopped before a container ID was recorded; cleanup requires review")
                if timed_out:
                    raise TimeoutError(f"Gmsh execution exceeded {timeout_seconds} seconds")
                if output_limit_hit.is_set():
                    raise RuntimeError("Gmsh stdout or stderr exceeded the 10 MiB log limit")
                if capture_errors:
                    raise RuntimeError("Gmsh stdout/stderr capture failed") from capture_errors[0]
                raise RuntimeError("Gmsh stdout/stderr streams did not close after runner exit")

            return_code = process.returncode

        if return_code != 0:
            stderr_tail = stderr_path.read_bytes()[-4096:].decode("utf-8", errors="replace").strip()
            diagnostic = f"; stderr tail: {stderr_tail}" if stderr_tail else ""
            raise RuntimeError(
                f"Gmsh Docker runner exited with code {return_code}{diagnostic}"
            )
        validated = validate_gmsh_output(output_dir, staged_job["output_filename"])
        source_record = get_record(staged_job["source_data_id"])
        if (
            source_record is None
            or source_record.get("owner_id") != owner_id
            or source_record.get("workspace_id") != workspace_id
            or source_record.get("sha256") != staged_job["staged_step_sha256"]
        ):
            raise PermissionError("Gmsh source STEP Data ID no longer matches the staged mesh job")
        source_path = Path(source_record["file_path"])
        if (
            source_path.is_symlink() or not source_path.is_file()
            or sha256_file(source_path) != source_record["sha256"]
        ):
            raise PermissionError("Governed Gmsh source STEP changed after registration")
        if not authorize_data_action(
            staged_job["source_data_id"], actor_id=actor_id,
            workspace_id=workspace_id, action="execute",
        ):
            raise PermissionError("Execute permission is required for the governed Gmsh source STEP")
        mesh_path = Path(validated["path"])
        if (
            mesh_path.is_symlink() or not mesh_path.is_file()
            or mesh_path.resolve(strict=True).parent != output_dir
            or sha256_file(mesh_path) != validated["sha256"]
        ):
            raise PermissionError("Validated Gmsh mesh changed or escaped its trusted output directory")
        mesh_record = register_import(
            mesh_path,
            source=f"engineering_generated:gmsh_mesh:{staged_job['job_id']}",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            classification=source_record["classification"],
            permissions={
                "read": [owner_id], "write": [owner_id],
                "execute": [owner_id], "delete": [],
            },
            project_id=source_record.get("project_id"),
            component_id=source_record.get("component_id"),
            content_sha256=validated["sha256"],
            content_size_bytes=validated["size_bytes"],
        )
        if sha256_file(mesh_path) != validated["sha256"]:
            raise PermissionError("Gmsh mesh changed during Data Governance registration")
        validated["data_id"] = mesh_record["data_id"]
        validated["classification"] = source_record["classification"]
        result = {
            "job_id": staged_job["job_id"],
            "status": "completed",
            "execution_performed": True,
            "mesh_generation_performed": True,
            "return_code": return_code,
            "mesh": validated,
        }
        record_governance_event(
            script_data_id, "gmsh_execution_completed",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"job_id": staged_job["job_id"], "mesh_sha256": validated["sha256"],
                     "mesh_data_id": validated["data_id"],
                     "node_count": validated["node_count"],
                     "element_count": validated["element_count"]},
        )
        record_governance_event(
            staged_job["source_data_id"], "gmsh_mesh_registered",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"job_id": staged_job["job_id"], "mesh_data_id": validated["data_id"],
                     "mesh_sha256": validated["sha256"]},
        )
        return result
    except Exception as exc:
        try:
            record_governance_event(
                script_data_id, "gmsh_execution_failed",
                owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
                details={"job_id": staged_job["job_id"], "error_type": type(exc).__name__},
            )
        except Exception as audit_error:
            if hasattr(exc, "add_note"):
                exc.add_note(
                    "Gmsh execution failure audit could not be recorded: "
                    f"{type(audit_error).__name__}: {audit_error}"
                )
        raise
    finally:
        # Re-lock the output bind mount after success or any failure.
        output_dir.chmod(0o700)


_MAX_GMSH_GEOMETRY_LOG_BYTES = 10 * 1024 * 1024
_GMSH_CONTAINER_NAME_PREFIX = "eva-geo-"
_GMSH_READ_CHUNK_BYTES = 64 * 1024
_GMSH_POLL_SECONDS = 0.05
_GMSH_STREAM_JOIN_SECONDS = 5


def _verify_staged_geometry_inputs(
    staged_step: Path, staged_geo: Path, staged_job: dict[str, str]
) -> None:
    """Fail closed unless the staged STEP and GEO files still match their SHA-256."""
    for path, expected_hash, label in (
        (staged_step, staged_job["staged_step_sha256"], "STEP input"),
        (staged_geo, staged_job["staged_geo_sha256"], "geometry script"),
    ):
        if path.is_symlink() or not path.is_file():
            raise PermissionError(f"Staged {label} must be a regular non-symlink file")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise ValueError(f"Staged {label} SHA-256 manifest is invalid")
        if sha256_file(path) != expected_hash:
            raise PermissionError(f"Staged {label} changed after staging")


def _pump_limited_stream(
    stream: Any,
    handle: Any,
    limit_bytes: int,
    limit_hit: threading.Event,
    errors: list[BaseException],
) -> None:
    """Copy a process stream to a log file, stopping as soon as limit_bytes is exceeded."""
    written = 0
    try:
        while True:
            chunk = stream.read(_GMSH_READ_CHUNK_BYTES)
            if not chunk:
                break
            remaining = limit_bytes - written
            if len(chunk) > remaining:
                if remaining > 0:
                    handle.write(chunk[:remaining])
                limit_hit.set()
                break
            handle.write(chunk)
            written += len(chunk)
        handle.flush()
    except BaseException as exc:  # recorded and handled by the supervising thread
        errors.append(exc)
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _stop_runner_process(process: subprocess.Popen) -> None:
    """Kill the local `docker run` client without raising."""
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _remove_gmsh_container(docker: Path, container_name: str, reason: str) -> None:
    """`docker kill` then `docker rm --force` the named container; fail closed on error."""
    failure = (
        f"Geometry preflight {reason} and Docker cleanup failed; cleanup requires review"
    )
    try:
        subprocess.run(
            [str(docker), "kill", container_name],
            shell=False, check=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=_GMSH_CLEANUP_TIMEOUT_SECONDS,
        )
        removal = subprocess.run(
            [str(docker), "rm", "--force", container_name],
            shell=False, check=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=_GMSH_CLEANUP_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(failure) from exc
    detail = (removal.stderr or b"").decode("utf-8", errors="replace").lower()
    if removal.returncode != 0 and not (
        "no such container" in detail or "already in progress" in detail
    ):
        raise RuntimeError(failure)


def run_gmsh_geometry_preflight(
    staged_job: dict[str, str],
    *,
    image_digest: str,
    approval_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    timeout_seconds: int = _GMSH_DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute an approved, offline OpenCASCADE geometry-only preflight."""
    required = (
        "job_id", "job_directory", "source_directory", "work_directory",
        "source_data_id", "staged_geo_sha256", "staged_step_sha256",
    )
    if not isinstance(staged_job, dict) or any(
        not isinstance(staged_job.get(key), str) or not staged_job[key].strip()
        for key in required
    ):
        raise ValueError("Geometry preflight manifest is incomplete")

    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
        raise ValueError("Geometry preflight timeout must be an integer")
    if not 1 <= timeout_seconds <= 7200:
        raise ValueError("Geometry preflight timeout must be between 1 and 7200 seconds")

    if actor_id != owner_id or not all(
        isinstance(value, str) and value.strip()
        for value in (approval_id, owner_id, workspace_id, actor_id)
    ):
        raise PermissionError("Authenticated owner and one-time approval are required")

    job_root = Path(staged_job["job_directory"])
    source_dir = Path(staged_job["source_directory"])
    work_dir = Path(staged_job["work_directory"])

    for directory, label in (
        (job_root, "job"), (source_dir, "source"), (work_dir, "work"),
    ):
        if directory.is_symlink() or not directory.is_dir():
            raise PermissionError(f"Geometry preflight {label} directory is invalid")

    job_root = job_root.resolve(strict=True)
    source_dir = source_dir.resolve(strict=True)
    work_dir = work_dir.resolve(strict=True)
    if (
        source_dir.parent != job_root
        or work_dir.parent != job_root
        or source_dir == work_dir
    ):
        raise ValueError("Geometry preflight directories do not match the job manifest")

    staged_step = source_dir / "source.step"
    staged_geo = work_dir / "preflight.geo"
    _verify_staged_geometry_inputs(staged_step, staged_geo, staged_job)

    cid_file = job_root / "container.cid"
    stdout_path = job_root / "geometry.stdout.log"
    stderr_path = job_root / "geometry.stderr.log"
    for path in (cid_file, stdout_path, stderr_path):
        if path.exists() or path.is_symlink():
            raise ValueError("Geometry preflight execution artifacts must be absent")

    docker_tool = tool_registry.resolve_tool("docker")
    docker = Path(docker_tool["executable_path"])
    if docker.is_symlink() or not docker.is_file():
        raise PermissionError("Validated Docker executable is no longer a regular file")
    docker = docker.resolve(strict=True)

    if not _is_immutable_image_ref(image_digest):
        raise ValueError("CAD sandbox image must use an immutable sha256 image identity")

    if _IMAGE_ID.fullmatch(image_digest):
        inspect_format = "{{.Id}}"
        identity_kind = "Image ID"
    else:
        inspect_format = "{{json .RepoDigests}}"
        identity_kind = "RepoDigest"

    inspect = subprocess.run(
        [str(docker), "image", "inspect", image_digest, "--format", inspect_format],
        shell=False, check=False, capture_output=True, text=True,
        timeout=_GMSH_IMAGE_INSPECT_TIMEOUT_SECONDS,
    )
    if inspect.returncode != 0:
        raise RuntimeError("Pinned Gmsh image is not available locally; image pulls are disabled")

    if identity_kind == "Image ID":
        if inspect.stdout.strip() != image_digest:
            raise PermissionError("Local Docker image ID does not match the approved image")
    else:
        try:
            repo_digests = json.loads(inspect.stdout)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Docker returned an invalid local image identity response") from exc
        if not isinstance(repo_digests, list) or image_digest not in repo_digests:
            raise PermissionError("Local Docker image RepoDigest does not match the approved image")

    docker_tool = tool_registry.resolve_tool("docker")
    if Path(docker_tool["executable_path"]).resolve(strict=True) != docker:
        raise PermissionError("Validated Docker executable path changed during preflight")

    argv = build_gmsh_geometry_preflight_argv(
        docker_executable=str(docker),
        image_digest=image_digest,
        source_directory=source_dir,
        work_directory=work_dir,
    )
    container_name = _GMSH_CONTAINER_NAME_PREFIX + uuid.uuid4().hex
    argv[3:3] = [
        "--name=" + container_name,
        "--cidfile=" + str(cid_file),
        "--label=eva.gmsh.geometry_preflight=" + staged_job["job_id"],
    ]

    identity = build_gmsh_geometry_preflight_identity(staged_job, image_digest)
    consume_execution_approval(
        approval_id, staged_job["source_data_id"],
        tool_id="gmsh_geometry_preflight",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        execution_identity=identity,
    )

    try:
        record_governance_event(
            staged_job["source_data_id"], "gmsh_geometry_preflight_started",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={
                "job_id": staged_job["job_id"],
                "image_digest": image_digest,
                "timeout_seconds": timeout_seconds,
                "container_name": container_name,
            },
        )
        # Re-verify the staged inputs immediately before launch to keep the
        # check-to-use window as small as possible.
        _verify_staged_geometry_inputs(staged_step, staged_geo, staged_job)

        output_limit_hit = threading.Event()
        capture_errors: list[BaseException] = []
        with stdout_path.open("xb") as stdout_handle, stderr_path.open("xb") as stderr_handle:
            process = subprocess.Popen(
                argv, shell=False, cwd=str(job_root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0,
            )
            readers = [
                threading.Thread(
                    target=_pump_limited_stream,
                    args=(stream, handle, _MAX_GMSH_GEOMETRY_LOG_BYTES,
                          output_limit_hit, capture_errors),
                    daemon=True,
                )
                for stream, handle in (
                    (process.stdout, stdout_handle),
                    (process.stderr, stderr_handle),
                )
            ]
            for reader in readers:
                reader.start()

            timed_out = False
            deadline = time.monotonic() + timeout_seconds
            while process.poll() is None:
                if output_limit_hit.is_set() or capture_errors:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                output_limit_hit.wait(_GMSH_POLL_SECONDS)

            if timed_out or output_limit_hit.is_set() or capture_errors:
                _stop_runner_process(process)

            join_deadline = time.monotonic() + _GMSH_STREAM_JOIN_SECONDS
            for reader in readers:
                reader.join(timeout=max(0.0, join_deadline - time.monotonic()))

            if timed_out:
                reason = "timed out"
            elif output_limit_hit.is_set():
                reason = "exceeded the output limit"
            elif capture_errors:
                reason = "output capture failed"
            elif any(reader.is_alive() for reader in readers):
                reason = "left output streams open"
            else:
                reason = None

            if reason is not None:
                _stop_runner_process(process)
                _remove_gmsh_container(docker, container_name, reason)
                if timed_out:
                    raise TimeoutError(
                        f"Geometry preflight exceeded {timeout_seconds} seconds"
                    )
                if output_limit_hit.is_set():
                    raise ValueError(
                        "Geometry preflight output exceeded the 10 MiB per-stream log limit"
                    )
                if capture_errors:
                    raise RuntimeError("Geometry preflight output capture failed") from capture_errors[0]
                raise RuntimeError("Geometry preflight left output streams open")

            return_code = process.returncode

        if return_code != 0:
            raise RuntimeError(
                f"Geometry preflight Docker runner exited with code {return_code}"
            )

        if not cid_file.is_file() or cid_file.is_symlink():
            raise RuntimeError("Geometry preflight did not produce a valid Docker container ID")
        container_id = cid_file.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise RuntimeError("Geometry preflight Docker container ID is invalid")

        for path, label in (
            (stdout_path, "stdout"), (stderr_path, "stderr"),
        ):
            if path.is_symlink() or not path.is_file():
                raise PermissionError(f"Geometry preflight {label} log is not a regular file")
            if path.stat().st_size > _MAX_GMSH_GEOMETRY_LOG_BYTES:
                raise ValueError(f"Geometry preflight {label} log exceeds 10 MiB")

        output = stdout_path.read_text(encoding="utf-8", errors="strict")
        validated = parse_gmsh_geometry_preflight(output)
        result = {
            "job_id": staged_job["job_id"],
            "status": "completed",
            "execution_performed": True,
            "mesh_generation_performed": False,
            "solver_execution_performed": False,
            "return_code": return_code,
            "geometry": validated,
        }
        record_governance_event(
            staged_job["source_data_id"], "gmsh_geometry_preflight_completed",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={
                "job_id": staged_job["job_id"],
                "solid_count": validated["solid_count"],
                "total_volume_mm3": validated["total_volume_mm3"],
                "bounds_mm": validated["overall_bounding_box_mm"],
            },
        )
        return result
    except Exception as exc:
        try:
            record_governance_event(
                staged_job["source_data_id"], "gmsh_geometry_preflight_failed",
                owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
                details={
                    "job_id": staged_job["job_id"],
                    "error_type": type(exc).__name__,
                },
            )
        except Exception as audit_error:
            if hasattr(exc, "add_note"):
                exc.add_note(
                    "Gmsh geometry-preflight failure audit could not be recorded: "
                    f"{type(audit_error).__name__}: {audit_error}"
                )
        raise

_MAX_GMSH_OUTPUT_BYTES = 512 * 1024 * 1024


def _tetra_mean_ratio(points: tuple[tuple[float, float, float], ...]) -> float:
    """Return scale-invariant tetrahedron mean-ratio quality in [0, 1]."""
    if len(points) != 4:
        raise ValueError("A linear tetrahedron must have exactly four nodes")

    edges = ((0, 1), (0, 2), (0, 3), (1, 2), (1, 3), (2, 3))
    edge_sum = sum(
        sum((points[a][axis] - points[b][axis]) ** 2 for axis in range(3))
        for a, b in edges
    )
    if edge_sum <= 0.0:
        return 0.0

    a, b, c, d = points
    u = tuple(b[i] - a[i] for i in range(3))
    v = tuple(c[i] - a[i] for i in range(3))
    w = tuple(d[i] - a[i] for i in range(3))
    cross = (
        v[1] * w[2] - v[2] * w[1],
        v[2] * w[0] - v[0] * w[2],
        v[0] * w[1] - v[1] * w[0],
    )
    determinant = sum(u[i] * cross[i] for i in range(3))
    volume = abs(determinant) / 6.0
    if volume == 0.0:
        return 0.0

    quality = 12.0 * (3.0 * volume) ** (2.0 / 3.0) / edge_sum
    return min(1.0, max(0.0, quality))


_GEOMETRY_COUNT_RE = re.compile(r"^EVA_VOLUME_COUNT=(\d+)$")
_GEOMETRY_VOLUME_RE = re.compile(
    r"^EVA_VOLUME tag=(\d+) mass=([^,\s]+) "
    r"bbox=([^,\s]+),([^,\s]+),([^,\s]+),"
    r"([^,\s]+),([^,\s]+),([^,\s]+)$"
)


def parse_gmsh_geometry_preflight(output: str) -> dict[str, Any]:
    """Validate OpenCASCADE solid count, positive volumes and finite bounds."""
    if not isinstance(output, str):
        raise ValueError("Gmsh geometry output must be text")
    if len(output) > 10 * 1024 * 1024:
        raise ValueError("Gmsh geometry output exceeds the 10 MiB limit")

    count_matches = []
    solids = []
    tags: set[int] = set()

    for raw_line in output.splitlines():
        line = raw_line.strip()
        count_match = _GEOMETRY_COUNT_RE.fullmatch(line)
        if count_match:
            count_matches.append(int(count_match.group(1)))
            continue

        volume_match = _GEOMETRY_VOLUME_RE.fullmatch(line)
        if not volume_match:
            continue

        tag = int(volume_match.group(1))
        if tag <= 0 or tag in tags:
            raise ValueError("Gmsh geometry output contains an invalid or duplicate solid tag")
        tags.add(tag)

        try:
            volume = float(volume_match.group(2))
            bounds = tuple(float(value) for value in volume_match.groups()[2:])
        except ValueError as exc:
            raise ValueError("Gmsh geometry output contains non-numeric metrics") from exc

        if not math.isfinite(volume) or volume <= 0:
            raise ValueError("Gmsh solid volume must be finite and positive")
        if not all(math.isfinite(value) for value in bounds):
            raise ValueError("Gmsh solid bounding box contains non-finite values")

        minimum = bounds[:3]
        maximum = bounds[3:]
        if any(upper <= lower for lower, upper in zip(minimum, maximum)):
            raise ValueError("Gmsh solid bounding box has invalid or zero extents")

        solids.append({
            "tag": tag,
            "volume_mm3": volume,
            "bounding_box_mm": {
                "min": list(minimum),
                "max": list(maximum),
            },
        })

    if len(count_matches) != 1:
        raise ValueError("Gmsh geometry output must contain exactly one solid count")
    declared_count = count_matches[0]

    if declared_count <= 0:
        raise ValueError("OpenCASCADE import produced zero solids")
    if declared_count != len(solids):
        raise ValueError("Gmsh solid count does not match the reported solid metrics")
    if len(tags) != len(solids):
        raise ValueError("Gmsh solid tags are inconsistent")

    overall_min = [
        min(s["bounding_box_mm"]["min"][axis] for s in solids)
        for axis in range(3)
    ]
    overall_max = [
        max(s["bounding_box_mm"]["max"][axis] for s in solids)
        for axis in range(3)
    ]

    return {
        "status": "validated",
        "validator": "gmsh_opencascade_geometry_preflight",
        "solid_count": declared_count,
        "solids": solids,
        "total_volume_mm3": sum(s["volume_mm3"] for s in solids),
        "overall_bounding_box_mm": {
            "min": overall_min,
            "max": overall_max,
        },
        "mesh_generation_performed": False,
        "solver_execution_performed": False,
    }

def validate_gmsh_output(
    output_directory: str | os.PathLike[str],
    output_filename: str,
) -> dict[str, Any]:
    """Validate a non-empty ASCII Gmsh 2.2 mesh before it can be accepted."""
    if not isinstance(output_filename, str) or not _ARTIFACT_NAME.fullmatch(output_filename):
        raise ValueError("Gmsh output filename is invalid")
    if not output_filename.lower().endswith(".msh"):
        raise ValueError("Gmsh output must use the .msh extension")
    directory = Path(output_directory).expanduser()
    if directory.is_symlink():
        raise ValueError("Gmsh output directory must not be a symlink")
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("Gmsh output path must be a directory")
    output_path = directory / output_filename
    if output_path.is_symlink() or not output_path.is_file():
        raise ValueError("Gmsh output must be a regular non-symlink file")
    size = output_path.stat().st_size
    if size <= 0 or size > _MAX_GMSH_OUTPUT_BYTES:
        raise ValueError("Gmsh output is empty or exceeds the 512 MiB validation limit")

    def read_ascii_line(stream) -> str:
        raw = stream.readline(1024 * 1024 + 1)
        if not raw or len(raw) > 1024 * 1024:
            raise ValueError("Gmsh output contains a missing or oversized record")
        try:
            return raw.decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise ValueError("Gmsh output must be ASCII MSH 2.2") from exc

    with output_path.open("rb") as stream:
        if read_ascii_line(stream) != "$MeshFormat":
            raise ValueError("Gmsh output is missing the MSH format header")
        format_fields = read_ascii_line(stream).split()
        if format_fields != ["2.2", "0", "8"]:
            raise ValueError("Gmsh output must be ASCII MSH 2.2 with 8-byte reals")
        if read_ascii_line(stream) != "$EndMeshFormat":
            raise ValueError("Gmsh output has an invalid format header terminator")
        if read_ascii_line(stream) != "$Nodes":
            raise ValueError("Gmsh output is missing its Nodes section")
        try:
            node_count = int(read_ascii_line(stream))
        except ValueError as exc:
            raise ValueError("Gmsh output has an invalid node count") from exc
        if node_count <= 0 or node_count > 50_000_000:
            raise ValueError("Gmsh output node count is outside supported limits")
        node_coordinates: dict[int, tuple[float, float, float]] = {}
        for _ in range(node_count):
            fields = read_ascii_line(stream).split()
            if len(fields) != 4:
                raise ValueError("Gmsh output contains a malformed node record")
            try:
                node_id = int(fields[0])
                coordinates = tuple(float(value) for value in fields[1:])
            except ValueError as exc:
                raise ValueError("Gmsh output contains a non-numeric node record") from exc
            if node_id <= 0 or node_id in node_coordinates:
                raise ValueError("Gmsh output contains an invalid or duplicate node ID")
            if not all(math.isfinite(value) for value in coordinates):
                raise ValueError("Gmsh output contains non-finite node coordinates")
            node_coordinates[node_id] = coordinates
        if read_ascii_line(stream) != "$EndNodes":
            raise ValueError("Gmsh output Nodes section is incomplete")
        if read_ascii_line(stream) != "$Elements":
            raise ValueError("Gmsh output is missing its Elements section")
        try:
            element_count = int(read_ascii_line(stream))
        except ValueError as exc:
            raise ValueError("Gmsh output has an invalid element count") from exc
        if element_count <= 0 or element_count > 100_000_000:
            raise ValueError("Gmsh output element count is outside supported limits")
        element_ids: set[int] = set()
        tetra_qualities: list[float] = []
        for _ in range(element_count):
            fields = read_ascii_line(stream).split()
            if len(fields) < 5:
                raise ValueError("Gmsh output contains a malformed element record")
            try:
                element_id = int(fields[0])
                element_type = int(fields[1])
                tag_count = int(fields[2])
                if element_type <= 0 or tag_count < 0 or len(fields) < 3 + tag_count + 1:
                    raise ValueError
                node_ids = [int(value) for value in fields[3 + tag_count:]]
            except ValueError as exc:
                raise ValueError("Gmsh output contains an invalid element record") from exc
            if element_id <= 0 or element_id in element_ids:
                raise ValueError("Gmsh output contains an invalid or duplicate element ID")
            element_ids.add(element_id)
            if not node_ids or any(node_id <= 0 for node_id in node_ids):
                raise ValueError("Gmsh output element has invalid node references")
            if len(set(node_ids)) != len(node_ids):
                raise ValueError("Gmsh output element contains duplicate node references")
            if any(node_id not in node_coordinates for node_id in node_ids):
                raise ValueError("Gmsh output element references a missing node")
            if element_type == 4:
                if len(node_ids) != 4:
                    raise ValueError("Gmsh linear tetrahedron must reference exactly four nodes")
                points = tuple(node_coordinates[node_id] for node_id in node_ids)
                tetra_qualities.append(_tetra_mean_ratio(points))
        if read_ascii_line(stream) != "$EndElements":
            raise ValueError("Gmsh output Elements section is incomplete")
        if any(line.strip() for line in stream):
            raise ValueError("Gmsh output contains unexpected trailing sections")

    return {
        "path": str(output_path),
        "size_bytes": size,
        "sha256": sha256_file(output_path),
        "node_count": node_count,
        "element_count": element_count,
        "format": "msh-2.2-ascii",
        "tetra_quality_metric": "mean_ratio",
        "tetra_quality_count": len(tetra_qualities),
        "tetra_quality_min": min(tetra_qualities) if tetra_qualities else None,
        "tetra_quality_average": (sum(tetra_qualities) / len(tetra_qualities)) if tetra_qualities else None,
        "tetra_quality_below_0_1": sum(value < 0.1 for value in tetra_qualities),
        "quality_assessment": "report_only",
        "status": "validated",
    }


def list_pending_execution_approval_audits(
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> list[dict[str, Any]]:
    """List unresolved approval audit rows for the authenticated data owner."""
    if any(not isinstance(value, str) or not value.strip()
           for value in (owner_id, workspace_id, actor_id)):
        raise ValueError("owner_id, workspace_id and actor_id are required")
    if actor_id != owner_id:
        raise PermissionError("Only the governed data owner may inspect execution approval audits")
    with _connect() as conn:
        _init(conn)
        rows = conn.execute(
            """SELECT p.approval_id, p.artifact_data_id, p.tool_id, p.approved_by AS actor_id,
                      a.event_action,
                      CASE WHEN a.approval_id IS NULL THEN 'missing'
                           WHEN a.artifact_data_id != p.artifact_data_id
                             OR a.tool_id != p.tool_id
                             OR a.owner_id != p.owner_id
                             OR a.workspace_id != p.workspace_id
                             OR a.actor_id != p.approved_by
                             THEN 'scope_mismatch'
                           WHEN (p.consumed_at IS NOT NULL AND p.revoked_at IS NULL
                                 AND a.event_action != 'cad_execution_approval_consumed')
                             OR (p.revoked_at IS NOT NULL AND p.consumed_at IS NULL
                                 AND a.event_action != 'cad_execution_approval_revoked')
                             OR (p.consumed_at IS NULL AND p.revoked_at IS NULL
                                 AND a.event_action != 'cad_execution_approval_granted')
                             OR (p.consumed_at IS NOT NULL AND p.revoked_at IS NOT NULL)
                             THEN 'lifecycle_mismatch'
                           WHEN a.governance_audit_status NOT IN ('pending', 'failed', 'recorded')
                             THEN 'invalid_status'
                           ELSE a.governance_audit_status END AS governance_audit_status,
                      a.audit_error, COALESCE(a.created_at, p.approved_at) AS created_at,
                      p.consumed_at, p.revoked_at
               FROM engineering_execution_approvals AS p
               LEFT JOIN engineering_execution_approval_audit AS a
                 ON a.approval_id = p.approval_id
               WHERE p.owner_id=? AND p.workspace_id=?
                 AND (a.approval_id IS NULL
                      OR a.artifact_data_id != p.artifact_data_id
                      OR a.tool_id != p.tool_id
                      OR a.owner_id != p.owner_id
                      OR a.workspace_id != p.workspace_id
                      OR a.actor_id != p.approved_by
                      OR (p.consumed_at IS NOT NULL AND p.revoked_at IS NULL
                          AND a.event_action != 'cad_execution_approval_consumed')
                      OR (p.revoked_at IS NOT NULL AND p.consumed_at IS NULL
                          AND a.event_action != 'cad_execution_approval_revoked')
                      OR (p.consumed_at IS NULL AND p.revoked_at IS NULL
                          AND a.event_action != 'cad_execution_approval_granted')
                      OR (p.consumed_at IS NOT NULL AND p.revoked_at IS NOT NULL)
                      OR a.governance_audit_status IN ('pending', 'failed')
                      OR a.governance_audit_status NOT IN ('pending', 'failed', 'recorded'))
               ORDER BY COALESCE(a.created_at, p.approved_at), p.approval_id""",
            (owner_id, workspace_id),
        ).fetchall()
    return [dict(row) for row in rows]



def recover_execution_approval_audit(
    approval_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, str]:
    """Repair an unresolved lifecycle audit without making a grant usable again."""
    if not isinstance(approval_id, str) or not approval_id.startswith("EVA-EXEC-"):
        raise ValueError("A valid execution approval ID is required")
    if any(not isinstance(value, str) or not value.strip()
           for value in (owner_id, workspace_id, actor_id)):
        raise ValueError("owner_id, workspace_id and actor_id are required")
    if actor_id != owner_id:
        raise PermissionError("Only the governed data owner may recover execution approval audits")

    with _connect() as conn:
        _init(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT p.*, a.actor_id AS audit_actor_id, a.event_action,
                      a.governance_audit_status, a.approval_id AS audit_row_id,
                      a.artifact_data_id AS audit_artifact_data_id,
                      a.tool_id AS audit_tool_id, a.owner_id AS audit_owner_id,
                      a.workspace_id AS audit_workspace_id
               FROM engineering_execution_approvals AS p
               LEFT JOIN engineering_execution_approval_audit AS a
                 ON a.approval_id=p.approval_id
               WHERE p.approval_id=? AND p.owner_id=? AND p.workspace_id=?""",
            (approval_id, owner_id, workspace_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise KeyError("Execution approval audit was not found in this owner/workspace scope")
        if row["audit_row_id"] is not None and (
            row["audit_artifact_data_id"] != row["artifact_data_id"]
            or row["audit_tool_id"] != row["tool_id"]
            or row["audit_owner_id"] != owner_id
            or row["audit_workspace_id"] != workspace_id
            or row["audit_actor_id"] != actor_id
        ):
            conn.rollback()
            raise PermissionError("Execution approval audit scope does not match its approval")
        if row["approved_by"] != actor_id or (
            row["audit_actor_id"] is not None and row["audit_actor_id"] != actor_id
        ):
            conn.rollback()
            raise PermissionError("Execution approval audit belongs to a different actor")
        if row["audit_row_id"] is None:
            if row["consumed_at"] is not None and row["revoked_at"] is None:
                missing_action = "cad_execution_approval_consumed"
            elif row["revoked_at"] is not None and row["consumed_at"] is None:
                missing_action = "cad_execution_approval_revoked"
            elif row["consumed_at"] is None and row["revoked_at"] is None:
                missing_action = "cad_execution_approval_granted"
            else:
                conn.rollback()
                raise PermissionError("Approval has conflicting consumed and revoked lifecycle state")
            conn.execute(
                """INSERT INTO engineering_execution_approval_audit
                   (approval_id, artifact_data_id, tool_id, owner_id, workspace_id,
                    actor_id, event_action, governance_audit_status, audit_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 'local audit row was missing')""",
                (approval_id, row["artifact_data_id"], row["tool_id"], owner_id,
                 workspace_id, actor_id, missing_action),
            )
            row = conn.execute(
                """SELECT p.*, a.actor_id AS audit_actor_id, a.event_action,
                          a.governance_audit_status, a.approval_id AS audit_row_id
                   FROM engineering_execution_approvals AS p
                   JOIN engineering_execution_approval_audit AS a
                     ON a.approval_id=p.approval_id
                   WHERE p.approval_id=? AND p.owner_id=? AND p.workspace_id=?""",
                (approval_id, owner_id, workspace_id),
            ).fetchone()
        if row["governance_audit_status"] == "recorded":
            expected_action = (
                "cad_execution_approval_consumed"
                if row["consumed_at"] is not None and row["revoked_at"] is None
                else "cad_execution_approval_revoked"
                if row["revoked_at"] is not None and row["consumed_at"] is None
                else "cad_execution_approval_granted"
                if row["consumed_at"] is None and row["revoked_at"] is None
                else None
            )
            if row["event_action"] != expected_action:
                conn.rollback()
                raise PermissionError(
                    "Recorded approval audit does not match its lifecycle state"
                )
            result = {
                "approval_id": approval_id,
                "artifact_data_id": row["artifact_data_id"],
                "tool_id": row["tool_id"],
                "event_action": row["event_action"],
                "status": "recorded",
            }
            conn.commit()
            return result
        if row["governance_audit_status"] not in {"pending", "failed"}:
            conn.rollback()
            raise ValueError("Execution approval audit is not pending or failed")
        action = row["event_action"]
        if action == "cad_execution_approval_granted":
            if row["consumed_at"] is not None:
                conn.rollback()
                raise PermissionError("Consumed approval cannot have an unresolved grant audit")
            details = {
                "approval_id": approval_id,
                "tool_id": row["tool_id"],
                "artifact_sha256": row["artifact_sha256"],
                "execution_identity": row["execution_identity"],
            }
            idempotency_key = f"{approval_id}:grant"
        elif action == "cad_execution_approval_consumed":
            if row["consumed_at"] is None or row["revoked_at"] is not None:
                conn.rollback()
                raise PermissionError("Consumed audit does not match the approval lifecycle state")
            details = {
                "approval_id": approval_id,
                "tool_id": row["tool_id"],
                "artifact_sha256": row["artifact_sha256"],
                "execution_identity": row["execution_identity"],
            }
            idempotency_key = f"{approval_id}:consume"
        elif action == "cad_execution_approval_revoked":
            if row["revoked_at"] is None or row["consumed_at"] is not None:
                conn.rollback()
                raise PermissionError("Revoked audit does not match the approval lifecycle state")
            details = {"approval_id": approval_id, "tool_id": row["tool_id"]}
            idempotency_key = f"{approval_id}:revoke"
        else:
            conn.rollback()
            raise ValueError("Unsupported execution approval audit action")
        artifact_data_id = row["artifact_data_id"]
        tool_id = row["tool_id"]
        recover_grant = action == "cad_execution_approval_granted"
        conn.commit()

    # Stable keys make retries safe if a prior event write succeeded but local
    # finalization failed. A recovered grant is always revoked before it can be
    # consumed: the original approval call did not complete successfully.
    record_governance_event(
        artifact_data_id, action, owner_id=owner_id,
        workspace_id=workspace_id, actor_id=actor_id,
        details=details, idempotency_key=idempotency_key,
    )

    if recover_grant:
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                """SELECT consumed_at, revoked_at FROM engineering_execution_approvals
                   WHERE approval_id=? AND owner_id=? AND workspace_id=?""",
                (approval_id, owner_id, workspace_id),
            ).fetchone()
            if current is None or current["consumed_at"] is not None:
                conn.rollback()
                raise PermissionError("Approval lifecycle changed; grant recovery cannot revoke safely")
            if current["revoked_at"] is None:
                revoke_cursor = conn.execute(
                    """UPDATE engineering_execution_approvals
                       SET revoked_at=CURRENT_TIMESTAMP
                       WHERE approval_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
                    (approval_id,),
                )
                if revoke_cursor.rowcount != 1:
                    conn.rollback()
                    raise RuntimeError(
                        "Approval could not be revoked during grant-audit recovery"
                    )
            verified = conn.execute(
                """SELECT consumed_at, revoked_at
                   FROM engineering_execution_approvals
                   WHERE approval_id=? AND owner_id=? AND workspace_id=?""",
                (approval_id, owner_id, workspace_id),
            ).fetchone()
            if (
                verified is None
                or verified["consumed_at"] is not None
                or verified["revoked_at"] is None
            ):
                conn.rollback()
                raise RuntimeError(
                    "Grant-audit recovery could not verify the approval is revoked"
                )
            conn.execute(
                """INSERT INTO engineering_execution_approval_audit
                   (approval_id, artifact_data_id, tool_id, owner_id, workspace_id,
                    actor_id, event_action, governance_audit_status, audit_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL)
                   ON CONFLICT(approval_id) DO UPDATE SET
                     event_action=excluded.event_action,
                     governance_audit_status='pending',
                     audit_error=NULL""",
                (approval_id, artifact_data_id, tool_id, owner_id, workspace_id,
                 actor_id, "cad_execution_approval_revoked"),
            )
            conn.commit()
        action = "cad_execution_approval_revoked"
        details = {"approval_id": approval_id, "tool_id": tool_id}
        idempotency_key = f"{approval_id}:revoke"
        record_governance_event(
            artifact_data_id, action, owner_id=owner_id,
            workspace_id=workspace_id, actor_id=actor_id,
            details=details, idempotency_key=idempotency_key,
        )

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """UPDATE engineering_execution_approval_audit
               SET governance_audit_status='recorded', audit_error=NULL
               WHERE approval_id=? AND owner_id=? AND workspace_id=?
                 AND event_action=? AND governance_audit_status IN ('pending', 'failed')""",
            (approval_id, owner_id, workspace_id, action),
        )
        if cursor.rowcount != 1:
            current = conn.execute(
                """SELECT governance_audit_status, event_action
                   FROM engineering_execution_approval_audit
                   WHERE approval_id=? AND owner_id=? AND workspace_id=?""",
                (approval_id, owner_id, workspace_id),
            ).fetchone()
            if current is None or current["event_action"] != action or current["governance_audit_status"] != "recorded":
                conn.rollback()
                raise RuntimeError("Approval audit changed during recovery; inspect pending audit state")
        conn.commit()
    return {
        "approval_id": approval_id,
        "artifact_data_id": artifact_data_id,
        "tool_id": tool_id,
        "event_action": action,
        "status": "recorded",
    }
