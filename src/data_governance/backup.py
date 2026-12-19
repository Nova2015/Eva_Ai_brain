"""Safe, explicit SQLite backup primitives for EVA Governance.

This module snapshots only the Governance SQLite database. It does not copy
source files or RAG indexes and must not be described as a complete EVA backup.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import quote

from .identity_store import _db_path


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_governance_database_backup(
    destination: str | os.PathLike[str],
    *,
    actor_id: str,
    approved: bool = False,
) -> dict[str, object]:
    """Create a verified, non-overwriting SQLite snapshot.

    The caller must provide an explicit approval flag and actor identity.
    The destination's parent must already exist. The source database is opened
    read-only and copied with SQLite's online backup API, which is WAL-safe.
    """
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if approved is not True:
        raise PermissionError("Explicit backup approval is required")

    source = _db_path().resolve(strict=True)
    if not source.is_file():
        raise ValueError("Governance database must be a regular file")

    requested = Path(destination).expanduser()
    parent = requested.parent.resolve(strict=True)
    if requested.name in {"", ".", ".."}:
        raise ValueError("A backup file name is required")
    target = parent / requested.name
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Backup destination already exists: {target}")
    if target.resolve(strict=False) == source:
        raise ValueError("Backup destination cannot be the live Governance database")

    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".partial", dir=str(parent)
    )
    os.close(fd)
    temporary = Path(temporary_name)
    source_conn = None
    backup_conn = None
    try:
        source_uri = f"file:{quote(str(source))}?mode=ro"
        source_conn = sqlite3.connect(source_uri, uri=True, timeout=30)
        backup_conn = sqlite3.connect(str(temporary), timeout=30)
        source_conn.backup(backup_conn)
        integrity = backup_conn.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise sqlite3.DatabaseError(
                f"Governance backup integrity check failed: {integrity[0] if integrity else 'no result'}"
            )
        table_count = backup_conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()[0]
        data_item_count = backup_conn.execute(
            "SELECT COUNT(*) FROM data_items"
        ).fetchone()[0] if backup_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_items'"
        ).fetchone() else 0
        backup_conn.close()
        backup_conn = None
        source_conn.close()
        source_conn = None

        # Hard-link publication is atomic and fails rather than overwriting a
        # destination created concurrently. The temporary file is in the same
        # directory/filesystem, so this does not cross devices.
        os.link(temporary, target)
        temporary.unlink()
        return {
            "ok": True,
            "backup_type": "governance_sqlite_only",
            "source_database": str(source),
            "backup_path": str(target),
            "sha256": _sha256_file(target),
            "size_bytes": target.stat().st_size,
            "integrity_check": "ok",
            "table_count": int(table_count),
            "data_item_count": int(data_item_count),
            "actor_id": actor_id,
        }
    except Exception:
        if backup_conn is not None:
            backup_conn.close()
        if source_conn is not None:
            source_conn.close()
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
