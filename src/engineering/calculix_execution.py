"""Approval-gated, offline Docker execution for governed CalculiX input decks.

Only EVA-generated, validated linear-static, modal-frequency and linear-buckling decks are accepted. The solver runs in a
digest-pinned container with no network, a read-only root filesystem, bounded resources,
and a single writable output mount. This module never starts a physical machine.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

from ..data_governance import (
    authorize_data_action, get_record, record_governance_event,
    record_reconciliation_event, register_import, sha256_file,
)
from . import execution_policy, tool_registry
from .domain_validation import validate_calculix_input


_JOB_ID = re.compile(r"^calculix-[0-9a-f]{32}$")
_HASH = re.compile(r"^[0-9a-f]{64}$")
_NONFINITE_OUTPUT = re.compile(r"(?i)(?<![A-Za-z0-9_])(?:nan|[+-]?inf(?:inity)?)(?![A-Za-z0-9_])")
_MAX_INPUT_BYTES = 256 * 1024 * 1024
_MAX_OUTPUT_BYTES = 2 * 1024 * 1024 * 1024
_MAX_SOLVER_LOG_BYTES = 10 * 1024 * 1024
_IMAGE_INSPECT_TIMEOUT = 15
_CLEANUP_TIMEOUT = 15
_DEFAULT_TIMEOUT = 1800
_MAX_TIMEOUT = 7200
_ALLOWED_OUTPUT_SUFFIXES = {
    ".dat", ".frd", ".sta", ".cvg", ".12d", ".eig", ".mas",
    ".forces", ".rout", ".inp",
}


def _sandbox_root() -> Path:
    configured = Path(os.getenv(
        "EVA_ENGINEERING_SANDBOX_DIR",
        str(Path(__file__).resolve().parents[2] / "data" / "engineering" / "sandbox"),
    )).expanduser()
    if configured.is_symlink():
        raise PermissionError("CalculiX sandbox root must not be a symlink")
    configured.mkdir(parents=True, exist_ok=True)
    root = configured.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("CalculiX sandbox root must be a directory")
    return root


def _governed_deck(deck_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str):
    if actor_id != owner_id:
        raise PermissionError("Only the authenticated data owner may execute a CalculiX deck")
    if not all(isinstance(v, str) and v.strip() for v in
               (deck_data_id, owner_id, workspace_id, actor_id)):
        raise ValueError("Governed deck Data ID and owner/workspace scope are required")
    record = get_record(deck_data_id)
    if record is None:
        raise KeyError("Governed CalculiX input deck was not found")
    if record.get("owner_id") != owner_id or record.get("workspace_id") != workspace_id:
        raise PermissionError("CalculiX deck is outside the requested owner/workspace scope")
    source = record.get("source")
    if source not in {"engineering_generated:calculix_deck", "engineering_generated:calculix_modal_deck", "engineering_generated:calculix_buckling_deck"}:
        raise PermissionError("Only EVA-generated CalculiX input decks may be executed")
    permissions = record.get("permissions")
    execute_principals = permissions.get("execute", []) if isinstance(permissions, dict) else None
    if not isinstance(execute_principals, list) or actor_id not in execute_principals:
        raise PermissionError("Execute permission is required for the governed CalculiX deck")
    path = Path(record["file_path"])
    if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".inp":
        raise PermissionError("CalculiX deck must be a regular, non-symlink .inp file")
    if path.stat().st_size <= 0 or path.stat().st_size > _MAX_INPUT_BYTES:
        raise ValueError("CalculiX input deck is empty or exceeds the 256 MiB limit")
    if sha256_file(path) != record.get("sha256"):
        raise PermissionError("Governed CalculiX deck SHA-256 changed")
    validation = validate_calculix_input(path)
    if not validation.get("ok"):
        raise ValueError("CalculiX input validation failed: " + "; ".join(validation.get("issues", [])))
    return record, path, validation


def _read_modal_requested_modes(deck_path: Path) -> int:
    """Read the requested mode count from a validated EVA modal input deck."""
    in_frequency = False
    try:
        with deck_path.open("r", encoding="ascii", errors="strict") as stream:
            for line in stream:
                stripped = line.strip()
                upper = stripped.upper()
                if upper.startswith("*FREQUENCY"):
                    in_frequency = True
                    continue
                if in_frequency and upper.startswith("*"):
                    break
                if in_frequency and stripped and not stripped.startswith("**"):
                    try:
                        value = int(stripped.split(",", 1)[0].strip())
                    except ValueError as exc:
                        raise ValueError("CalculiX modal deck has an invalid requested mode count") from exc
                    if not 1 <= value <= 50:
                        raise ValueError("CalculiX modal deck requested mode count is outside 1..50")
                    return value
    except (OSError, UnicodeError) as exc:
        raise ValueError("CalculiX modal deck could not be read for its requested mode count") from exc
    raise ValueError("CalculiX modal deck is missing its *FREQUENCY mode count")

def _read_buckling_requested_factors(deck_path: Path) -> int:
    """Read the bounded factor count from an EVA-generated *BUCKLE deck."""
    in_buckle = False
    try:
        with deck_path.open("r", encoding="ascii", errors="strict") as stream:
            for line in stream:
                stripped = line.strip()
                upper = stripped.upper()
                if upper.startswith("*BUCKLE"):
                    in_buckle = True
                    continue
                if in_buckle and upper.startswith("*"):
                    break
                if in_buckle and stripped and not stripped.startswith("**"):
                    try:
                        value = int(stripped.split(",", 1)[0].strip())
                    except ValueError as exc:
                        raise ValueError("CalculiX buckling deck has an invalid requested factor count") from exc
                    if not 1 <= value <= 50:
                        raise ValueError("CalculiX buckling deck factor count is outside 1..50")
                    return value
    except (OSError, UnicodeError) as exc:
        raise ValueError("CalculiX buckling deck could not be read for its requested factor count") from exc
    raise ValueError("CalculiX buckling deck is missing its *BUCKLE factor count")




def stage_calculix_job(
    deck_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str,
) -> dict[str, Any]:
    """Copy a governed .inp deck into an isolated, persistent staging directory."""
    record, source_path, validation = _governed_deck(
        deck_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id
    )
    root = _sandbox_root()
    job_id = "calculix-" + uuid.uuid4().hex
    job_root = Path(tempfile.mkdtemp(prefix=job_id + "-", dir=str(root)))
    try:
        input_dir = job_root / "input"
        output_dir = job_root / "output"
        input_dir.mkdir(mode=0o700)
        output_dir.mkdir(mode=0o700)
        staged_input = input_dir / "model.inp"
        with source_path.open("rb") as src, staged_input.open("xb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        digest = sha256_file(staged_input)
        if digest != record["sha256"]:
            raise PermissionError("Staged CalculiX deck hash does not match its governed source")
        staged_input.chmod(0o400)
        material_id = None
        unit_system = None
        if record.get("source") == "engineering_generated:calculix_deck":
            sidecar = source_path.with_suffix(".json")
            if sidecar.exists() or sidecar.is_symlink():
                if sidecar.is_symlink() or not sidecar.is_file() or sidecar.stat().st_size > 1024 * 1024:
                    raise PermissionError("CalculiX material sidecar is missing, unsafe, or oversized")
                try:
                    sidecar_data = json.loads(sidecar.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise ValueError("CalculiX material sidecar is invalid") from exc
                if (not isinstance(sidecar_data, dict)
                    or sidecar_data.get("deck_data_id") != deck_data_id
                    or sidecar_data.get("sha256") != digest
                    or sidecar_data.get("unit_system") != "mm-N-MPa"
                    or not isinstance(sidecar_data.get("material_id"), str)
                    or not sidecar_data["material_id"].strip()):
                    raise PermissionError("CalculiX material sidecar does not match the governed deck")
                material_id = sidecar_data["material_id"]
                unit_system = sidecar_data["unit_system"]
        manifest = {
            "job_id": job_id,
            "deck_data_id": deck_data_id,
            "owner_id": owner_id,
            "workspace_id": workspace_id,
            "job_directory": str(job_root),
            "input_directory": str(input_dir),
            "output_directory": str(output_dir),
            "input_filename": "model.inp",
            "deck_sha256": digest,
            "material_id": material_id,
            "unit_system": unit_system,
            "node_count": validation.get("node_count"),
            "element_count": validation.get("element_count"),
            "analysis_type": (
                "modal_frequency" if record.get("source") == "engineering_generated:calculix_modal_deck"
                else "linear_buckling" if record.get("source") == "engineering_generated:calculix_buckling_deck"
                else "linear_static"
            ),
            "requested_modes": _read_modal_requested_modes(source_path) if record.get("source") == "engineering_generated:calculix_modal_deck" else None,
            "requested_factors": _read_buckling_requested_factors(source_path) if record.get("source") == "engineering_generated:calculix_buckling_deck" else None,
            "status": "staged_not_executed",
        }
        manifest_path = job_root / "staged_job.json"
        with manifest_path.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(manifest, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        manifest_path.chmod(0o400)
        record_governance_event(
            deck_data_id, "calculix_job_staged",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"job_id": job_id, "deck_sha256": digest},
        )
        return manifest
    except Exception:
        shutil.rmtree(job_root, ignore_errors=True)
        raise


def load_staged_calculix_job(
    job_id: str, *, deck_data_id: str, owner_id: str, workspace_id: str,
) -> dict[str, Any]:
    """Load the server-side manifest; never accept caller-supplied filesystem paths."""
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid CalculiX job ID")
    if not all(isinstance(v, str) and v.strip() for v in
               (deck_data_id, owner_id, workspace_id)):
        raise ValueError("Deck Data ID and owner/workspace scope are required")
    root = _sandbox_root()
    matches = [p for p in root.glob(job_id + "-*") if p.is_dir() and not p.is_symlink()]
    if len(matches) != 1:
        raise KeyError("Staged CalculiX job was not found")
    job_root = matches[0].resolve(strict=True)
    if job_root.parent != root:
        raise PermissionError("Staged CalculiX job is outside the configured sandbox")
    manifest_path = job_root / "staged_job.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Staged CalculiX manifest is missing or unsafe")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Staged CalculiX manifest is invalid") from exc
    expected = {
        "job_id": job_id, "deck_data_id": deck_data_id,
        "owner_id": owner_id, "workspace_id": workspace_id,
        "job_directory": str(job_root),
        "input_directory": str(job_root / "input"),
        "output_directory": str(job_root / "output"),
        "input_filename": "model.inp", "status": "staged_not_executed",
    }
    if not isinstance(manifest, dict) or any(manifest.get(k) != v for k, v in expected.items()):
        raise PermissionError("Staged CalculiX manifest does not match the requested scope")
    if not isinstance(manifest.get("deck_sha256"), str) or not _HASH.fullmatch(manifest["deck_sha256"]):
        raise ValueError("Staged CalculiX deck SHA-256 is invalid")
    return manifest




def _validate_deck_for_execution_permission(
    deck_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str,
) -> tuple[dict[str, Any], Path, str]:
    if actor_id != owner_id:
        raise PermissionError("Only the authenticated data owner may grant CalculiX execute permission")
    record = get_record(deck_data_id)
    if record is None:
        raise KeyError("Governed CalculiX input deck was not found")
    if (
        record.get("source") not in {"engineering_generated:calculix_deck", "engineering_generated:calculix_modal_deck", "engineering_generated:calculix_buckling_deck"}
        or record.get("owner_id") != owner_id
        or record.get("workspace_id") != workspace_id
    ):
        raise PermissionError("CalculiX deck is outside the requested owner/workspace scope")
    path = Path(record.get("file_path", ""))
    if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".inp":
        raise PermissionError("CalculiX deck must be a regular non-symlink .inp file")
    digest = sha256_file(path)
    if digest != record.get("sha256"):
        raise PermissionError("Governed CalculiX deck SHA-256 changed")
    permissions = record.get("permissions")
    if not isinstance(permissions, dict):
        raise ValueError("Governed CalculiX deck permissions are invalid")
    execute_principals = permissions.get("execute", [])
    if not isinstance(execute_principals, list):
        raise ValueError("Governed CalculiX deck execute permissions are invalid")
    if actor_id in execute_principals:
        raise ValueError("CalculiX deck already has execute permission")
    canonical = json.dumps(permissions, sort_keys=True, separators=(",", ":"), allow_nan=False)
    permissions_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return record, path, permissions_sha


def approve_calculix_execution_permission(
    deck_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str,
    approved: bool,
) -> dict[str, str]:
    """Create a one-use approval to grant execute permission to a prepared deck."""
    if approved is not True:
        raise PermissionError("Separate explicit approval is required to grant CalculiX execute permission")
    record, _, permissions_sha = _validate_deck_for_execution_permission(
        deck_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
    )
    approval_id = "EVA-CALCULIX-PERM-" + uuid.uuid4().hex.upper()
    with execution_policy._connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS calculix_execute_permission_approvals (
            approval_id TEXT PRIMARY KEY, deck_data_id TEXT NOT NULL,
            deck_sha256 TEXT NOT NULL, permissions_sha256 TEXT NOT NULL,
            owner_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
            approved_by TEXT NOT NULL, consumed_at TEXT, revoked_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute(
            """INSERT INTO calculix_execute_permission_approvals
               (approval_id, deck_data_id, deck_sha256, permissions_sha256,
                owner_id, workspace_id, approved_by)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (approval_id, deck_data_id, record["sha256"], permissions_sha,
             owner_id, workspace_id, actor_id),
        )
        conn.commit()
    record_governance_event(
        deck_data_id, "calculix_execute_permission_approval_granted",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "deck_sha256": record["sha256"],
                 "permissions_sha256": permissions_sha},
    )
    return {
        "approval_id": approval_id, "deck_data_id": deck_data_id,
        "deck_sha256": record["sha256"], "status": "approved_once",
    }


def grant_approved_calculix_execution_permission(
    approval_id: str, deck_data_id: str, *,
    owner_id: str, workspace_id: str, actor_id: str,
) -> dict[str, Any]:
    """Consume a one-use permission approval, then grant execute to the owner only."""
    from ..data_governance import set_permissions

    record, _, permissions_sha = _validate_deck_for_execution_permission(
        deck_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
    )
    with execution_policy._connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS calculix_execute_permission_approvals (
            approval_id TEXT PRIMARY KEY, deck_data_id TEXT NOT NULL,
            deck_sha256 TEXT NOT NULL, permissions_sha256 TEXT NOT NULL,
            owner_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
            approved_by TEXT NOT NULL, consumed_at TEXT, revoked_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM calculix_execute_permission_approvals WHERE approval_id=?",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise PermissionError("CalculiX execute-permission approval was not found")
        if row["revoked_at"] is not None or row["consumed_at"] is not None:
            raise PermissionError("CalculiX execute-permission approval is revoked or already consumed")
        if (
            row["deck_data_id"] != deck_data_id or row["deck_sha256"] != record["sha256"]
            or row["permissions_sha256"] != permissions_sha
            or row["owner_id"] != owner_id or row["workspace_id"] != workspace_id
            or row["approved_by"] != actor_id
        ):
            raise PermissionError("CalculiX execute-permission approval scope or deck identity differs")
        changed = conn.execute(
            """UPDATE calculix_execute_permission_approvals SET consumed_at=CURRENT_TIMESTAMP
               WHERE approval_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
            (approval_id,),
        ).rowcount
        if changed != 1:
            raise PermissionError("CalculiX execute-permission approval was concurrently consumed")
        conn.commit()

    permissions = dict(record["permissions"])
    permissions["execute"] = [owner_id]
    updated = set_permissions(deck_data_id, permissions, actor_id=actor_id)
    if not authorize_data_action(
        deck_data_id, actor_id=actor_id, workspace_id=workspace_id, action="execute"
    ):
        raise PermissionError("Execute permission grant could not be verified")
    record_governance_event(
        deck_data_id, "calculix_execute_permission_granted",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "deck_sha256": record["sha256"],
                 "execute_granted_to": owner_id},
    )
    return {
        "deck_data_id": deck_data_id, "deck_sha256": record["sha256"],
        "permissions": updated.get("permissions", permissions),
        "execute_permission_granted": True,
        "solver_execution_performed": False,
    }


def build_calculix_execution_identity(staged_job: dict[str, Any], image_digest: str) -> str:
    required = ("job_id", "deck_data_id", "deck_sha256", "owner_id", "workspace_id")
    if not isinstance(staged_job, dict) or any(
        not isinstance(staged_job.get(k), str) or not staged_job[k].strip() for k in required
    ):
        raise ValueError("A complete staged CalculiX manifest is required")
    if not execution_policy._is_immutable_image_ref(image_digest):
        raise ValueError("CalculiX image must use an immutable sha256 identity")
    if not _HASH.fullmatch(staged_job["deck_sha256"]):
        raise ValueError("CalculiX deck SHA-256 is invalid")
    canonical = json.dumps({
        "schema": "eva-calculix-docker-v2",
        "analysis_type": staged_job.get("analysis_type", "linear_static"),
        "image": image_digest,
        "job_id": staged_job["job_id"],
        "deck_data_id": staged_job["deck_data_id"],
        "deck_sha256": staged_job["deck_sha256"],
        "owner_id": staged_job["owner_id"],
        "workspace_id": staged_job["workspace_id"],
        "material_id": staged_job.get("material_id"),
        "unit_system": staged_job.get("unit_system"),
    }, sort_keys=True, separators=(",", ":"))
    return "eva-calculix-v1:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_calculix_sandbox_argv(
    *, docker_executable: str, image_digest: str,
    output_directory: str | os.PathLike[str], job_id: str,
) -> list[str]:
    if not execution_policy._is_immutable_image_ref(image_digest):
        raise ValueError("CalculiX sandbox image must use an immutable sha256 identity")
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid CalculiX job ID")
    executable_path = Path(docker_executable).expanduser()
    if executable_path.is_symlink() or not executable_path.is_file():
        raise PermissionError("Validated Docker executable must be a regular non-symlink file")
    executable = executable_path.resolve(strict=True)
    output = Path(output_directory).expanduser()
    if output.is_symlink():
        raise ValueError("CalculiX output directory must not be a symlink")
    output = output.resolve(strict=True)
    if not output.is_dir():
        raise ValueError("CalculiX output mount must be an existing directory")
    if any("," in str(p) or any(ord(ch) < 32 for ch in str(p)) for p in (output,)):
        raise ValueError("CalculiX output mount path contains unsupported characters")
    return [
        str(executable), "run", "--rm", "--pull=never",
        "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=128",
        "--memory=4g", "--cpus=2", "--user=1000:1000",
        "--tmpfs=/tmp:rw,noexec,nosuid,size=128m",
        "--workdir=/output",
        "--mount", f"type=bind,src={output},dst=/output",
        image_digest, "ccx", "-i", "model",
    ]


def _verify_local_image(docker: Path, image_digest: str) -> None:
    if not execution_policy._is_immutable_image_ref(image_digest):
        raise ValueError("CalculiX image must use an immutable sha256 identity")
    if execution_policy._IMAGE_ID.fullmatch(image_digest):
        fmt, expected = "{{.Id}}", image_digest
        kind = "Image ID"
    else:
        fmt, expected = "{{json .RepoDigests}}", image_digest
        kind = "RepoDigest"
    inspected = subprocess.run(
        [str(docker), "image", "inspect", image_digest, "--format", fmt],
        shell=False, check=False, capture_output=True, text=True,
        timeout=_IMAGE_INSPECT_TIMEOUT,
    )
    if inspected.returncode != 0:
        raise RuntimeError("Pinned CalculiX image is not available locally; image pulls are disabled")
    if kind == "Image ID":
        if inspected.stdout.strip() != expected:
            raise PermissionError("Local Docker image ID differs from the approved CalculiX image")
    else:
        try:
            digests = json.loads(inspected.stdout)
        except (TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Docker returned an invalid CalculiX image identity response") from exc
        if not isinstance(digests, list) or expected not in digests:
            raise PermissionError("Local Docker RepoDigest differs from the approved CalculiX image")


def _parse_calculix_frd_displacements(frd_path: Path) -> dict[str, Any]:
    """Parse the final ASCII FRD DISP block using CalculiX fixed-width records."""
    components: list[str] = []
    displacements: dict[int, tuple[float, float, float]] = {}
    active = False
    block_closed = False
    try:
        with frd_path.open("r", encoding="ascii", errors="strict") as stream:
            for line in stream:
                if len(line) > 1024 * 1024:
                    raise ValueError("CalculiX .frd result contains an oversized record")
                record = line[1:3] if len(line) >= 3 else ""
                if record == "-4":
                    active = line[5:13].strip().upper() == "DISP"
                    if active:
                        components = []
                        displacements = {}
                        block_closed = False
                elif active and record == "-5":
                    components.append(line[5:13].strip().upper())
                elif active and record == "-1":
                    if len(line) < 49:
                        raise ValueError("CalculiX DISP record is truncated")
                    try:
                        node_id = int(line[3:13].strip())
                        values = tuple(
                            float(line[offset:offset + 12].replace("D", "E"))
                            for offset in (13, 25, 37)
                        )
                    except (TypeError, ValueError) as exc:
                        raise ValueError("CalculiX DISP record contains invalid fixed-width values") from exc
                    if node_id <= 0 or node_id in displacements:
                        raise ValueError("CalculiX DISP block contains an invalid or duplicate node ID")
                    if not all(math.isfinite(value) for value in values):
                        raise ValueError("CalculiX DISP block contains non-finite displacement values")
                    displacements[node_id] = values
                elif active and record == "-3":
                    block_closed = True
                    active = False
    except (OSError, UnicodeError) as exc:
        raise ValueError("CalculiX .frd displacement results could not be read") from exc

    if not block_closed or components[:3] != ["D1", "D2", "D3"] or not displacements:
        raise ValueError("CalculiX .frd result is missing a complete nodal DISP block")
    magnitudes = {
        node_id: math.sqrt(values[0] ** 2 + values[1] ** 2 + values[2] ** 2)
        for node_id, values in displacements.items()
    }
    max_node = max(magnitudes, key=magnitudes.get)
    return {
        "status": "parsed",
        "node_count": len(displacements),
        "components": components[:3],
        "maximum_displacement_magnitude": magnitudes[max_node],
        "maximum_displacement_node_id": max_node,
        "unit": "consistent_with_input_deck",
    }


def _parse_calculix_frd_stresses(frd_path: Path) -> dict[str, Any]:
    """Parse the final averaged nodal STRESS block and calculate von Mises stress."""
    expected_components = ["SXX", "SYY", "SZZ", "SXY", "SYZ", "SZX"]
    components: list[str] = []
    stresses: dict[int, tuple[float, float, float, float, float, float]] = {}
    active = False
    block_closed = False
    try:
        with frd_path.open("r", encoding="ascii", errors="strict") as stream:
            for line in stream:
                if len(line) > 1024 * 1024:
                    raise ValueError("CalculiX .frd result contains an oversized record")
                record = line[1:3] if len(line) >= 3 else ""
                if record == "-4":
                    active = line[5:13].strip().upper() == "STRESS"
                    if active:
                        components = []
                        stresses = {}
                        block_closed = False
                elif active and record == "-5":
                    components.append(line[5:13].strip().upper())
                elif active and record == "-1":
                    if len(line) < 85:
                        raise ValueError("CalculiX STRESS record is truncated")
                    try:
                        node_id = int(line[3:13].strip())
                        values = tuple(
                            float(line[offset:offset + 12].replace("D", "E"))
                            for offset in (13, 25, 37, 49, 61, 73)
                        )
                    except (TypeError, ValueError) as exc:
                        raise ValueError("CalculiX STRESS record contains invalid fixed-width values") from exc
                    if node_id <= 0 or node_id in stresses:
                        raise ValueError("CalculiX STRESS block contains an invalid or duplicate node ID")
                    if not all(math.isfinite(value) for value in values):
                        raise ValueError("CalculiX STRESS block contains non-finite stress values")
                    stresses[node_id] = values
                elif active and record == "-3":
                    block_closed = True
                    active = False
    except (OSError, UnicodeError) as exc:
        raise ValueError("CalculiX .frd stress results could not be read") from exc

    if not block_closed or components[:6] != expected_components or not stresses:
        raise ValueError("CalculiX .frd result is missing a complete nodal STRESS block")
    mises = {
        node_id: math.sqrt(
            0.5 * (
                (v[0] - v[1]) ** 2
                + (v[1] - v[2]) ** 2
                + (v[2] - v[0]) ** 2
            )
            + 3.0 * (v[3] ** 2 + v[4] ** 2 + v[5] ** 2)
        )
        for node_id, v in stresses.items()
    }
    max_node = max(mises, key=mises.get)
    return {
        "status": "parsed",
        "node_count": len(stresses),
        "components": expected_components,
        "maximum_von_mises_stress": mises[max_node],
        "maximum_von_mises_node_id": max_node,
        "stress_tensor_components_at_maximum": list(stresses[max_node]),
        "unit": "consistent_with_input_deck",
        "stress_basis": "averaged_nodal",
    }


def _parse_calculix_dat_force_balance(dat_path: Path, *, set_name: str = "NALL") -> dict[str, Any]:
    """Check global equilibrium from CalculiX nodal RF output for one complete set."""
    header = re.compile(
        rf"^\s*forces \(fx,fy,fz\) for set {re.escape(set_name)} and time\b",
        re.IGNORECASE,
    )
    blocks = []
    current = None
    try:
        with dat_path.open("r", encoding="ascii", errors="strict") as stream:
            for line in stream:
                if len(line) > 1024 * 1024:
                    raise ValueError("CalculiX .dat force output contains an oversized record")
                if header.search(line):
                    if current:
                        blocks.append(current)
                    current = []
                    continue
                if current is None:
                    continue
                fields = line.split()
                if not fields:
                    # CalculiX .dat force blocks may contain a blank line between
                    # the header and the first nodal row. Ignore leading blanks;
                    # close a block only after at least one row was collected.
                    if current:
                        blocks.append(current)
                        current = None
                    continue
                if len(fields) != 4:
                    if current:
                        blocks.append(current)
                    current = None
                    continue
                try:
                    node_id = int(fields[0])
                    vector = tuple(float(value.replace("D", "E")) for value in fields[1:])
                except ValueError:
                    if current:
                        blocks.append(current)
                    current = None
                    continue
                if node_id <= 0 or any(row[0] == node_id for row in current):
                    raise ValueError("CalculiX force output contains an invalid or duplicate node ID")
                if not all(math.isfinite(value) for value in vector):
                    raise ValueError("CalculiX force output contains non-finite values")
                current.append((node_id, vector))
            if current:
                blocks.append(current)
    except (OSError, UnicodeError) as exc:
        raise ValueError("CalculiX .dat force results could not be read") from exc
    if not blocks or not blocks[-1]:
        raise ValueError(f"CalculiX .dat result is missing nodal RF output for set {set_name}")
    rows = blocks[-1]
    resultant = tuple(sum(row[1][axis] for row in rows) for axis in range(3))
    residual = math.sqrt(sum(value * value for value in resultant))
    scale = sum(math.sqrt(sum(value * value for value in row[1])) for row in rows)
    relative = residual / scale if scale > 0 else 0.0
    tolerance = 1e-4
    return {
        "status": "balanced" if relative <= tolerance else "unbalanced",
        "set_name": set_name,
        "node_count": len(rows),
        "resultant_force": list(resultant),
        "resultant_magnitude": residual,
        "relative_residual": relative,
        "relative_tolerance": tolerance,
        "unit": "consistent_with_input_deck",
        "force_semantics": "RF_external_forces_reactions_plus_applied_nodal_loads",
    }


def _validate_calculix_outputs(
    output_dir: Path, expected_input_sha256: str, *, analysis_type: str = "linear_static",
    requested_modes: int = 1, requested_factors: int = 1,
    material_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if output_dir.is_symlink() or not output_dir.is_dir():
        raise ValueError("CalculiX output directory is missing or unsafe")
    entries = list(output_dir.iterdir())
    if not entries:
        raise ValueError("CalculiX produced no output files")
    input_path = output_dir / "model.inp"
    if input_path.is_symlink() or not input_path.is_file():
        raise PermissionError("CalculiX output directory is missing its staged input deck")
    if sha256_file(input_path) != expected_input_sha256:
        raise PermissionError("CalculiX modified its read-only input deck")
    artifacts = []
    total_bytes = 0
    for path in entries:
        if path.is_symlink() or not path.is_file():
            raise PermissionError("CalculiX produced a non-regular or symlink output")
        if path.name == "model.inp":
            continue
        is_spooles_log = path.name == "spooles.out"
        if not is_spooles_log and (
            path.stem != "model" or path.suffix.lower() not in _ALLOWED_OUTPUT_SUFFIXES - {".inp"}
        ):
            raise ValueError("CalculiX produced an unexpected output file: " + path.name)
        size = path.stat().st_size
        suffix = path.suffix.lower()
        if size == 0 and (is_spooles_log or suffix not in {".dat", ".frd", ".sta"}):
            # CalculiX may emit empty optional sidecar files (for example .12d).
            # They carry no result data and are deliberately not registered.
            continue
        if size <= 0 or size > _MAX_OUTPUT_BYTES:
            raise ValueError("CalculiX output is empty or exceeds the 2 GiB per-file limit: " + path.name)
        total_bytes += size
        if total_bytes > _MAX_OUTPUT_BYTES:
            raise ValueError("CalculiX outputs exceed the 2 GiB total limit")
        if is_spooles_log:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        if len(line) > 1024 * 1024:
                            raise ValueError("CalculiX SPOOLES log contains an oversized line")
                        if re.search(r"\b(?:error|fatal)\b", line, re.IGNORECASE):
                            raise ValueError("CalculiX SPOOLES log contains a fatal solver error")
                        if _NONFINITE_OUTPUT.search(line):
                            raise ValueError("CalculiX SPOOLES log contains non-finite numerical values")
            except OSError as exc:
                raise ValueError("CalculiX SPOOLES log could not be read") from exc
        artifacts.append({
            "name": path.name, "path": str(path.resolve(strict=True)),
            "size_bytes": size, "sha256": sha256_file(path),
        })
    by_suffix = {Path(a["name"]).suffix.lower(): a for a in artifacts}
    if analysis_type == "linear_buckling":
        if not {".dat", ".frd"}.issubset(by_suffix):
            raise ValueError("CalculiX buckling analysis must produce non-empty .dat and .frd files")
        dat_path = output_dir / "model.dat"
        frd_path = output_dir / "model.frd"
        try:
            with dat_path.open("r", encoding="ascii", errors="strict") as stream:
                for line in stream:
                    if len(line) > 1024 * 1024 or _NONFINITE_OUTPUT.search(line):
                        raise ValueError("CalculiX buckling .dat contains oversized or non-finite output")
                    if re.search(r"\*+\s*(?:error|fatal)", line, re.IGNORECASE):
                        raise ValueError("CalculiX buckling .dat contains a fatal solver error")
            with frd_path.open("r", encoding="ascii", errors="strict") as stream:
                if not stream.readline(1024).lstrip().startswith("1C"):
                    raise ValueError("CalculiX buckling .frd result has an invalid header")
                for line in stream:
                    if len(line) > 1024 * 1024 or _NONFINITE_OUTPUT.search(line):
                        raise ValueError("CalculiX buckling .frd contains oversized or non-finite output")
            from .calculix_buckling_analysis import (
                parse_calculix_buckling_factors,
                validate_calculix_buckling_results,
            )
            factor_summary = parse_calculix_buckling_factors(
                dat_path, requested_factors=requested_factors,
            )
            validation_summary = validate_calculix_buckling_results(
                factor_summary,
                expected_mode_count=requested_factors,
            )
            if validation_summary["status"] != "validated_screening":
                raise ValueError(
                    "CalculiX buckling results failed engineering screening: "
                    + ", ".join(validation_summary["issues"])
                )
            return {
                "status": "validated", "artifact_count": len(artifacts),
                "total_size_bytes": total_bytes,
                "result_summary": {
                    "buckling_factors": factor_summary,
                    "buckling_validation": validation_summary,
                    "engineering_result_validation": "screening_not_certified",
                },
                "artifacts": artifacts,
            }
        except OSError as exc:
            raise ValueError("CalculiX buckling result files could not be read") from exc
    if analysis_type == "modal_frequency":
        # CalculiX documents .dat and .frd for frequency results and .eig
        # when STORAGE=YES; a .sta file is not a required modal deliverable.
        if not {".dat", ".frd", ".eig"}.issubset(by_suffix):
            raise ValueError("CalculiX modal analysis must produce non-empty .dat, .frd and .eig files")
        dat_path = output_dir / "model.dat"
        frd_path = output_dir / "model.frd"
        try:
            with dat_path.open("r", encoding="ascii", errors="replace") as stream:
                for line in stream:
                    if len(line) > 1024 * 1024 or _NONFINITE_OUTPUT.search(line):
                        raise ValueError("CalculiX modal .dat contains oversized or non-finite output")
                    if re.search(r"\*+\s*(?:error|fatal)", line, re.IGNORECASE):
                        raise ValueError("CalculiX modal .dat contains a fatal solver error")
            with frd_path.open("r", encoding="ascii", errors="strict") as stream:
                if not stream.readline(1024).lstrip().startswith("1C"):
                    raise ValueError("CalculiX modal .frd result has an invalid header")
                for line in stream:
                    if len(line) > 1024 * 1024 or _NONFINITE_OUTPUT.search(line):
                        raise ValueError("CalculiX modal .frd contains oversized or non-finite output")
            from .calculix_modal_analysis import (
                parse_calculix_modal_frequencies, parse_calculix_modal_shapes,
            )
            frequency_summary = parse_calculix_modal_frequencies(
                dat_path, requested_modes=requested_modes,
            )
            shape_summary = parse_calculix_modal_shapes(
                frd_path, requested_modes=frequency_summary["mode_count"],
            )
            if shape_summary["mode_count"] != frequency_summary["mode_count"]:
                raise ValueError("CalculiX modal .dat frequency count differs from .frd mode-shape count")
            return {
                "status": "validated", "artifact_count": len(artifacts),
                "total_size_bytes": total_bytes,
                "result_summary": {
                    "frequencies": frequency_summary,
                    "mode_shapes": shape_summary,
                    "engineering_result_validation": "parsed_not_certified",
                },
                "artifacts": artifacts,
            }
        except OSError as exc:
            raise ValueError("CalculiX modal result files could not be read") from exc
    if analysis_type != "linear_static":
        raise ValueError("Unsupported CalculiX analysis type")
    if not {".dat", ".frd", ".sta"}.issubset(by_suffix):
        raise ValueError("CalculiX must produce non-empty .dat, .frd and .sta result files")
    dat_path = output_dir / "model.dat"
    try:
        with dat_path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if len(line) > 1024 * 1024:
                    raise ValueError("CalculiX .dat result contains an oversized line")
                if re.search(r"\*+\s*(?:error|fatal)", line, re.IGNORECASE):
                    raise ValueError("CalculiX .dat result contains a fatal solver error")
                if _NONFINITE_OUTPUT.search(line):
                    raise ValueError("CalculiX .dat result contains non-finite numerical values")
    except OSError as exc:
        raise ValueError("CalculiX .dat result could not be read") from exc
    frd_path = output_dir / "model.frd"
    try:
        with frd_path.open("r", encoding="ascii", errors="replace") as stream:
            frd_head = stream.readline(1024).lstrip()
            if not frd_head.startswith("1C"):
                raise ValueError("CalculiX .frd result has an invalid header")
            for line in stream:
                if len(line) > 1024 * 1024:
                    raise ValueError("CalculiX .frd result contains an oversized record")
                if _NONFINITE_OUTPUT.search(line):
                    raise ValueError("CalculiX .frd result contains non-finite numerical values")
        displacement_summary = _parse_calculix_frd_displacements(frd_path)
        stress_summary = _parse_calculix_frd_stresses(frd_path)
        from .calculix_stress_validation import validate_calculix_stress_results
        stress_validation_summary = validate_calculix_stress_results(
            stress_summary,
        )
        material_safety_summary = None
        material_allowable_stress_summary = None
        if material_record is not None:
            from .calculix_material_safety import (
                assess_calculix_allowable_stress,
                assess_calculix_material_safety_factor,
            )
            material_safety_summary = assess_calculix_material_safety_factor(
                stress_summary, material_record,
            )
            material_allowable_stress_summary = assess_calculix_allowable_stress(
                stress_summary, material_record,
            )
        force_balance_summary = _parse_calculix_dat_force_balance(dat_path)
        if force_balance_summary["status"] != "balanced":
            raise ValueError("CalculiX nodal force resultant exceeds the global equilibrium tolerance")
        sta_path = output_dir / "model.sta"
        with sta_path.open("r", encoding="ascii", errors="replace") as stream:
            sta_head = stream.read(4096).upper()
            if "STEP" not in sta_head or not re.search(r"\bINC\b", sta_head):
                raise ValueError("CalculiX .sta result has an invalid status header")
            stream.seek(0)
            for line in stream:
                if _NONFINITE_OUTPUT.search(line):
                    raise ValueError("CalculiX .sta result contains non-finite numerical values")
    except OSError as exc:
        raise ValueError("CalculiX result files could not be read") from exc
    return {
        "status": "validated",
        "artifact_count": len(artifacts),
        "total_size_bytes": total_bytes,
        "result_summary": {
            "displacement": displacement_summary,
            "stress": stress_summary,
            "stress_validation": stress_validation_summary,
            "material_safety": material_safety_summary,
            "material_allowable_stress": material_allowable_stress_summary,
            "force_balance": force_balance_summary,
            "engineering_result_validation": "screening_not_certified",
        },
        "artifacts": artifacts,
    }


def _validate_calculix_solver_log(log_path: Path, *, return_code: int = 0) -> dict[str, Any]:
    """Validate solver termination and expose non-fatal diagnostics."""
    if log_path.is_symlink() or not log_path.is_file():
        raise PermissionError("CalculiX solver log must be a regular non-symlink file")
    size = log_path.stat().st_size
    if size <= 0 or size > _MAX_SOLVER_LOG_BYTES:
        raise ValueError("CalculiX solver log is empty or exceeds the 10 MiB limit")
    if isinstance(return_code, bool) or not isinstance(return_code, int) or return_code != 0:
        raise ValueError("CalculiX solver process did not exit successfully")
    content = log_path.read_text(encoding="utf-8", errors="replace")
    folded = content.casefold()
    if "job finished" not in folded:
        raise ValueError("CalculiX stdout does not contain the successful Job finished marker")
    if re.search(r"\*+\s*(?:error|fatal)|\b(?:fatal error|solver error)\b", content, re.IGNORECASE):
        raise ValueError("CalculiX stdout contains a fatal solver error")
    incomplete_markers = (
        "analysis has not been completed", "analysis was not completed",
        "too many increments", "no convergence", "nonconvergence", "failed to converge",
    )
    if any(marker in folded for marker in incomplete_markers):
        raise ValueError("CalculiX solver log reports an incomplete or unconverged analysis")
    if _NONFINITE_OUTPUT.search(content):
        raise ValueError("CalculiX stdout contains non-finite numerical values")
    warning_lines = [
        line.strip()[:500] for line in content.splitlines()
        if re.search(r"\bwarning\b", line, re.IGNORECASE)
    ]
    return {
        "name": "solver.log", "path": str(log_path.resolve(strict=True)),
        "size_bytes": size, "sha256": sha256_file(log_path),
        "completion_marker": "Job finished",
        "process_return_code": return_code,
        "solver_status": "completed_with_warnings" if warning_lines else "completed",
        "warning_count": len(warning_lines),
        "warnings": warning_lines[:50],
        "warnings_truncated": len(warning_lines) > 50,
        "convergence_claim": "not_established_by_stdout",
    }


def _stop_calculix_container(
    process: subprocess.Popen, docker: Path, cid_file: Path, reason: str,
) -> None:
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    # Close the parent-side pipe after killing the container process. This
    # releases a stdout reader that may otherwise remain blocked during cleanup.
    stream = getattr(process, "stdout", None)
    if stream is not None:
        try:
            stream.close()
        except (OSError, ValueError):
            pass
    if cid_file.is_symlink() or not cid_file.is_file():
        raise RuntimeError(f"CalculiX {reason}; container ID unavailable for cleanup")
    container_id = cid_file.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise RuntimeError(f"CalculiX {reason}; Docker returned an invalid container ID")
    try:
        cleanup = subprocess.run(
            [str(docker), "rm", "--force", container_id],
            shell=False, check=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=_CLEANUP_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"CalculiX {reason}; container cleanup failed") from exc
    if cleanup.returncode != 0:
        raise RuntimeError(f"CalculiX {reason}; container cleanup failed")


def run_calculix_job(
    staged_job: dict[str, Any], *, image_digest: str, approval_id: str,
    deck_data_id: str, owner_id: str, workspace_id: str, actor_id: str,
    timeout_seconds: int = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool) or not 1 <= timeout_seconds <= _MAX_TIMEOUT:
        raise ValueError("CalculiX timeout must be between 1 and 7200 seconds")
    expected_scope = {
        "deck_data_id": deck_data_id, "owner_id": owner_id, "workspace_id": workspace_id,
    }
    if any(staged_job.get(k) != v for k, v in expected_scope.items()):
        raise PermissionError("Staged CalculiX job does not match the approved deck scope")
    record, source_path, validation = _governed_deck(
        deck_data_id, owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id
    )
    if staged_job.get("deck_sha256") != record["sha256"]:
        raise PermissionError("Governed CalculiX deck changed after staging")
    root = _sandbox_root()
    job_root = Path(staged_job["job_directory"])
    input_dir = Path(staged_job["input_directory"])
    output_dir = Path(staged_job["output_directory"])
    if any(p.is_symlink() for p in (job_root, input_dir, output_dir)):
        raise PermissionError("CalculiX staging directories cannot be symlinks")
    job_root, input_dir, output_dir = (
        p.resolve(strict=True) for p in (job_root, input_dir, output_dir)
    )
    if (
        job_root.parent != root or not job_root.name.startswith(staged_job["job_id"] + "-")
        or input_dir.parent != job_root or output_dir.parent != job_root
        or input_dir == output_dir
    ):
        raise PermissionError("CalculiX staging directories do not match the configured sandbox")
    persisted_manifest = job_root / "staged_job.json"
    if persisted_manifest.is_symlink() or not persisted_manifest.is_file():
        raise PermissionError("Persisted CalculiX staging manifest is missing or unsafe")
    try:
        persisted = json.loads(persisted_manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PermissionError("Persisted CalculiX staging manifest is invalid") from exc
    if persisted != staged_job:
        raise PermissionError("Caller-supplied CalculiX manifest differs from the server-persisted manifest")
    material_record = None
    if staged_job.get("material_id") is not None:
        if staged_job.get("analysis_type", "linear_static") != "linear_static" or staged_job.get("unit_system") != "mm-N-MPa":
            raise PermissionError("Material safety assessment requires an mm-N-MPa linear-static deck")
        from .materials import resolve_material_for_analysis
        material_record = resolve_material_for_analysis(
            staged_job["material_id"], owner_id=owner_id, workspace_id=workspace_id,
        )
    staged_input = input_dir / "model.inp"
    if staged_input.is_symlink() or not staged_input.is_file() or sha256_file(staged_input) != record["sha256"]:
        raise PermissionError("Staged CalculiX input changed after staging")
    if list(output_dir.iterdir()):
        raise ValueError("CalculiX output directory must be empty before execution")
    cid_file = job_root / "container.cid"
    if cid_file.exists() or cid_file.is_symlink():
        raise ValueError("CalculiX Docker container ID file already exists")

    docker_tool = tool_registry.resolve_tool("docker")
    docker = Path(docker_tool["executable_path"])
    if docker.is_symlink() or not docker.is_file():
        raise PermissionError("Validated Docker executable is no longer a regular file")
    docker = docker.resolve(strict=True)
    _verify_local_image(docker, image_digest)
    refreshed_tool = tool_registry.resolve_tool("docker")
    if Path(refreshed_tool["executable_path"]).resolve(strict=True) != docker:
        raise PermissionError("Validated Docker executable changed during preflight")
    argv = build_calculix_sandbox_argv(
        docker_executable=str(docker), image_digest=image_digest,
        output_directory=output_dir, job_id=staged_job["job_id"],
    )
    argv[3:3] = ["--cidfile=" + str(cid_file), "--label=eva.calculix.job=" + staged_job["job_id"]]
    identity = build_calculix_execution_identity(staged_job, image_digest)
    consume = execution_policy.consume_execution_approval
    consume(
        approval_id, deck_data_id, tool_id="calculix",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        execution_identity=identity,
    )
    registered = []
    try:
        record_governance_event(
            deck_data_id, "calculix_execution_started",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"job_id": staged_job["job_id"], "image_digest": image_digest,
                     "timeout_seconds": timeout_seconds, "deck_sha256": record["sha256"]},
        )
        output_input = output_dir / "model.inp"
        with staged_input.open("rb") as src, output_input.open("xb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        if sha256_file(output_input) != record["sha256"]:
            raise PermissionError("Container input copy does not match the governed CalculiX deck")
        output_input.chmod(0o444)
        # The isolated container runs as UID/GID 1000. The job root remains
        # owner-only, so temporarily make only this bind-mounted child writable.
        output_dir.chmod(0o777)
        log_path = job_root / "solver.log"
        if log_path.exists() or log_path.is_symlink():
            raise ValueError("CalculiX solver log path already exists")
        with log_path.open("xb") as log_handle:
            process = subprocess.Popen(
                argv, shell=False, cwd=str(job_root), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            log_limit_hit = threading.Event()
            stream_errors: list[BaseException] = []

            def pump_solver_output():
                written = 0
                try:
                    while True:
                        chunk = process.stdout.read(64 * 1024)
                        if not chunk:
                            break
                        remaining = _MAX_SOLVER_LOG_BYTES - written
                        if len(chunk) > remaining:
                            if remaining > 0:
                                log_handle.write(chunk[:remaining])
                            log_limit_hit.set()
                            try:
                                process.kill()
                            except OSError:
                                pass
                            break
                        log_handle.write(chunk)
                        written += len(chunk)
                    log_handle.flush()
                except BaseException as exc:
                    stream_errors.append(exc)
                finally:
                    try:
                        process.stdout.close()
                    except OSError:
                        pass

            stream_thread = threading.Thread(target=pump_solver_output, daemon=True)
            stream_thread.start()
            try:
                return_code = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                _stop_calculix_container(process, docker, cid_file, "timed out")
                stream_thread.join(timeout=5)
                if stream_thread.is_alive():
                    raise RuntimeError(
                        "CalculiX solver log capture did not stop after timeout cleanup"
                    ) from exc
                raise TimeoutError(f"CalculiX execution exceeded {timeout_seconds} seconds") from exc
            stream_thread.join(timeout=5)
            if stream_thread.is_alive():
                _stop_calculix_container(process, docker, cid_file, "solver log capture did not finish")
                stream_thread.join(timeout=5)
                if stream_thread.is_alive():
                    raise RuntimeError("CalculiX solver log capture did not stop after container cleanup")
                raise RuntimeError("CalculiX solver log capture did not finish")
            if log_limit_hit.is_set():
                _stop_calculix_container(process, docker, cid_file, "solver log exceeded its size limit")
                raise ValueError("CalculiX solver log exceeded the 10 MiB limit")
            if stream_errors:
                _stop_calculix_container(
                    process, docker, cid_file, "solver output capture failed"
                )
                raise RuntimeError("CalculiX solver output capture failed") from stream_errors[0]
        output_dir.chmod(0o700)
        if return_code != 0:
            raise RuntimeError(f"CalculiX Docker runner exited with code {return_code}")
        solver_log = _validate_calculix_solver_log(log_path, return_code=return_code)
        validated = _validate_calculix_outputs(
            output_dir, record["sha256"],
            analysis_type=staged_job.get("analysis_type", "linear_static"),
            requested_modes=staged_job.get("requested_modes") or 1,
            requested_factors=staged_job.get("requested_factors") or 1,
            material_record=material_record,
        )
        if material_record is not None:
            from .materials import record_material_analysis
            record_material_analysis(
                staged_job["material_id"], owner_id=owner_id,
                workspace_id=workspace_id, actor_id=actor_id,
                action="fea_stress_safety_assessment_completed",
                details=validated["result_summary"]["material_safety"],
            )
            record_material_analysis(
                staged_job["material_id"], owner_id=owner_id,
                workspace_id=workspace_id, actor_id=actor_id,
                action="fea_allowable_stress_screening_completed",
                details=validated["result_summary"]["material_allowable_stress"],
            )
        for artifact in [*validated["artifacts"], solver_log]:
            artifact_path = Path(artifact["path"])
            if sha256_file(artifact_path) != artifact["sha256"]:
                raise PermissionError("CalculiX result changed before governance registration")
            imported = register_import(
                artifact_path,
                source=f"engineering_generated:calculix_result:{staged_job['job_id']}",
                owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
                classification=record["classification"],
                content_sha256=artifact["sha256"],
                content_size_bytes=artifact["size_bytes"],
            )
            # Persist the Data ID in the in-memory recovery list immediately after
            # registration, before any subsequent operation can fail.
            registered.append({
                **artifact, "data_id": imported["data_id"],
                "classification": record["classification"],
            })
            if sha256_file(artifact_path) != artifact["sha256"]:
                raise PermissionError("CalculiX result changed during governance registration")
        result = {
            "job_id": staged_job["job_id"], "status": "completed",
            "execution_performed": True, "solver_execution_performed": True,
            "machine_started": False, "return_code": return_code,
            "deck_data_id": deck_data_id, "deck_sha256": record["sha256"],
            "validation": validation,
            "outputs": {**validated, "artifact_count": len(registered), "total_size_bytes": validated["total_size_bytes"] + solver_log["size_bytes"], "completion_marker": solver_log["completion_marker"], "artifacts": registered},
        }
        record_governance_event(
            deck_data_id, "calculix_execution_completed",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"job_id": staged_job["job_id"],
                     "output_data_ids": [a["data_id"] for a in registered]},
        )
        return result
    except Exception as exc:
        registered_data_ids = [item["data_id"] for item in registered]
        audit_failures = []
        if registered_data_ids:
            # Keep registered artifacts intact; append a scoped reconciliation
            # event so an operator can inspect/recover partial job outputs.
            for data_id in registered_data_ids:
                try:
                    record_reconciliation_event(
                        data_id,
                        owner_id=owner_id, workspace_id=workspace_id,
                        actor_id=actor_id,
                        action="calculix_partial_result_registration",
                        details={
                            "job_id": staged_job["job_id"],
                            "deck_data_id": deck_data_id,
                            "registered_data_ids": registered_data_ids,
                            "error_type": type(exc).__name__,
                            "recovery_required": True,
                        },
                    )
                except Exception as audit_exc:
                    audit_failures.append(
                        "partial-result reconciliation audit failed "
                        f"for {data_id}: {type(audit_exc).__name__}: {audit_exc}"
                    )
        try:
            record_governance_event(
                deck_data_id, "calculix_execution_failed",
                owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
                details={
                    "job_id": staged_job["job_id"],
                    "error_type": type(exc).__name__,
                    "partial_output_data_ids": registered_data_ids,
                    "recovery_required": bool(registered_data_ids),
                },
            )
        except Exception as audit_exc:
            audit_failures.append(
                "execution-failure governance audit failed: "
                f"{type(audit_exc).__name__}: {audit_exc}"
            )
        # Python 3.11 is the supported CI/runtime baseline. Notes preserve the
        # original exception type while making secondary audit failures visible.
        for audit_failure in audit_failures:
            exc.add_note(audit_failure)
        raise
    finally:
        # Re-lock the bind mount even after timeout, log overflow, or solver failure.
        output_dir.chmod(0o700)
