"""Fail-closed CAD execution approvals, staging, and Docker sandbox runtime.

FreeCAD macros are not launched here. Gmsh execution is limited to a staged,
digest-pinned, offline Docker job with one-use governance approval.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..data_governance import (
    authorize_data_action, get_record, record_governance_event, sha256_file,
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
    execution_identity: str | None = None,
) -> dict[str, str]:
    """Create a one-use approval bound to artifact, tool and optional runtime identity."""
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
                owner_id, workspace_id, approved_by, execution_identity)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (approval_id, artifact_data_id, record["sha256"], tool_id,
             owner_id, workspace_id, actor_id, execution_identity),
        )
        conn.commit()
    record_governance_event(
        artifact_data_id, "cad_execution_approval_granted",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "tool_id": tool_id,
                 "artifact_sha256": record["sha256"],
                 "execution_identity": execution_identity},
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
        conn.commit()
    record_governance_event(
        artifact_data_id, "cad_execution_approval_consumed",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "tool_id": tool_id,
                 "artifact_sha256": record["sha256"],
                 "execution_identity": execution_identity},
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
            staged_step.chmod(0o400)
            staged_geo.chmod(0o400)
            input_dir.chmod(0o500)
            output_dir.chmod(0o700)
            job_root.chmod(0o700)
        except OSError:
            # Windows does not expose POSIX mode semantics; ACLs remain controlled
            # by the user-owned staging root and Docker Desktop bind mount.
            pass
        record_governance_event(
            script_data_id, "gmsh_job_staged",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"source_data_id": source_data_id,
                     "script_sha256": script_record["sha256"],
                     "source_sha256": source_record["sha256"],
                     "job_id": job_id},
        )
        return {
            "job_id": job_id,
            "script_data_id": script_data_id,
            "source_data_id": source_data_id,
            "job_directory": str(job_root),
            "input_directory": str(input_dir),
            "output_directory": str(output_dir),
            "input_filename": "job.geo",
            "output_filename": "mesh.msh",
            "staged_geo_sha256": sha256_file(staged_geo),
            "staged_step_sha256": sha256_file(staged_step),
            "status": "staged_not_executed",
        }
    except Exception:
        shutil.rmtree(job_root, ignore_errors=True)
        raise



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

    # Consume approval only after all non-mutating preflight checks have passed.
    consume_execution_approval(
        approval_id, script_data_id, tool_id="gmsh",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        execution_identity=build_gmsh_execution_identity(staged_job, image_digest),
    )
    record_governance_event(
        script_data_id, "gmsh_execution_started",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"job_id": staged_job["job_id"], "image_digest": image_digest,
                 "timeout_seconds": timeout_seconds},
    )

    process = None
    try:
        process = subprocess.Popen(
            argv, shell=False, cwd=str(job_root),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            return_code = process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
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
                        raise RuntimeError("Gmsh timed out and Docker container cleanup failed")
                else:
                    raise RuntimeError("Gmsh timed out; Docker returned an invalid container ID")
            else:
                raise RuntimeError("Gmsh timed out before a container ID was recorded; cleanup requires review")
            raise TimeoutError(f"Gmsh execution exceeded {timeout_seconds} seconds")
        if return_code != 0:
            raise RuntimeError(f"Gmsh Docker runner exited with code {return_code}")
        validated = validate_gmsh_output(output_dir, staged_job["output_filename"])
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
                     "node_count": validated["node_count"],
                     "element_count": validated["element_count"]},
        )
        return result
    except Exception as exc:
        record_governance_event(
            script_data_id, "gmsh_execution_failed",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"job_id": staged_job["job_id"], "error_type": type(exc).__name__},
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
