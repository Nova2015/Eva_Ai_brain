"""Explicit, read-authorized backups of governed source files.

This module copies one current governed file at a time. It never changes the
source, Governance records, or RAG index, and does not create a complete EVA
recovery point.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .identity_store import authorize_data_action, get_record, list_versions

_MANIFEST_FORMAT = "eva-governed-source-file-backup"
_MANIFEST_VERSION = 1


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _copy_verified_source(source: Path, target: Path, expected_sha256: str,
                          expected_size: int) -> tuple[str, int]:
    """Copy from a no-follow file descriptor and reject changes during copying."""
    before = os.lstat(source)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("Governed source must be a regular non-symlink file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(source), flags)
    digest = hashlib.sha256()
    copied = 0
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".partial", dir=str(target.parent)
    )
    temporary = Path(temporary_name)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("Governed source must be a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as incoming, os.fdopen(fd, "wb") as outgoing:
            for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                digest.update(chunk)
                copied += len(chunk)
                outgoing.write(chunk)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        after = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
        ):
            raise ValueError("Governed source changed while backup was being copied")
        actual_sha256 = digest.hexdigest()
        if actual_sha256 != expected_sha256 or copied != expected_size:
            raise ValueError("Governed source SHA-256 or size does not match its approved record")
        os.link(temporary, target)
        return actual_sha256, copied
    finally:
        os.close(descriptor)
        temporary.unlink(missing_ok=True)


def create_governed_source_file_backup(
    data_id: str,
    destination: str | os.PathLike[str],
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    approved: bool = False,
) -> dict[str, Any]:
    """Back up one current governed source file to a new immutable directory.

    Requires exact owner/workspace scope, the actor's explicit read ACL, and
    explicit approval. Destination parent must exist; destination itself must
    not exist. The copy is verified against the current Governance version.
    """
    for field, value in (
        ("data_id", data_id), ("owner_id", owner_id),
        ("workspace_id", workspace_id), ("actor_id", actor_id),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} is required")
    if approved is not True:
        raise PermissionError("Explicit source backup approval is required")
    if not authorize_data_action(
        data_id, actor_id=actor_id, workspace_id=workspace_id, action="read"
    ):
        raise PermissionError("Actor is not authorized to read this governed Data ID")

    record = get_record(data_id)
    if record is None or record.get("owner_id") != owner_id or record.get("workspace_id") != workspace_id:
        raise PermissionError("Governed Data ID does not match the requested owner/workspace scope")

    source_input = Path(record["file_path"]).expanduser()
    source_info = os.lstat(source_input)
    if not stat.S_ISREG(source_info.st_mode):
        raise ValueError("Governed source must be a regular non-symlink file")
    source = source_input.resolve(strict=True)
    if not source.is_file():
        raise ValueError("Governed source must be a regular file")

    expected_sha256 = record.get("sha256")
    expected_size = record.get("size_bytes")
    version = record.get("version")
    if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
            or isinstance(expected_size, bool) or not isinstance(expected_size, int)
            or expected_size < 0 or isinstance(version, bool) or not isinstance(version, int)
            or version < 1):
        raise ValueError("Governance record has invalid current version metadata")
    versions = list_versions(data_id)
    matching_versions = [item for item in versions if item.get("version") == version]
    if len(matching_versions) != 1 or (
        matching_versions[0].get("sha256") != expected_sha256
        or matching_versions[0].get("size_bytes") != expected_size
        or Path(matching_versions[0].get("file_path", "")).expanduser().resolve(strict=False) != source
    ):
        raise ValueError("Current Governance version history does not match the source record")

    requested = Path(destination).expanduser()
    if requested.name in {"", ".", ".."}:
        raise ValueError("A backup directory name is required")
    parent = requested.parent.resolve(strict=True)
    if not parent.is_dir():
        raise ValueError("Backup destination parent must be an existing directory")
    backup_root = parent / requested.name
    if backup_root.exists() or backup_root.is_symlink():
        raise FileExistsError(f"Backup destination already exists: {backup_root}")
    # Prevent writing a backup inside the governed source directory tree or
    # making a backup root that contains the source itself.
    if _inside(backup_root, source.parent) or _inside(source, backup_root):
        raise ValueError("Backup destination must be outside the governed source tree")

    backup_root.mkdir(mode=0o700)
    artifact_relative = PurePosixPath("sources") / data_id / source.name
    artifact_path = backup_root.joinpath(*artifact_relative.parts)
    try:
        artifact_path.parent.mkdir(parents=True, mode=0o700)
        copied_sha256, copied_size = _copy_verified_source(
            source, artifact_path, expected_sha256, expected_size
        )
        manifest = {
            "format": _MANIFEST_FORMAT,
            "manifest_version": _MANIFEST_VERSION,
            "backup_id": uuid.uuid4().hex,
            "complete": True,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "backup_type": "governed_source_file",
            "scope": {
                "data_id": data_id,
                "owner_id": owner_id,
                "workspace_id": workspace_id,
                "classification": record.get("classification"),
                "version": version,
            },
            "approval": {"approved": True, "actor_id": actor_id},
            "artifact": {
                "path": artifact_relative.as_posix(),
                "filename": source.name,
                "size_bytes": copied_size,
                "sha256": copied_sha256,
            },
        }
        manifest_bytes = (
            json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        manifest_path = backup_root / "manifest.json"
        fd, temporary_name = tempfile.mkstemp(
            prefix=".manifest.", suffix=".partial", dir=str(backup_root)
        )
        temporary_manifest = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(manifest_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary_manifest, manifest_path)
        finally:
            temporary_manifest.unlink(missing_ok=True)
        return {
            "ok": True,
            "backup_type": "governed_source_file",
            "backup_id": manifest["backup_id"],
            "backup_path": str(backup_root),
            "artifact_path": str(artifact_path),
            "manifest_path": str(manifest_path),
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "sha256": copied_sha256,
            "size_bytes": copied_size,
            "data_id": data_id,
            "version": version,
            "actor_id": actor_id,
        }
    except Exception:
        shutil.rmtree(backup_root, ignore_errors=True)
        raise


def verify_governed_source_file_backup(
    backup_directory: str | os.PathLike[str],
    *,
    expected_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify a source backup manifest and its single copied artifact."""
    root_input = Path(backup_directory).expanduser()
    if root_input.is_symlink():
        raise ValueError("Backup directory must not be a symlink")
    root = root_input.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Backup path must be a directory")
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Backup manifest must be a regular non-symlink file")
    manifest_bytes = manifest_path.read_bytes()
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    if expected_manifest_sha256 is not None and (
        not isinstance(expected_manifest_sha256, str)
        or len(expected_manifest_sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in expected_manifest_sha256.lower())
        or manifest_sha256 != expected_manifest_sha256.lower()
    ):
        raise ValueError("Source backup manifest SHA-256 verification failed")
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Source backup manifest is not valid UTF-8 JSON") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != _MANIFEST_FORMAT:
        raise ValueError("Unsupported source backup manifest format")
    if manifest.get("manifest_version") != _MANIFEST_VERSION or manifest.get("complete") is not True:
        raise ValueError("Unsupported or incomplete source backup manifest")
    if manifest.get("backup_type") != "governed_source_file":
        raise ValueError("Unsupported source backup type")
    scope, approval, artifact = (
        manifest.get("scope"), manifest.get("approval"), manifest.get("artifact")
    )
    if not isinstance(scope, dict) or not isinstance(approval, dict) or not isinstance(artifact, dict):
        raise ValueError("Source backup manifest is missing required metadata")
    if (not isinstance(scope.get("data_id"), str) or not scope["data_id"].strip()
            or not isinstance(scope.get("owner_id"), str) or not scope["owner_id"].strip()
            or not isinstance(scope.get("workspace_id"), str) or not scope["workspace_id"].strip()
            or isinstance(scope.get("version"), bool) or not isinstance(scope.get("version"), int)
            or scope["version"] < 1):
        raise ValueError("Source backup manifest has invalid governance scope")
    if approval.get("approved") is not True or not isinstance(approval.get("actor_id"), str) or not approval["actor_id"].strip():
        raise ValueError("Source backup manifest has invalid approval metadata")
    relative = artifact.get("path")
    if not isinstance(relative, str) or not relative:
        raise ValueError("Source backup manifest has invalid artifact path")
    parsed = PurePosixPath(relative)
    if parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
        raise ValueError("Source backup manifest artifact path is unsafe")
    artifact_path = root.joinpath(*parsed.parts)
    current = root
    for part in parsed.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Source backup artifact path must not contain symlinks")
    resolved_artifact = artifact_path.resolve(strict=True)
    if not _inside(resolved_artifact, root) or not resolved_artifact.is_file():
        raise ValueError("Source backup artifact escapes its backup directory or is not a file")
    expected_size, expected_sha256 = artifact.get("size_bytes"), artifact.get("sha256")
    if isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size < 0:
        raise ValueError("Source backup manifest has invalid artifact size")
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64 or any(
        ch not in "0123456789abcdef" for ch in expected_sha256.lower()
    ):
        raise ValueError("Source backup manifest has invalid artifact SHA-256")
    actual_size = resolved_artifact.stat().st_size
    actual_sha256 = _sha256_file(resolved_artifact)
    if actual_size != expected_size or actual_sha256 != expected_sha256.lower():
        raise ValueError("Source backup artifact does not match manifest")
    return {
        "ok": True,
        "backup_id": manifest.get("backup_id"),
        "data_id": scope["data_id"],
        "owner_id": scope["owner_id"],
        "workspace_id": scope["workspace_id"],
        "version": scope["version"],
        "artifact_path": str(resolved_artifact),
        "size_bytes": actual_size,
        "sha256": actual_sha256,
        "manifest_sha256": manifest_sha256,
        "actor_id": approval["actor_id"],
    }
