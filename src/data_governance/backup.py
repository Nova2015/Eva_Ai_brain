"""Safe, explicit SQLite backup primitives for EVA Governance.

This module snapshots only the Governance SQLite database. It does not copy
source files or RAG indexes and must not be described as a complete EVA backup.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from .identity_store import _db_path

_MANIFEST_FORMAT = "eva-governance-sqlite-backup"
_MANIFEST_VERSION = 1


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _integrity_check(path: Path) -> str:
    connection = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=30)
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            detail = result[0] if result else "no result"
            raise sqlite3.DatabaseError(f"Governance backup integrity check failed: {detail}")
        return "ok"
    finally:
        connection.close()


def _manifest_path(backup_path: Path) -> Path:
    return backup_path.with_name(backup_path.name + ".manifest.json")


def create_governance_database_backup(
    destination: str | os.PathLike[str],
    *,
    actor_id: str,
    approved: bool = False,
) -> dict[str, object]:
    """Create a verified, non-overwriting SQLite snapshot and JSON manifest.

    The caller must provide an explicit approval flag and actor identity.
    The destination's parent must already exist. The source database is opened
    read-only and copied with SQLite's online backup API, which is WAL-safe.
    The database and manifest are published without replacing existing files.
    """
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if approved is not True:
        raise PermissionError("Explicit backup approval is required")

    source = _db_path().resolve(strict=True)
    if not source.is_file():
        raise ValueError("Governance database must be a regular file")

    requested = Path(destination).expanduser()
    if requested.name in {"", ".", ".."}:
        raise ValueError("A backup file name is required")
    parent = requested.parent.resolve(strict=True)
    target = parent / requested.name
    manifest_target = _manifest_path(target)
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Backup destination already exists: {target}")
    if manifest_target.exists() or manifest_target.is_symlink():
        raise FileExistsError(f"Backup manifest already exists: {manifest_target}")
    if target.resolve(strict=False) == source:
        raise ValueError("Backup destination cannot be the live Governance database")

    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".partial", dir=str(parent)
    )
    os.close(fd)
    temporary = Path(temporary_name)
    manifest_temporary: Path | None = None
    source_conn = None
    backup_conn = None
    published_database = False
    published_manifest = False
    try:
        source_uri = f"file:{quote(str(source))}?mode=ro"
        source_conn = sqlite3.connect(source_uri, uri=True, timeout=30)
        backup_conn = sqlite3.connect(str(temporary), timeout=30)
        source_conn.backup(backup_conn)
        integrity = backup_conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            detail = integrity[0] if integrity else "no result"
            raise sqlite3.DatabaseError(f"Governance backup integrity check failed: {detail}")
        table_count = backup_conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()[0]
        has_data_items = backup_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_items'"
        ).fetchone()
        data_item_count = (
            backup_conn.execute("SELECT COUNT(*) FROM data_items").fetchone()[0]
            if has_data_items else 0
        )
        backup_conn.close()
        backup_conn = None
        source_conn.close()
        source_conn = None

        with temporary.open("rb+") as stream:
            os.fsync(stream.fileno())
        artifact_sha256 = _sha256_file(temporary)
        artifact_size = temporary.stat().st_size
        manifest = {
            "format": _MANIFEST_FORMAT,
            "manifest_version": _MANIFEST_VERSION,
            "backup_id": uuid.uuid4().hex,
            "complete": True,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "backup_type": "governance_sqlite_only",
            "artifact": {
                "filename": target.name,
                "size_bytes": artifact_size,
                "sha256": artifact_sha256,
                "integrity_check": "ok",
                "table_count": int(table_count),
                "data_item_count": int(data_item_count),
            },
            "approval": {
                "approved": True,
                "actor_id": actor_id,
            },
        }
        manifest_bytes = (
            json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        manifest_fd, manifest_name = tempfile.mkstemp(
            prefix=f".{manifest_target.name}.", suffix=".partial", dir=str(parent)
        )
        manifest_temporary = Path(manifest_name)
        with os.fdopen(manifest_fd, "wb") as stream:
            stream.write(manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())

        # Hard-link publication is atomic per file and refuses replacement.
        # If the second link fails, roll back the first publication.
        os.link(temporary, target)
        published_database = True
        os.link(manifest_temporary, manifest_target)
        published_manifest = True
        temporary.unlink()
        manifest_temporary.unlink()
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        return {
            "ok": True,
            "backup_type": "governance_sqlite_only",
            "source_database": str(source),
            "backup_path": str(target),
            "manifest_path": str(manifest_target),
            "manifest_sha256": manifest_sha256,
            "sha256": artifact_sha256,
            "size_bytes": artifact_size,
            "integrity_check": "ok",
            "table_count": int(table_count),
            "data_item_count": int(data_item_count),
            "actor_id": actor_id,
            "backup_id": manifest["backup_id"],
        }
    except Exception:
        if backup_conn is not None:
            backup_conn.close()
        if source_conn is not None:
            source_conn.close()
        if published_manifest:
            try:
                manifest_target.unlink(missing_ok=True)
            except OSError:
                pass
        if published_database:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        if manifest_temporary is not None:
            try:
                manifest_temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def verify_governance_database_backup(
    backup_path: str | os.PathLike[str],
    *,
    manifest_path: str | os.PathLike[str] | None = None,
    expected_manifest_sha256: str | None = None,
) -> dict[str, object]:
    """Verify a Governance SQLite backup against its manifest and SQLite.

    An optional externally retained manifest digest detects manifest changes.
    Without that pinned digest, the manifest checksum relationship verifies
    artifact integrity but is not a cryptographic signature/authenticity proof.
    """
    backup_input = Path(backup_path).expanduser()
    if backup_input.is_symlink():
        raise ValueError("Backup artifact must not be a symlink")
    backup = backup_input.resolve(strict=True)
    if not backup.is_file():
        raise ValueError("Backup artifact must be a regular file")
    manifest_input = (
        Path(manifest_path).expanduser()
        if manifest_path is not None
        else _manifest_path(backup)
    )
    if manifest_input.is_symlink():
        raise ValueError("Backup manifest must not be a symlink")
    manifest_file = manifest_input.resolve(strict=True)
    if not manifest_file.is_file():
        raise ValueError("Backup manifest must be a regular file")

    manifest_bytes = manifest_file.read_bytes()
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    if expected_manifest_sha256 is not None:
        if (
            not isinstance(expected_manifest_sha256, str)
            or len(expected_manifest_sha256) != 64
            or any(character not in "0123456789abcdef" for character in expected_manifest_sha256.lower())
            or manifest_sha256 != expected_manifest_sha256.lower()
        ):
            raise ValueError("Backup manifest SHA-256 verification failed")

    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Backup manifest is not valid UTF-8 JSON") from exc
    if not isinstance(manifest, dict):
        raise ValueError("Backup manifest root must be an object")
    if manifest.get("format") != _MANIFEST_FORMAT:
        raise ValueError("Unsupported backup manifest format")
    if manifest.get("manifest_version") != _MANIFEST_VERSION:
        raise ValueError("Unsupported backup manifest version")
    if manifest.get("complete") is not True:
        raise ValueError("Backup manifest does not mark this snapshot complete")
    if manifest.get("backup_type") != "governance_sqlite_only":
        raise ValueError("Unsupported Governance backup type")
    if not isinstance(manifest.get("backup_id"), str) or not manifest["backup_id"].strip():
        raise ValueError("Backup manifest has invalid backup ID")
    if not isinstance(manifest.get("created_at_utc"), str):
        raise ValueError("Backup manifest has invalid creation timestamp")
    try:
        datetime.fromisoformat(manifest["created_at_utc"])
    except ValueError as exc:
        raise ValueError("Backup manifest has invalid creation timestamp") from exc
    artifact = manifest.get("artifact")
    approval = manifest.get("approval")
    if not isinstance(artifact, dict) or not isinstance(approval, dict):
        raise ValueError("Backup manifest is missing artifact or approval metadata")
    if approval.get("approved") is not True or not isinstance(approval.get("actor_id"), str) or not approval["actor_id"].strip():
        raise ValueError("Backup manifest has invalid approval metadata")
    if artifact.get("filename") != backup.name:
        raise ValueError("Backup manifest artifact filename does not match")
    expected_size = artifact.get("size_bytes")
    expected_sha256 = artifact.get("sha256")
    if isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size < 0:
        raise ValueError("Backup manifest has invalid artifact size")
    if (
        not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
        or any(character not in "0123456789abcdef" for character in expected_sha256.lower())
    ):
        raise ValueError("Backup manifest has invalid artifact SHA-256")

    actual_size = backup.stat().st_size
    actual_sha256 = _sha256_file(backup)
    if actual_size != expected_size:
        raise ValueError("Backup artifact size does not match manifest")
    if actual_sha256 != expected_sha256.lower():
        raise ValueError("Backup artifact SHA-256 does not match manifest")
    integrity = _integrity_check(backup)
    if artifact.get("integrity_check") != "ok":
        raise ValueError("Backup manifest does not record a successful SQLite integrity check")

    return {
        "ok": True,
        "backup_id": manifest.get("backup_id"),
        "backup_type": manifest.get("backup_type"),
        "backup_path": str(backup),
        "manifest_path": str(manifest_file),
        "manifest_sha256": manifest_sha256,
        "sha256": actual_sha256,
        "size_bytes": actual_size,
        "integrity_check": integrity,
        "actor_id": approval["actor_id"],
    }
