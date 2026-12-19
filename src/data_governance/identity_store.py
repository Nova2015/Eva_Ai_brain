"""Persistent, local-first identity and governance metadata for EVA data items.

A Data ID identifies an imported item, not its filename or content hash.
Consequently, two separately imported copies may share a SHA-256 hash while
retaining distinct Data IDs. Renames and moves update the location without
changing identity.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

CLASSIFICATIONS = frozenset({"public", "internal", "confidential", "restricted"})
TRAINING_APPROVALS = frozenset({"pending", "approved", "rejected"})

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DB = _ROOT / "data" / "eva_data_governance.db"


def _db_path() -> Path:
    return Path(os.getenv("EVA_DATA_GOVERNANCE_DB", str(_DEFAULT_DB))).expanduser()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _data_id() -> str:
    return f"EVA-DATA-{uuid.uuid4().hex.upper()}"


def _source_path_key(file_path: str | os.PathLike[str]) -> str:
    """Return a platform-aware key for one canonical absolute source path."""
    canonical = Path(file_path).expanduser().resolve(strict=False)
    return os.path.normcase(os.path.normpath(str(canonical)))


def sha256_file(file_path: str | os.PathLike[str]) -> str:
    """Return the SHA-256 digest of a file without loading it all into memory."""
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        _initialize(conn)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _initialize(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS data_items (
            data_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            file_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
            classification TEXT NOT NULL,
            permissions_json TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
            project_id TEXT,
            component_id TEXT,
            training_approval TEXT NOT NULL DEFAULT 'pending',
            created_by TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            source_path_key TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_data_items_workspace
            ON data_items(workspace_id);
        CREATE INDEX IF NOT EXISTS idx_data_items_sha256
            ON data_items(sha256);
        CREATE INDEX IF NOT EXISTS idx_data_items_project
            ON data_items(project_id, component_id);

        CREATE TABLE IF NOT EXISTS data_item_versions (
            version_id INTEGER PRIMARY KEY AUTOINCREMENT,
            data_id TEXT NOT NULL REFERENCES data_items(data_id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            file_path TEXT NOT NULL,
            changed_by TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            UNIQUE(data_id, version)
        );

        CREATE TABLE IF NOT EXISTS reconciliation_audit (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            data_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            action TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            details_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS data_item_audit (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            data_id TEXT NOT NULL REFERENCES data_items(data_id) ON DELETE CASCADE,
            action TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            details_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            idempotency_key TEXT
        );
        """
    )
    # Serialize schema migration so simultaneous first-time callers cannot
    # race while adding columns, backfilling keys, or creating unique indexes.
    conn.execute("BEGIN IMMEDIATE")
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(data_item_audit)").fetchall()
    }
    if "idempotency_key" not in columns:
        conn.execute("ALTER TABLE data_item_audit ADD COLUMN idempotency_key TEXT")
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_data_item_audit_idempotency
           ON data_item_audit(idempotency_key)
           WHERE idempotency_key IS NOT NULL"""
    )

    data_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(data_items)").fetchall()
    }
    if "source_path_key" not in data_columns:
        conn.execute("ALTER TABLE data_items ADD COLUMN source_path_key TEXT")

    conn.execute(
        """CREATE TABLE IF NOT EXISTS data_governance_schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )"""
    )
    migration = conn.execute(
        "SELECT value FROM data_governance_schema_meta WHERE key='source_path_key_v1'"
    ).fetchone()
    if migration is None:
        # Backfill once only. If legacy duplicates already exist, keep the
        # earliest record as the idempotency target.
        seen_source_paths: set[tuple[str, str, str]] = set()
        legacy_rows = conn.execute(
            """SELECT data_id, owner_id, workspace_id, file_path
               FROM data_items WHERE source_path_key IS NULL
               ORDER BY imported_at, data_id"""
        ).fetchall()
        for legacy in legacy_rows:
            key = _source_path_key(legacy["file_path"])
            scope_key = (legacy["owner_id"], legacy["workspace_id"], key)
            if scope_key in seen_source_paths:
                continue
            seen_source_paths.add(scope_key)
            conn.execute(
                "UPDATE data_items SET source_path_key=? WHERE data_id=?",
                (key, legacy["data_id"]),
            )
        conn.execute(
            """INSERT INTO data_governance_schema_meta(key, value)
               VALUES ('source_path_key_v1', 'complete')"""
        )
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_data_items_source_path
           ON data_items(owner_id, workspace_id, source_path_key)
           WHERE source_path_key IS NOT NULL"""
    )
    # Release the migration write lock before the caller performs its operation.
    conn.commit()


def _audit(
    conn: sqlite3.Connection,
    data_id: str,
    action: str,
    actor_id: str,
    details: dict[str, Any],
) -> None:
    conn.execute(
        """INSERT INTO data_item_audit
           (data_id, action, actor_id, details_json, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (data_id, action, actor_id, json.dumps(details, sort_keys=True), _now()),
    )


def _row_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    result = dict(row)
    result["permissions"] = json.loads(result.pop("permissions_json"))
    return result


def register_import(
    file_path: str | os.PathLike[str],
    *,
    source: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    classification: str = "internal",
    permissions: Optional[dict[str, Any]] = None,
    project_id: Optional[str] = None,
    component_id: Optional[str] = None,
    content_sha256: Optional[str] = None,
    content_size_bytes: Optional[int] = None,
    deduplicate_source_path: bool = False,
) -> dict[str, Any]:
    """Register a local file after verifying any caller-supplied content metadata.

    When deduplicate_source_path is enabled, the database enforces one record
    per canonical path within an owner/workspace, including concurrent callers.
    """
    path = Path(file_path).expanduser()
    if (content_sha256 is None) != (content_size_bytes is None):
        raise ValueError("content_sha256 and content_size_bytes must be provided together")
    if content_sha256 is None and content_size_bytes is None:
        path = path.resolve(strict=True)
        if not path.is_file():
            raise ValueError("file_path must point to a regular file")
        digest = sha256_file(path)
        size = path.stat().st_size
    else:
        path = Path(os.path.abspath(os.fspath(path)))
        try:
            file_info = os.lstat(path)
        except OSError as exc:
            raise ValueError("file_path must point to an existing regular file") from exc
        if not stat.S_ISREG(file_info.st_mode):
            raise ValueError("file_path must point to a regular file, not a link")
        if (
            not isinstance(content_sha256, str)
            or len(content_sha256) != 64
            or any(character not in "0123456789abcdefABCDEF" for character in content_sha256)
        ):
            raise ValueError("content_sha256 must be a 64-character hexadecimal digest")
        if (
            isinstance(content_size_bytes, bool)
            or not isinstance(content_size_bytes, int)
            or content_size_bytes < 0
        ):
            raise ValueError("content_size_bytes must be a non-negative integer")
        expected_digest = content_sha256.lower()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(str(path), flags)
        except OSError as exc:
            raise ValueError("file_path must point to an existing regular non-symlink file") from exc
        try:
            opened_info = os.fstat(descriptor)
            if not stat.S_ISREG(opened_info.st_mode):
                raise ValueError("file_path must point to a regular file, not a link")
            actual_digest = hashlib.sha256()
            actual_size = 0
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    actual_digest.update(chunk)
                    actual_size += len(chunk)
            if actual_digest.hexdigest() != expected_digest or actual_size != content_size_bytes:
                raise ValueError(
                    "Supplied content SHA-256 or size does not match the current file bytes"
                )
            digest = actual_digest.hexdigest()
            size = actual_size
        finally:
            os.close(descriptor)

    if classification not in CLASSIFICATIONS:
        raise ValueError(f"Unsupported classification: {classification}")
    for field, value in (("source", source), ("owner_id", owner_id),
                         ("workspace_id", workspace_id), ("actor_id", actor_id)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} is required")

    now = _now()
    data_id = _data_id()
    permission_data = permissions or {"read": [owner_id], "write": [owner_id]}
    source_key = _source_path_key(path) if deduplicate_source_path else None

    with _connect() as conn:
        try:
            conn.execute(
                """INSERT INTO data_items
                   (data_id, source, file_name, file_path, owner_id, workspace_id,
                    imported_at, sha256, size_bytes, classification,
                    permissions_json, version, project_id, component_id,
                    training_approval, created_by, updated_at, source_path_key)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'pending', ?, ?, ?)""",
                (data_id, source, path.name, str(path), owner_id, workspace_id,
                 now, digest, size, classification,
                 json.dumps(permission_data, sort_keys=True), project_id,
                 component_id, actor_id, now, source_key),
            )
        except sqlite3.IntegrityError as exc:
            if source_key is None or "data_items.owner_id" not in str(exc):
                raise
            existing = conn.execute(
                """SELECT * FROM data_items
                   WHERE owner_id=? AND workspace_id=? AND source_path_key=?""",
                (owner_id, workspace_id, source_key),
            ).fetchone()
            if existing is None:
                raise
            if existing["sha256"] != digest or existing["size_bytes"] != size:
                raise ValueError(
                    "This source path is already registered with different content; "
                    "use the governed revision workflow."
                )
            reused = _row_dict(existing)
            reused["registration_created"] = False
            return reused
        conn.execute(
            """INSERT INTO data_item_versions
               (data_id, version, sha256, size_bytes, file_path, changed_by, changed_at)
               VALUES (?, 1, ?, ?, ?, ?, ?)""",
            (data_id, digest, size, str(path), actor_id, now),
        )
        _audit(conn, data_id, "import_registered", actor_id, {
            "source": source, "classification": classification,
            "workspace_id": workspace_id, "sha256": digest,
        })
        row = conn.execute("SELECT * FROM data_items WHERE data_id = ?", (data_id,)).fetchone()
    registered = _row_dict(row)
    registered["registration_created"] = True
    return registered


def list_records(
    *,
    owner_id: str,
    workspace_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List governance records within an authenticated owner's scope."""
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("owner_id is required")
    with _connect() as conn:
        if workspace_id is None:
            rows = conn.execute(
                "SELECT * FROM data_items WHERE owner_id=? ORDER BY imported_at",
                (owner_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM data_items
                   WHERE owner_id=? AND workspace_id=? ORDER BY imported_at""",
                (owner_id, workspace_id),
            ).fetchall()
    return [_row_dict(row) for row in rows]  # type: ignore[misc]


def get_record(data_id: str) -> Optional[dict[str, Any]]:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM data_items WHERE data_id = ?", (data_id,)).fetchone()
    return _row_dict(row)


def _require_scoped_write_access(
    conn: sqlite3.Connection,
    data_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> sqlite3.Row:
    """Return a scoped record only when actor has its explicit write capability."""
    for field, value in (
        ("data_id", data_id),
        ("owner_id", owner_id),
        ("workspace_id", workspace_id),
        ("actor_id", actor_id),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} is required")
    row = conn.execute(
        """SELECT * FROM data_items
           WHERE data_id=? AND owner_id=? AND workspace_id=?""",
        (data_id, owner_id, workspace_id),
    ).fetchone()
    if row is None:
        raise KeyError(f"Unknown governed Data ID: {data_id}")
    permissions = json.loads(row["permissions_json"])
    principals = permissions.get("write", []) if isinstance(permissions, dict) else []
    if not isinstance(principals, list) or actor_id not in principals:
        raise PermissionError("Actor is not authorized to modify this governed Data ID")
    return row


def update_location(
    data_id: str,
    new_file_path: str | os.PathLike[str],
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, Any]:
    """Update a moved/renamed file's location while preserving its Data ID."""
    path = Path(new_file_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("new_file_path must point to a regular file")
    with _connect() as conn:
        row = _require_scoped_write_access(
            conn, data_id, owner_id=owner_id,
            workspace_id=workspace_id, actor_id=actor_id,
        )
        old_path = row["file_path"]
        conn.execute(
            "UPDATE data_items SET file_path=?, file_name=?, updated_at=? WHERE data_id=?",
            (str(path), path.name, _now(), data_id),
        )
        _audit(conn, data_id, "location_updated", actor_id, {
            "old_path": old_path, "new_path": str(path),
        })
        updated = conn.execute("SELECT * FROM data_items WHERE data_id=?", (data_id,)).fetchone()
    return _row_dict(updated)  # type: ignore[return-value]


def recover_location(
    data_id: str,
    new_file_path: str | os.PathLike[str],
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    allowed_root: str | os.PathLike[str],
) -> dict[str, Any]:
    """Recover a missing governed file location without changing its identity.

    The candidate must remain inside the configured governed-document root and
    its bytes must match the currently approved SHA-256 revision.
    """
    if not all(isinstance(value, str) and value.strip() for value in
               (data_id, owner_id, workspace_id, actor_id)):
        raise ValueError("data_id, owner_id, workspace_id and actor_id are required")
    root = Path(allowed_root).expanduser().resolve(strict=True)
    candidate = Path(new_file_path).expanduser().resolve(strict=True)
    if not root.is_dir() or not candidate.is_file():
        raise ValueError("Recovery root and candidate must be an existing directory and file")
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("Recovery candidate must be inside the governed document directory") from exc

    digest = sha256_file(candidate)
    size = candidate.stat().st_size
    with _connect() as conn:
        row = conn.execute(
            """SELECT * FROM data_items
               WHERE data_id=? AND owner_id=? AND workspace_id=?""",
            (data_id, owner_id, workspace_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown governed Data ID: {data_id}")
        if digest != row["sha256"]:
            raise ValueError("Candidate content does not match the governed SHA-256 revision")
        old_path = row["file_path"]
        conn.execute(
            """UPDATE data_items
               SET file_path=?, file_name=?, size_bytes=?, updated_at=?
               WHERE data_id=? AND owner_id=? AND workspace_id=?""",
            (str(candidate), candidate.name, size, _now(), data_id, owner_id, workspace_id),
        )
        _audit(conn, data_id, "location_recovered", actor_id, {
            "old_path": old_path,
            "new_path": str(candidate),
            "sha256": digest,
        })
        updated = conn.execute(
            "SELECT * FROM data_items WHERE data_id=?", (data_id,)
        ).fetchone()
    return _row_dict(updated)  # type: ignore[return-value]


def record_revision(
    data_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, Any]:
    """Record a new content version if the registered file's bytes changed."""
    with _connect() as conn:
        row = _require_scoped_write_access(
            conn, data_id, owner_id=owner_id,
            workspace_id=workspace_id, actor_id=actor_id,
        )
        path = Path(row["file_path"])
        if not path.is_file():
            raise FileNotFoundError(f"Registered file is missing: {path}")
        digest = sha256_file(path)
        size = path.stat().st_size
        if digest == row["sha256"]:
            return {"data_id": data_id, "version": row["version"],
                    "sha256": digest, "changed": False}
        next_version = int(row["version"]) + 1
        now = _now()
        conn.execute(
            """UPDATE data_items SET sha256=?, size_bytes=?, version=?, updated_at=?
               WHERE data_id=?""",
            (digest, size, next_version, now, data_id),
        )
        conn.execute(
            """INSERT INTO data_item_versions
               (data_id, version, sha256, size_bytes, file_path, changed_by, changed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (data_id, next_version, digest, size, str(path), actor_id, now),
        )
        _audit(conn, data_id, "content_revision_recorded", actor_id, {
            "version": next_version, "sha256": digest, "size_bytes": size,
        })
        return {"data_id": data_id, "version": next_version,
                "sha256": digest, "changed": True}


def approve_content_revision(
    data_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    expected_sha256: str,
) -> dict[str, Any]:
    """Approve changed local bytes as the next revision for the scoped owner."""
    if not all(isinstance(value, str) and value.strip() for value in
               (data_id, owner_id, workspace_id, actor_id, expected_sha256)):
        raise ValueError("data_id, owner_id, workspace_id, actor_id and expected_sha256 are required")
    with _connect() as conn:
        row = conn.execute(
            """SELECT * FROM data_items
               WHERE data_id=? AND owner_id=? AND workspace_id=?""",
            (data_id, owner_id, workspace_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"Unknown governed Data ID: {data_id}")
        if row["sha256"] != expected_sha256:
            raise ValueError("Governance revision changed; refresh reconciliation before approval")
        path = Path(row["file_path"])
        if not path.is_file():
            raise FileNotFoundError("Governed source file is missing")
        digest = sha256_file(path)
        size = path.stat().st_size
        if digest == row["sha256"]:
            return {
                "data_id": data_id,
                "version": row["version"],
                "sha256": digest,
                "changed": False,
            }
        next_version = int(row["version"]) + 1
        now = _now()
        conn.execute(
            """UPDATE data_items SET sha256=?, size_bytes=?, version=?, updated_at=?
               WHERE data_id=? AND owner_id=? AND workspace_id=?""",
            (digest, size, next_version, now, data_id, owner_id, workspace_id),
        )
        conn.execute(
            """INSERT INTO data_item_versions
               (data_id, version, sha256, size_bytes, file_path, changed_by, changed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (data_id, next_version, digest, size, str(path), actor_id, now),
        )
        _audit(conn, data_id, "content_revision_approved", actor_id, {
            "version": next_version,
            "previous_sha256": row["sha256"],
            "sha256": digest,
            "size_bytes": size,
        })
        return {
            "data_id": data_id,
            "version": next_version,
            "sha256": digest,
            "changed": True,
        }


def set_classification(
    data_id: str,
    classification: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, Any]:
    if classification not in CLASSIFICATIONS:
        raise ValueError(f"Unsupported classification: {classification}")
    with _connect() as conn:
        row = _require_scoped_write_access(
            conn, data_id, owner_id=owner_id,
            workspace_id=workspace_id, actor_id=actor_id,
        )
        previous = row["classification"]
        conn.execute("UPDATE data_items SET classification=?, updated_at=? WHERE data_id=?",
                     (classification, _now(), data_id))
        _audit(conn, data_id, "classification_changed", actor_id,
               {"from": previous, "to": classification})
        updated = conn.execute("SELECT * FROM data_items WHERE data_id=?", (data_id,)).fetchone()
    return _row_dict(updated)  # type: ignore[return-value]


def set_permissions(
    data_id: str,
    permissions: dict[str, Any],
    *,
    actor_id: str,
) -> dict[str, Any]:
    if not isinstance(data_id, str) or not data_id.strip():
        raise ValueError("data_id is required")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if not isinstance(permissions, dict):
        raise ValueError("permissions must be a dictionary")

    with _connect() as conn:
        row = conn.execute(
            "SELECT owner_id FROM data_items WHERE data_id=?",
            (data_id,),
        ).fetchone()

        if row is None:
            raise KeyError(f"Unknown Data ID: {data_id}")

        if row["owner_id"] != actor_id:
            raise PermissionError(
                "Only the data owner can change permissions"
            )

        conn.execute(
            """UPDATE data_items
               SET permissions_json=?, updated_at=?
               WHERE data_id=?""",
            (json.dumps(permissions, sort_keys=True), _now(), data_id),
        )
        _audit(
            conn,
            data_id,
            "permissions_changed",
            actor_id,
            {"permissions": permissions},
        )
        updated = conn.execute(
            "SELECT * FROM data_items WHERE data_id=?",
            (data_id,),
        ).fetchone()

    return _row_dict(updated)  # type: ignore[return-value]


def set_training_approval(
    data_id: str,
    status: str,
    *,
    actor_id: str,
) -> dict[str, Any]:
    """Set explicit human training-data approval; new imports always start pending."""
    if status not in TRAINING_APPROVALS:
        raise ValueError(f"Unsupported training approval: {status}")
    if status == "approved" and (not isinstance(actor_id, str) or not actor_id.strip()):
        raise ValueError("An approving actor_id is required")
    with _connect() as conn:
        row = conn.execute("SELECT training_approval FROM data_items WHERE data_id=?", (data_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown Data ID: {data_id}")
        previous = row["training_approval"]
        conn.execute("UPDATE data_items SET training_approval=?, updated_at=? WHERE data_id=?",
                     (status, _now(), data_id))
        _audit(conn, data_id, "training_approval_changed", actor_id,
               {"from": previous, "to": status})
        updated = conn.execute("SELECT * FROM data_items WHERE data_id=?", (data_id,)).fetchone()
    return _row_dict(updated)  # type: ignore[return-value]


def list_versions(data_id: str) -> list[dict[str, Any]]:
    with _connect() as conn:
        exists = conn.execute("SELECT 1 FROM data_items WHERE data_id=?", (data_id,)).fetchone()
        if exists is None:
            raise KeyError(f"Unknown Data ID: {data_id}")
        rows = conn.execute(
            """SELECT version, sha256, size_bytes, file_path, changed_by, changed_at
               FROM data_item_versions WHERE data_id=? ORDER BY version""",
            (data_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def record_governance_event(
    data_id: str,
    action: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    details: Optional[dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
) -> None:
    """Append a scoped audit event, optionally enforcing an idempotent event key."""
    if not all(isinstance(value, str) and value.strip() for value in
               (data_id, action, owner_id, workspace_id, actor_id)):
        raise ValueError("data_id, action, owner_id, workspace_id and actor_id are required")
    if idempotency_key is not None and (
        not isinstance(idempotency_key, str) or not idempotency_key.strip()
        or len(idempotency_key) > 255
    ):
        raise ValueError("idempotency_key must contain 1 to 255 non-whitespace characters")
    event_details = details or {}
    details_json = json.dumps(event_details, sort_keys=True)
    with _connect() as conn:
        exists = conn.execute(
            """SELECT 1 FROM data_items
               WHERE data_id=? AND owner_id=? AND workspace_id=?""",
            (data_id, owner_id, workspace_id),
        ).fetchone()
        if exists is None:
            raise KeyError(f"Unknown governed Data ID: {data_id}")
        if idempotency_key is None:
            _audit(conn, data_id, action, actor_id, event_details)
            return
        conn.execute(
            """INSERT INTO data_item_audit
               (data_id, action, actor_id, details_json, created_at, idempotency_key)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(idempotency_key) WHERE idempotency_key IS NOT NULL
               DO NOTHING""",
            (data_id, action, actor_id, details_json, _now(), idempotency_key),
        )
        existing = conn.execute(
            """SELECT data_id, action, actor_id, details_json
               FROM data_item_audit WHERE idempotency_key=?""",
            (idempotency_key,),
        ).fetchone()
        if existing is None or (
            existing["data_id"] != data_id
            or existing["action"] != action
            or existing["actor_id"] != actor_id
            or existing["details_json"] != details_json
        ):
            raise ValueError("idempotency_key is already bound to a different governance event")


def record_reconciliation_event(
    data_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    action: str,
    actor_id: str,
    details: Optional[dict[str, Any]] = None,
) -> None:
    """Audit reconciliation actions, including orphan IDs without Governance rows."""
    if not all(isinstance(value, str) and value.strip() for value in
               (data_id, owner_id, workspace_id, action, actor_id)):
        raise ValueError("data_id, owner_id, workspace_id, action and actor_id are required")
    with _connect() as conn:
        conn.execute(
            """INSERT INTO reconciliation_audit
               (data_id, owner_id, workspace_id, action, actor_id, details_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (data_id, owner_id, workspace_id, action, actor_id,
             json.dumps(details or {}, sort_keys=True), _now()),
        )


def list_reconciliation_events(
    *,
    owner_id: str,
    workspace_id: str,
    data_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Read reconciliation audit events for the authenticated owner/workspace."""
    if not all(isinstance(value, str) and value.strip() for value in (owner_id, workspace_id)):
        raise ValueError("owner_id and workspace_id are required")
    with _connect() as conn:
        if data_id:
            rows = conn.execute(
                """SELECT data_id, action, actor_id, details_json, created_at
                   FROM reconciliation_audit
                   WHERE owner_id=? AND workspace_id=? AND data_id=?
                   ORDER BY audit_id""",
                (owner_id, workspace_id, data_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT data_id, action, actor_id, details_json, created_at
                   FROM reconciliation_audit
                   WHERE owner_id=? AND workspace_id=?
                   ORDER BY audit_id""",
                (owner_id, workspace_id),
            ).fetchall()
    return [{
        "data_id": row["data_id"],
        "action": row["action"],
        "actor_id": row["actor_id"],
        "details": json.loads(row["details_json"]),
        "created_at": row["created_at"],
    } for row in rows]


def list_audit_events(data_id: str) -> list[dict[str, Any]]:
    """Return the append-only audit trail for a registered data item."""
    with _connect() as conn:
        exists = conn.execute("SELECT 1 FROM data_items WHERE data_id=?", (data_id,)).fetchone()
        if exists is None:
            raise KeyError(f"Unknown Data ID: {data_id}")
        rows = conn.execute(
            """SELECT action, actor_id, details_json, created_at
               FROM data_item_audit WHERE data_id=? ORDER BY audit_id""",
            (data_id,),
        ).fetchall()
    return [
        {
            "action": row["action"],
            "actor_id": row["actor_id"],
            "details": json.loads(row["details_json"]),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


_PERMISSION_ACTIONS = ("read", "write", "execute", "delete")


def authorize_data_action(
    data_id: str, *, actor_id: str, workspace_id: str, action: str
) -> bool:
    """Check one explicit capability against the governed record's owner and ACL."""
    for field, value in (("data_id", data_id), ("actor_id", actor_id), ("workspace_id", workspace_id)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} is required")
    if action not in _PERMISSION_ACTIONS:
        raise ValueError(f"Unsupported permission action: {action}")
    with _connect() as conn:
        row = conn.execute(
            "SELECT owner_id, permissions_json FROM data_items WHERE data_id=? AND workspace_id=?",
            (data_id, workspace_id),
        ).fetchone()
    if row is None:
        return False
    # Ownership does not implicitly grant every capability. Owners receive
    # only the default read/write ACL; execute and delete require explicit grants.
    permissions = json.loads(row["permissions_json"])
    principals = permissions.get(action, [])
    if not isinstance(principals, list):
        return False
    return actor_id in principals
