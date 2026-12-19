"""Restore verified DLM artifacts into new, isolated staging directories.

These helpers never modify live EVA paths, Governance records, or active RAG
stores. They restore one existing backup artifact at a time; they do not
create a coordinated full-EVA recovery point or perform cutover.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .backup import verify_governance_database_backup
from .source_backup import verify_governed_source_file_backup


def _require_approval(actor_id: str, approved: bool) -> None:
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if approved is not True:
        raise PermissionError("Explicit restore approval is required")


def _reject_symlink_components(path: Path) -> None:
    current = path
    while True:
        if current.is_symlink():
            raise ValueError(f"Symlink path component is not allowed: {current}")
        if current.parent == current:
            break
        current = current.parent


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _new_staging_directory(destination: str | os.PathLike[str]) -> tuple[Path, Path]:
    requested = Path(destination).expanduser()
    if requested.name in {"", ".", ".."}:
        raise ValueError("A staging directory name is required")
    _reject_symlink_components(requested.parent.absolute())
    parent = requested.parent.resolve(strict=True)
    if not parent.is_dir():
        raise ValueError("Staging parent must be an existing directory")
    target = parent / requested.name
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Staging destination already exists: {target}")
    return parent, target


def _publish_staging(parent: Path, target: Path, writer) -> dict:
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=parent))
    reserved = False
    try:
        report = writer(staging)
        # Reserve the final name atomically so an existing directory is never replaced.
        os.mkdir(target, mode=0o700)
        reserved = True
        marker = target / ".restore_incomplete"
        marker.write_text("Restore publication incomplete\\n", encoding="utf-8")
        for child in staging.iterdir():
            os.rename(child, target / child.name)
        marker.unlink()
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": True, "staging_path": str(target), **report}
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if reserved:
            shutil.rmtree(target, ignore_errors=True)
        raise


def restore_governance_database_to_staging(
    backup_path: str | os.PathLike[str],
    staging_directory: str | os.PathLike[str],
    *,
    actor_id: str,
    approved: bool = False,
    expected_manifest_sha256: str | None = None,
) -> dict:
    """Verify and restore a Governance SQLite snapshot to an isolated directory."""
    _require_approval(actor_id, approved)
    verification = verify_governance_database_backup(
        backup_path, expected_manifest_sha256=expected_manifest_sha256
    )
    source = Path(verification["backup_path"])
    parent, target = _new_staging_directory(staging_directory)
    if source == target or source.is_relative_to(target):
        raise ValueError("Backup artifact cannot be inside the staging destination")

    def write(staging: Path) -> dict:
        artifact = staging / "governance.sqlite3"
        shutil.copyfile(source, artifact, follow_symlinks=False)
        if artifact.is_symlink() or not artifact.is_file():
            raise ValueError("Restored Governance artifact is not a regular file")
        connection = sqlite3.connect(artifact.as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            result = connection.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise sqlite3.DatabaseError("Staged Governance database failed integrity_check")
        finally:
            connection.close()
        digest = _sha256(artifact)
        if digest != verification["sha256"]:
            raise ValueError("Staged Governance database hash differs from verified backup")
        report = {
            "format": "eva-governance-restore-staging",
            "restore_version": 1,
            "complete": True,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "actor_id": actor_id.strip(),
            "source_backup_id": verification["backup_id"],
            "artifact": {"path": "governance.sqlite3", "sha256": digest,
                         "size_bytes": artifact.stat().st_size, "integrity_check": "ok"},
            "cutover_performed": False,
            "live_governance_modified": False,
        }
        (staging / "restore_report.json").write_text(
            json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        return {"restore_type": "governance_sqlite_staging", "report": report}
    return _publish_staging(parent, target, write)


def restore_governed_source_file_to_staging(
    backup_directory: str | os.PathLike[str],
    staging_directory: str | os.PathLike[str],
    *,
    actor_id: str,
    approved: bool = False,
    expected_manifest_sha256: str | None = None,
) -> dict:
    """Verify and restore one governed source artifact without registering it."""
    _require_approval(actor_id, approved)
    verification = verify_governed_source_file_backup(
        backup_directory, expected_manifest_sha256=expected_manifest_sha256
    )
    source = Path(verification["artifact_path"])
    backup_root = Path(backup_directory).expanduser().resolve(strict=True)
    parent, target = _new_staging_directory(staging_directory)
    if target == backup_root or target.is_relative_to(backup_root):
        raise ValueError("Staging destination cannot be inside the source backup")

    data_id = verification["data_id"]
    # Never use the untrusted Data ID as a path component.
    safe_id = hashlib.sha256(data_id.encode("utf-8")).hexdigest()
    filename = source.name
    if filename in {"", ".", ".."} or Path(filename).name != filename:
        raise ValueError("Verified source artifact has an unsafe filename")

    def write(staging: Path) -> dict:
        artifact = staging / "sources" / safe_id / filename
        artifact.parent.mkdir(parents=True, mode=0o700)
        shutil.copyfile(source, artifact, follow_symlinks=False)
        if artifact.is_symlink() or not artifact.is_file():
            raise ValueError("Staged source artifact is not a regular file")
        digest = _sha256(artifact)
        size = artifact.stat().st_size
        if digest != verification["sha256"] or size != verification["size_bytes"]:
            raise ValueError("Staged source artifact failed SHA-256/size verification")
        report = {
            "format": "eva-governed-source-restore-staging",
            "restore_version": 1,
            "complete": True,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "actor_id": actor_id.strip(),
            "source_backup_id": verification["backup_id"],
            "scope": {"data_id": data_id, "version": verification["version"]},
            "artifact": {"path": artifact.relative_to(staging).as_posix(),
                         "sha256": digest, "size_bytes": size},
            "governance_registration_performed": False,
            "live_source_modified": False,
        }
        (staging / "restore_report.json").write_text(
            json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        return {"restore_type": "governed_source_file_staging", "report": report}
    return _publish_staging(parent, target, write)
