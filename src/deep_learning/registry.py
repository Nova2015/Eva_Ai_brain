"""SQLite-backed dataset, training-job and model metadata registry."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import socket
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional
from .config import get_dataset_root, get_registry_db_path
from .path_security import _is_unsafe_path_entry, validate_path
from .secure_fs import (
    FileIdentity,
    IdentityMismatchError,
    SecureFilesystemError,
)
from .storage import SecureStorageDirectory, dataset_relative_path, open_dataset_storage





def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_eva_id(value: Any, prefix: str) -> bool:
    """Validate EVA IDs with a fixed prefix and 32 uppercase hex characters."""
    return (
        isinstance(value, str)
        and len(value) == len(prefix) + 32
        and value.startswith(prefix)
        and all(c in "0123456789ABCDEF" for c in value[len(prefix):])
    )


def _process_start_time(pid: int) -> float | None:
    """Return OS process creation time; None means liveness cannot be verified."""
    try:
        import psutil
        return float(psutil.Process(pid).create_time())
    except Exception:
        return None


def _is_recorded_process_alive(pid: int, expected_start_time: float) -> bool | None:
    """True=recorded process alive, False=dead/PID reused, None=unknown."""
    try:
        pid = int(pid)
        expected_start_time = float(expected_start_time)
    except (TypeError, ValueError, OverflowError):
        return None
    if pid <= 0 or not math.isfinite(expected_start_time) or expected_start_time <= 0:
        return None
    try:
        import psutil
    except ImportError:
        return None
    try:
        process = psutil.Process(pid)
        actual_start_time = float(process.create_time())
        return abs(actual_start_time - expected_start_time) <= 1.5
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, psutil.ZombieProcess):
        return None
    except Exception:
        return None


def _parse_utc(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


class DeepLearningRegistry:
    SQLITE_APPLICATION_ID = 1163282756  # ASCII EVA registry identifier
    _REGISTRY_TABLES = {
        'dl_datasets', 'dl_training_jobs', 'dl_models',
        'dl_artifact_cleanup_claims', 'dl_model_lifecycle_events', 'dl_gpu_queue',
        'agent_jobs', 'agent_approval_audit', 'agent_permission_denials',
        'agent_file_operation_audit',
    }

    def __init__(self, db_path: str | os.PathLike[str] | None = None):
        configured_path = Path(
            db_path if db_path is not None else get_registry_db_path()
        ).expanduser()
        if not configured_path.is_absolute():
            configured_path = Path.cwd() / configured_path
        if configured_path.name in {"", ".", ".."}:
            raise SecureFilesystemError("Registry database path must name a file.")

        self.db_path = configured_path
        # Pin and validate the registry directory before SQLite is allowed to
        # create or open anything. SQLite's own VFS remains path-based, so the
        # private directory and identity checks are defense-in-depth rather
        # than a claim of protection from a same-user process racing the path.
        self._storage = SecureStorageDirectory(
            self.db_path.parent, create_missing=True
        )
        self._closed = False
        self._initialized = False
        try:
            try:
                # Exclusive creation is the primary existence check: it never
                # follows a pre-existing symlink and never truncates a database.
                self._db_identity = self._storage.create_file_exclusive(
                    self.db_path.name
                )
            except FileExistsError:
                # Existing or concurrently-created entry: open without
                # following links and require a regular file identity.
                self._db_identity = self._storage.file_identity(
                    self.db_path.name
                )
            validated_identity = self._storage.validate_private_file(
                self.db_path.name
            )
            if validated_identity != self._db_identity:
                raise SecureFilesystemError(
                    "Registry database identity changed during permission validation."
                )
            self.initialize()
            self._initialized = True
        except BaseException:
            self._storage.close()
            raise

    def close(self) -> None:
        """Release the pinned registry directory handle."""
        if not self._closed:
            self._storage.close()
            self._closed = True

    def __enter__(self) -> "DeepLearningRegistry":
        if self._closed:
            raise SecureFilesystemError("Registry is closed.")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _assert_database_identity_and_permissions(self, *, phase: str) -> None:
        """Revalidate the pinned database file and its private access policy."""
        try:
            identity = self._storage.validate_private_file(self.db_path.name)
        except FileNotFoundError as exc:
            raise SecureFilesystemError(
                f"Registry database is missing {phase}."
            ) from exc
        if identity != self._db_identity:
            raise SecureFilesystemError(
                f"Registry database identity or permissions changed {phase}."
            )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        # mode=rw prevents SQLite from silently recreating a database that was
        # removed after secure bootstrap. as_uri() correctly quotes spaces and
        # platform-specific path characters. Recheck both identity and access
        # policy around each path-based SQLite open.
        if self._closed:
            raise SecureFilesystemError("Registry is closed.")
        self._assert_database_identity_and_permissions(phase="before SQLite open")
        conn = sqlite3.connect(
            self.db_path.as_uri() + "?mode=rw", uri=True, timeout=30
        )
        try:
            self._assert_database_identity_and_permissions(phase="during SQLite open")
            conn.row_factory = sqlite3.Row
            if self._initialized:
                application_id = int(conn.execute('PRAGMA application_id').fetchone()[0])
                if application_id != self.SQLITE_APPLICATION_ID:
                    raise SecureFilesystemError('Registry SQLite application_id changed or is invalid.')
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(journal_mode).lower() != "delete":
                raise SecureFilesystemError(
                    "Registry requires SQLite DELETE journal mode; "
                    f"found {journal_mode!r}."
                )
            # Do not allow schema objects in a user-controlled database to
            # invoke application-defined functions through trusted schema.
            conn.execute("PRAGMA trusted_schema=OFF")
            trusted_schema = conn.execute("PRAGMA trusted_schema").fetchone()[0]
            if int(trusted_schema) != 0:
                raise SecureFilesystemError(
                    "Registry requires SQLite trusted_schema=OFF."
                )
            # Overwrite deleted cell content where SQLite supports it. This
            # reduces recovery of removed metadata from free database pages.
            conn.execute("PRAGMA secure_delete=ON")
            secure_delete = conn.execute("PRAGMA secure_delete").fetchone()[0]
            if int(secure_delete) != 1:
                raise SecureFilesystemError(
                    "Registry requires SQLite secure_delete=ON."
                )
            # Keep SQLite temporary tables and sort structures in memory
            # rather than creating temporary files that may contain private
            # dataset or job metadata.
            conn.execute("PRAGMA temp_store=MEMORY")
            temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]
            if int(temp_store) != 2:
                raise SecureFilesystemError(
                    "Registry requires SQLite temp_store=MEMORY."
                )
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self.connect() as conn:
            application_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
            if application_id not in (0, self.SQLITE_APPLICATION_ID):
                raise SecureFilesystemError(
                    "SQLite database belongs to a different application."
                )
            existing_tables = {
                row["name"] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            unexpected_tables = existing_tables - self._REGISTRY_TABLES
            if unexpected_tables:
                names = ", ".join(sorted(unexpected_tables))
                raise SecureFilesystemError(
                    f"SQLite database contains non-EVA tables: {names}."
                )
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS dl_datasets (
                    dataset_id TEXT PRIMARY KEY, data_id TEXT NOT NULL UNIQUE,
                    owner_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                    file_name TEXT NOT NULL, file_path TEXT NOT NULL,
                    file_type TEXT NOT NULL, size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL, classification TEXT NOT NULL,
                    source_version INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL, created_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_dl_dataset_scope
                    ON dl_datasets(owner_id, workspace_id, created_at);
                CREATE TABLE IF NOT EXISTS dl_training_jobs (
                    job_id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL,
                    data_id TEXT NOT NULL, owner_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL, status TEXT NOT NULL,
                    stage TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0,
                    selected_device TEXT NOT NULL, execution_environment TEXT NOT NULL,
                    error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    worker_token TEXT, worker_hostname TEXT, worker_pid INTEGER,
                    worker_process_started_at REAL, heartbeat_at TEXT,
                    FOREIGN KEY(dataset_id) REFERENCES dl_datasets(dataset_id)
                );
                CREATE INDEX IF NOT EXISTS idx_dl_jobs_scope
                    ON dl_training_jobs(owner_id, workspace_id, created_at);
                CREATE TABLE IF NOT EXISTS dl_models (
                    model_id TEXT NOT NULL, version INTEGER NOT NULL,
                    dataset_id TEXT NOT NULL, data_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                    model_family TEXT NOT NULL, task_type TEXT NOT NULL,
                    artifact_path TEXT NOT NULL, metrics_json TEXT NOT NULL,
                    preprocessing_json TEXT NOT NULL, status TEXT NOT NULL,
                    created_at TEXT NOT NULL, approved_by TEXT, approved_at TEXT,
                    PRIMARY KEY(model_id, version)
                );
                CREATE TABLE IF NOT EXISTS dl_model_lifecycle_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    model_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    owner_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    previous_status TEXT NOT NULL,
                    new_status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dl_model_lifecycle_scope
                    ON dl_model_lifecycle_events(model_id, owner_id, workspace_id, created_at);
                CREATE TABLE IF NOT EXISTS dl_artifact_cleanup_claims (
                    model_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    job_id TEXT NOT NULL,
                    dataset_id TEXT NOT NULL,
                    artifact_path TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'claimed',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_error TEXT,
                    PRIMARY KEY(model_id, version)
                );
                CREATE TABLE IF NOT EXISTS dl_gpu_queue (
                    ticket_id TEXT PRIMARY KEY,
                    workload TEXT NOT NULL CHECK (
                        workload IN ('interactive_inference', 'rag_inference', 'background_training')
                    ),
                    priority INTEGER NOT NULL CHECK (priority IN (0, 1, 2)),
                    created_at TEXT NOT NULL,
                    hostname TEXT NOT NULL,
                    process_id INTEGER NOT NULL,
                    process_started_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dl_gpu_queue_order
                    ON dl_gpu_queue(priority, created_at, ticket_id);
                CREATE TABLE IF NOT EXISTS agent_jobs (
                    job_id TEXT PRIMARY KEY,
                    task TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    status TEXT NOT NULL,
                    pending_json TEXT NOT NULL DEFAULT '[]',
                    approved INTEGER,
                    counts_json TEXT NOT NULL DEFAULT '{}',
                    log_json TEXT NOT NULL DEFAULT '[]',
                    error_code TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_agent_jobs_status_updated
                    ON agent_jobs(status, updated_at);
                CREATE TABLE IF NOT EXISTS agent_approval_audit (
                    event_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    decision INTEGER NOT NULL CHECK (decision IN (0, 1)),
                    actor_id TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES agent_jobs(job_id)
                );
                CREATE INDEX IF NOT EXISTS idx_agent_approval_audit_job_time
                    ON agent_approval_audit(job_id, recorded_at, event_id);
                CREATE TRIGGER IF NOT EXISTS agent_approval_audit_no_update
                    BEFORE UPDATE ON agent_approval_audit
                    BEGIN SELECT RAISE(ABORT, 'approval audit is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS agent_approval_audit_no_delete
                    BEFORE DELETE ON agent_approval_audit
                    BEGIN SELECT RAISE(ABORT, 'approval audit is append-only'); END;
                CREATE TABLE IF NOT EXISTS agent_permission_denials (
                    event_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    required_permissions_json TEXT NOT NULL,
                    missing_permissions_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES agent_jobs(job_id)
                );
                CREATE INDEX IF NOT EXISTS idx_agent_permission_denials_job_time
                    ON agent_permission_denials(job_id, recorded_at, event_id);
                CREATE TRIGGER IF NOT EXISTS agent_permission_denials_no_update
                    BEFORE UPDATE ON agent_permission_denials
                    BEGIN SELECT RAISE(ABORT, 'permission denial audit is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS agent_permission_denials_no_delete
                    BEFORE DELETE ON agent_permission_denials
                    BEGIN SELECT RAISE(ABORT, 'permission denial audit is append-only'); END;
                CREATE TABLE IF NOT EXISTS agent_file_operation_audit (
                    event_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    operation TEXT NOT NULL CHECK (operation IN ('delete', 'restore')),
                    backup_id TEXT NOT NULL CHECK (length(backup_id) = 32),
                    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
                    outcome TEXT NOT NULL CHECK (outcome IN ('attempted', 'completed')),
                    recorded_at TEXT NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES agent_jobs(job_id)
                );
                CREATE INDEX IF NOT EXISTS idx_agent_file_audit_job_time
                    ON agent_file_operation_audit(job_id, recorded_at, event_id);
                CREATE TRIGGER IF NOT EXISTS agent_file_operation_audit_no_update
                    BEFORE UPDATE ON agent_file_operation_audit
                    BEGIN SELECT RAISE(ABORT, 'file operation audit is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS agent_file_operation_audit_no_delete
                    BEFORE DELETE ON agent_file_operation_audit
                    BEGIN SELECT RAISE(ABORT, 'file operation audit is append-only'); END;
            """)
            # Additive, idempotent migration for databases created by older builds.
            agent_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(agent_jobs)").fetchall()
            }
            if "owner_actor_id" not in agent_columns:
                # Existing jobs were created under the legacy shared-key model.
                conn.execute(
                    "ALTER TABLE agent_jobs ADD COLUMN owner_actor_id TEXT "
                    "NOT NULL DEFAULT 'legacy_shared_agent_api_key'"
                )
            existing_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(dl_training_jobs)").fetchall()
            }
            lease_columns = {
                "worker_token": "TEXT",
                "worker_hostname": "TEXT",
                "worker_pid": "INTEGER",
                "worker_process_started_at": "REAL",
                "heartbeat_at": "TEXT",
            }
            for column_name, column_type in lease_columns.items():
                if column_name not in existing_columns:
                    conn.execute(
                        f"ALTER TABLE dl_training_jobs ADD COLUMN {column_name} {column_type}"
                    )
            model_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(dl_models)").fetchall()
            }
            for column_name in ("approved_by", "approved_at"):
                if column_name not in model_columns:
                    conn.execute(f"ALTER TABLE dl_models ADD COLUMN {column_name} TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dl_jobs_worker_heartbeat "
                "ON dl_training_jobs(status, heartbeat_at)"
            )
            conn.execute(f"PRAGMA application_id={self.SQLITE_APPLICATION_ID}")
            stored_application_id = int(
                conn.execute("PRAGMA application_id").fetchone()[0]
            )
            if stored_application_id != self.SQLITE_APPLICATION_ID:
                raise SecureFilesystemError(
                    "Could not persist the EVA registry SQLite application_id."
                )

    def create_agent_job(
        self, job_id: str, task: str, workspace: str, *,
        owner_actor_id: str = "legacy_shared_agent_api_key"
    ) -> None:
        """Persist private local-agent job input and its authenticated owner."""
        if not isinstance(job_id, str) or not job_id or len(job_id) > 128:
            raise ValueError("Invalid agent job ID.")
        if not isinstance(task, str) or not task.strip() or len(task) > 20000:
            raise ValueError("Invalid agent task.")
        if not isinstance(workspace, str) or not workspace or len(workspace) > 4096:
            raise ValueError("Invalid agent workspace.")
        if (not isinstance(owner_actor_id, str) or not owner_actor_id.strip()
                or len(owner_actor_id) > 128):
            raise ValueError("Invalid agent owner identity.")
        owner_actor_id = owner_actor_id.strip()
        now = _now()
        with self.connect() as conn:
            total = int(conn.execute(
                "SELECT COUNT(*) FROM agent_jobs"
            ).fetchone()[0])
            prune_count = max(0, total + 1 - 100)
            if prune_count:
                terminal = conn.execute(
                    "SELECT job_id FROM agent_jobs "
                    "WHERE status NOT IN ('running', 'waiting_approval', 'approval_received') "
                    "AND NOT EXISTS (SELECT 1 FROM agent_approval_audit a "
                    "WHERE a.job_id = agent_jobs.job_id) "
                    "AND NOT EXISTS (SELECT 1 FROM agent_permission_denials d "
                    "WHERE d.job_id = agent_jobs.job_id) "                    "AND NOT EXISTS (SELECT 1 FROM agent_file_operation_audit f "
                    "WHERE f.job_id = agent_jobs.job_id) "
                    "ORDER BY updated_at ASC, job_id ASC LIMIT ?",
                    (prune_count,),
                ).fetchall()
                if len(terminal) < prune_count:
                    raise RuntimeError("Agent job registry is full of active jobs.")
                conn.executemany(
                    "DELETE FROM agent_jobs WHERE job_id = ?",
                    [(row["job_id"],) for row in terminal],
                )
            conn.execute(
                "INSERT INTO agent_jobs "
                "(job_id, task, workspace, status, created_at, updated_at, owner_actor_id) "
                "VALUES (?, ?, ?, 'running', ?, ?, ?)",
                (job_id, task, workspace, now, now, owner_actor_id),
            )

    def update_agent_job(
        self, job_id: str, *, status: str,
        pending: list[dict[str, Any]] | None = None,
        approved: bool | None = None,
        counts: dict[str, int] | None = None,
        log: list[str] | None = None,
        error_code: str | None = None,
    ) -> None:
        """Atomically persist the latest agent job state and bounded diagnostics."""
        if status not in {
            "running", "waiting_approval", "approval_received",
            "approval_timeout", "permission_denied", "done", "interrupted", "error",
        }:
            raise ValueError("Invalid agent job status.")
        if pending is not None and (
            not isinstance(pending, list) or len(pending) > 100
            or any(not isinstance(item, dict) for item in pending)
        ):
            raise ValueError("Invalid pending agent actions.")
        if counts is not None and (
            not isinstance(counts, dict) or len(counts) > 200
            or any(not isinstance(k, str) or not isinstance(v, int) or v < 0
                   for k, v in counts.items())
        ):
            raise ValueError("Invalid agent event counts.")
        if log is not None and (
            not isinstance(log, list) or len(log) > 50
            or any(not isinstance(item, str) or len(item) > 500 for item in log)
        ):
            raise ValueError("Invalid agent event log.")
        values: dict[str, Any] = {"status": status, "updated_at": _now()}
        if pending is not None:
            values["pending_json"] = json.dumps(pending, ensure_ascii=False)
        if approved is not None:
            if not isinstance(approved, bool):
                raise ValueError("Approval decision must be boolean.")
            values["approved"] = int(approved)
        if counts is not None:
            values["counts_json"] = json.dumps(counts, ensure_ascii=False)
        if log is not None:
            values["log_json"] = json.dumps(log[-50:], ensure_ascii=False)
        if error_code is not None:
            if not isinstance(error_code, str) or len(error_code) > 128:
                raise ValueError("Invalid agent error code.")
            values["error_code"] = error_code
        assignments = ", ".join(f"{name} = ?" for name in values)
        with self.connect() as conn:
            cursor = conn.execute(
                f"UPDATE agent_jobs SET {assignments} WHERE job_id = ?",
                (*values.values(), job_id),
            )
            if cursor.rowcount != 1:
                raise KeyError("Agent job not found.")

    def append_agent_approval_event(
        self, job_id: str, *, decision: bool, actor_id: str
    ) -> dict[str, Any]:
        """Append an immutable approval decision without storing action payloads."""
        if not isinstance(job_id, str) or not job_id or len(job_id) > 128:
            raise ValueError("Invalid agent job ID.")
        if not isinstance(decision, bool):
            raise ValueError("Approval decision must be boolean.")
        if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 256:
            raise ValueError("Approval actor identity is required.")
        event = {
            "event_id": uuid.uuid4().hex,
            "job_id": job_id,
            "decision": decision,
            "actor_id": actor_id.strip(),
            "recorded_at": _now(),
        }
        with self.connect() as conn:
            job = conn.execute(
                "SELECT owner_actor_id FROM agent_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job is None or job["owner_actor_id"] != event["actor_id"]:
                raise PermissionError("Approval audit job owner mismatch.")
            conn.execute(
                "INSERT INTO agent_approval_audit "
                "(event_id, job_id, decision, actor_id, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (event["event_id"], job_id, int(decision),
                 event["actor_id"], event["recorded_at"]),
            )
        return event

    def append_agent_permission_denial(
        self, job_id: str, *, actor_id: str,
        required_permissions: list[str], missing_permissions: list[str],
    ) -> dict[str, Any]:
        """Persist a minimal immutable permission-denial event without action payloads."""
        if not isinstance(job_id, str) or not job_id or len(job_id) > 128:
            raise ValueError("Invalid agent job ID.")
        if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 128:
            raise ValueError("Permission denial actor identity is required.")
        allowed = {"read", "write", "execute", "delete"}
        for label, values in (
            ("required", required_permissions), ("missing", missing_permissions)
        ):
            if (not isinstance(values, list) or not values
                    or any(not isinstance(value, str) or value not in allowed for value in values)
                    or len(set(values)) != len(values)):
                raise ValueError(f"Invalid {label} permission list.")
        if not set(missing_permissions) <= set(required_permissions):
            raise ValueError("Missing permissions must be a subset of required permissions.")
        event = {
            "event_id": uuid.uuid4().hex,
            "job_id": job_id,
            "actor_id": actor_id.strip(),
            "required_permissions": sorted(required_permissions),
            "missing_permissions": sorted(missing_permissions),
            "recorded_at": _now(),
        }
        with self.connect() as conn:
            owner = conn.execute(
                "SELECT owner_actor_id FROM agent_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if owner is None or owner["owner_actor_id"] != event["actor_id"]:
                raise PermissionError("Permission denial job owner mismatch.")
            conn.execute(
                """INSERT INTO agent_permission_denials
                   (event_id, job_id, actor_id, required_permissions_json,
                    missing_permissions_json, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (event["event_id"], job_id, event["actor_id"],
                 json.dumps(event["required_permissions"]),
                 json.dumps(event["missing_permissions"]), event["recorded_at"]),
            )
        return event

    def list_agent_permission_denials(self, job_id: str) -> list[dict[str, Any]]:
        """List minimal immutable permission-denial events for one agent job."""
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT event_id, job_id, actor_id, required_permissions_json,
                          missing_permissions_json, recorded_at
                   FROM agent_permission_denials WHERE job_id = ?
                   ORDER BY recorded_at, event_id""",
                (job_id,),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"], "job_id": row["job_id"],
                "actor_id": row["actor_id"],
                "required_permissions": json.loads(row["required_permissions_json"]),
                "missing_permissions": json.loads(row["missing_permissions_json"]),
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        ]

    def append_agent_file_operation_audit(
        self, job_id: str, *, actor_id: str, operation: str,
        backup_id: str, sha256: str, outcome: str,
    ) -> dict[str, Any]:
        """Append minimal file-operation metadata for the authenticated job owner."""
        import re
        if not isinstance(job_id, str) or not job_id or len(job_id) > 128:
            raise ValueError("Invalid agent job ID.")
        if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 128:
            raise ValueError("File audit actor identity is required.")
        if operation not in {"delete", "restore"}:
            raise ValueError("Invalid file audit operation.")
        if outcome not in {"attempted", "completed"}:
            raise ValueError("Invalid file audit outcome.")
        if not isinstance(backup_id, str) or not re.fullmatch(r"[0-9a-f]{32}", backup_id):
            raise ValueError("Invalid file audit backup ID.")
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("Invalid file audit SHA-256.")
        actor_id = actor_id.strip()
        event = {
            "event_id": uuid.uuid4().hex, "job_id": job_id,
            "actor_id": actor_id, "operation": operation,
            "backup_id": backup_id, "sha256": sha256,
            "outcome": outcome, "recorded_at": _now(),
        }
        with self.connect() as conn:
            owner = conn.execute(
                "SELECT owner_actor_id FROM agent_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if owner is None or owner["owner_actor_id"] != actor_id:
                raise PermissionError("File audit job owner mismatch.")
            conn.execute(
                """INSERT INTO agent_file_operation_audit
                   (event_id, job_id, actor_id, operation, backup_id, sha256,
                    outcome, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (event["event_id"], job_id, actor_id, operation, backup_id,
                 sha256, outcome, event["recorded_at"]),
            )
        return event

    def list_agent_file_operation_audit(
        self, job_id: str, *, owner_actor_id: str
    ) -> list[dict[str, Any]]:
        """Return file-operation events only when the caller owns the job."""
        if not isinstance(owner_actor_id, str) or not owner_actor_id.strip():
            raise ValueError("File audit owner identity is required.")
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT f.event_id, f.job_id, f.actor_id, f.operation,
                          f.backup_id, f.sha256, f.outcome, f.recorded_at
                   FROM agent_file_operation_audit f
                   JOIN agent_jobs j ON j.job_id = f.job_id
                   WHERE f.job_id = ? AND j.owner_actor_id = ?
                   ORDER BY f.recorded_at, f.event_id""",
                (job_id, owner_actor_id.strip()),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_agent_approval(
        self, job_id: str, *, decision: bool, actor_id: str
    ) -> dict[str, Any]:
        """Atomically persist the approval state and its immutable audit event."""
        if not isinstance(job_id, str) or not job_id or len(job_id) > 128:
            raise ValueError("Invalid agent job ID.")
        if not isinstance(decision, bool):
            raise ValueError("Approval decision must be boolean.")
        if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id) > 256:
            raise ValueError("Approval actor identity is required.")

        event = {
            "event_id": uuid.uuid4().hex,
            "job_id": job_id,
            "decision": decision,
            "actor_id": actor_id.strip(),
            "recorded_at": _now(),
        }
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "UPDATE agent_jobs SET status='approval_received', approved=?, updated_at=? "
                "WHERE job_id=? AND owner_actor_id=? AND status='waiting_approval'",
                (int(decision), event["recorded_at"], job_id, event["actor_id"]),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Agent job is not awaiting approval.")
            conn.execute(
                "INSERT INTO agent_approval_audit "
                "(event_id, job_id, decision, actor_id, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (event["event_id"], job_id, int(decision),
                 event["actor_id"], event["recorded_at"]),
            )
        return event

    def list_agent_approval_events(self, job_id: str) -> list[dict[str, Any]]:
        """List immutable approval decisions for one durable agent job."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT event_id, job_id, decision, actor_id, recorded_at "
                "FROM agent_approval_audit WHERE job_id = ? "
                "ORDER BY recorded_at, event_id",
                (job_id,),
            ).fetchall()
        return [
            {**dict(row), "decision": bool(row["decision"])}
            for row in rows
        ]

    def get_agent_job(
        self, job_id: str, *, owner_actor_id: str | None = None
    ) -> dict[str, Any] | None:
        """Read one persisted agent job, optionally enforcing its owner."""
        with self.connect() as conn:
            if owner_actor_id is None:
                row = conn.execute(
                    "SELECT * FROM agent_jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM agent_jobs WHERE job_id = ? AND owner_actor_id = ?",
                    (job_id, owner_actor_id),
                ).fetchone()
        if row is None:
            return None
        result = dict(row)
        for field, default in (
            ("pending_json", []), ("counts_json", {}), ("log_json", [])
        ):
            try:
                result[field.removesuffix("_json")] = json.loads(result.pop(field))
            except (TypeError, ValueError):
                result[field.removesuffix("_json")] = default
        if result.get("approved") is not None:
            result["approved"] = bool(result["approved"])
        return result

    def recover_interrupted_agent_jobs(self) -> int:
        """Fail closed after restart: pending approvals are never auto-resumed."""
        now = _now()
        with self.connect() as conn:
            cursor = conn.execute(
                "UPDATE agent_jobs SET status='interrupted', pending_json='[]', "
                "approved=0, error_code='service_restart', updated_at=? "
                "WHERE status IN ('running', 'waiting_approval', 'approval_received')",
                (now,),
            )
            return int(cursor.rowcount)

    def create_dataset(self, *, data_id: str, owner_id: str, workspace_id: str,
                       file_name: str, file_path: str, file_type: str,
                       size_bytes: int, sha256: str, classification: str,
                       source_version: int = 1, metadata: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        item = {
            "dataset_id": f"EVA-DSET-{uuid.uuid4().hex.upper()}",
            "data_id": data_id, "owner_id": owner_id, "workspace_id": workspace_id,
            "file_name": file_name, "file_path": file_path, "file_type": file_type,
            "size_bytes": int(size_bytes), "sha256": sha256,
            "classification": classification, "source_version": int(source_version),
            "status": "awaiting_training_approval", "created_at": _now(),
            "metadata_json": json.dumps(metadata or {}, sort_keys=True),
        }
        with self.connect() as conn:
            conn.execute("""INSERT INTO dl_datasets
                (dataset_id,data_id,owner_id,workspace_id,file_name,file_path,file_type,
                 size_bytes,sha256,classification,source_version,status,created_at,metadata_json)
                VALUES (:dataset_id,:data_id,:owner_id,:workspace_id,:file_name,:file_path,
                 :file_type,:size_bytes,:sha256,:classification,:source_version,:status,
                 :created_at,:metadata_json)""", item)
        return self._public_dataset(item)

    @staticmethod
    def _public_dataset(row: dict[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result.pop("file_path", None)
        raw = result.pop("metadata_json", "{}")
        result["metadata"] = json.loads(raw) if isinstance(raw, str) else raw
        return result

    def get_dataset(self, dataset_id: str, *, owner_id: str, workspace_id: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("""SELECT * FROM dl_datasets
                WHERE dataset_id=? AND owner_id=? AND workspace_id=?""",
                (dataset_id, owner_id, workspace_id)).fetchone()
        return dict(row) if row else None

    def list_datasets(self, *, owner_id: str, workspace_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("""SELECT * FROM dl_datasets
                WHERE owner_id=? AND workspace_id=? ORDER BY created_at DESC""",
                (owner_id, workspace_id)).fetchall()
        return [self._public_dataset(dict(row)) for row in rows]

    def approve_dataset(self, dataset_id: str, *, owner_id: str, workspace_id: str,
                        device: str, environment: str = "local") -> dict[str, Any]:
        now = _now()
        with self.connect() as conn:
            row = conn.execute("""SELECT * FROM dl_datasets
                WHERE dataset_id=? AND owner_id=? AND workspace_id=?""",
                (dataset_id, owner_id, workspace_id)).fetchone()
            if row is None:
                raise KeyError("Dataset not found")
            if row["status"] not in {"awaiting_training_approval", "prepared", "reviewed", "approved"}:
                raise ValueError("Dataset is not eligible for training")
            conn.execute("UPDATE dl_datasets SET status='approved' WHERE dataset_id=?", (dataset_id,))
            existing = conn.execute("""SELECT * FROM dl_training_jobs
                WHERE dataset_id=? AND owner_id=? AND workspace_id=? AND status IN ('queued','running')
                ORDER BY created_at DESC LIMIT 1""", (dataset_id, owner_id, workspace_id)).fetchone()
            if existing:
                return self._public_job(dict(existing))
            job = {
                "job_id": f"EVA-DL-JOB-{uuid.uuid4().hex.upper()}",
                "dataset_id": dataset_id, "data_id": row["data_id"],
                "owner_id": owner_id, "workspace_id": workspace_id,
                "status": "queued", "stage": "queued_for_training_worker",
                "progress": 0.0, "selected_device": device,
                "execution_environment": environment, "error_code": None,
                "created_at": now, "updated_at": now, "metadata_json": "{}",
            }
            conn.execute("""INSERT INTO dl_training_jobs
                (job_id,dataset_id,data_id,owner_id,workspace_id,status,stage,progress,
                 selected_device,execution_environment,error_code,created_at,updated_at,metadata_json)
                VALUES (:job_id,:dataset_id,:data_id,:owner_id,:workspace_id,:status,:stage,:progress,
                 :selected_device,:execution_environment,:error_code,:created_at,:updated_at,:metadata_json)""", job)
        return job

    @staticmethod
    def _public_job(row: dict[str, Any]) -> dict[str, Any]:
        item = dict(row)
        item.pop("metadata_json", None)
        for internal_field in (
            "worker_token", "worker_hostname", "worker_pid",
            "worker_process_started_at", "heartbeat_at",
        ):
            item.pop(internal_field, None)
        return item

    def get_job(self, job_id: str, *, owner_id: str, workspace_id: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("""SELECT * FROM dl_training_jobs
                WHERE job_id=? AND owner_id=? AND workspace_id=?""",
                (job_id, owner_id, workspace_id)).fetchone()
        if not row:
            return None
        return self._public_job(dict(row))

    def update_dataset_metadata(self, dataset_id: str, *, owner_id: str,
                                workspace_id: str, updates: dict[str, Any],
                                status: str | None = None) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("""SELECT * FROM dl_datasets
                WHERE dataset_id=? AND owner_id=? AND workspace_id=?""",
                (dataset_id, owner_id, workspace_id)).fetchone()
            if row is None:
                raise KeyError("Dataset not found")
            metadata = json.loads(row["metadata_json"] or "{}")
            metadata.update(updates)
            next_status = status or row["status"]
            conn.execute("UPDATE dl_datasets SET metadata_json=?, status=? WHERE dataset_id=?",
                         (json.dumps(metadata, sort_keys=True), next_status, dataset_id))
            updated = conn.execute("SELECT * FROM dl_datasets WHERE dataset_id=?", (dataset_id,)).fetchone()
        return self._public_dataset(dict(updated))

    def claim_job(self, job_id: str, *, owner_id: str, workspace_id: str,
                  worker_token: str | None = None) -> bool:
        """Atomically claim a queued job and bind it to this OS worker process."""
        token = worker_token or uuid.uuid4().hex
        pid = os.getpid()
        process_started_at = _process_start_time(pid)
        now = _now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT job_id FROM dl_training_jobs WHERE status='running' AND job_id<>? LIMIT 1",
                (job_id,),
            ).fetchone()
            if active is not None:
                return False
            cursor = conn.execute(
                """UPDATE dl_training_jobs
                   SET status='running', stage='validating', progress=2, updated_at=?,
                       worker_token=?, worker_hostname=?, worker_pid=?,
                       worker_process_started_at=?, heartbeat_at=?
                   WHERE job_id=? AND owner_id=? AND workspace_id=? AND status='queued'""",
                (now, token, socket.gethostname(), pid, process_started_at, now,
                 job_id, owner_id, workspace_id),
            )
            return cursor.rowcount == 1

    def get_worker_lease(self, job_id: str) -> Optional[dict[str, Any]]:
        """Return worker lease details for internal worker code only."""
        with self.connect() as conn:
            row = conn.execute(
                """SELECT worker_token, worker_hostname, worker_pid,
                          worker_process_started_at, heartbeat_at, status
                   FROM dl_training_jobs WHERE job_id=?""",
                (job_id,),
            ).fetchone()
        return dict(row) if row else None

    def heartbeat_job(self, job_id: str, *, worker_token: str) -> bool:
        """Refresh a running job lease only when the caller still owns its token."""
        now = _now()
        with self.connect() as conn:
            cursor = conn.execute(
                """UPDATE dl_training_jobs SET heartbeat_at=?, updated_at=?
                   WHERE job_id=? AND status='running' AND worker_token=?""",
                (now, now, job_id, worker_token),
            )
            return cursor.rowcount == 1


    def record_artifact_intent(
        self, job_id: str, *, owner_id: str, workspace_id: str,
        dataset_id: str, model_id: str, version: int, artifact_path: str,
    ) -> None:
        """Persist the exact artifact target atomically before the worker writes it."""
        if not _is_valid_eva_id(model_id, "EVA-MODEL-"):
            raise ValueError("Invalid model ID for artifact intent")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("Artifact version must be a positive integer")
        if not _is_valid_eva_id(dataset_id, "EVA-DSET-"):
            raise ValueError("Invalid dataset ID for artifact intent")
        if not isinstance(artifact_path, str) or not artifact_path:
            raise ValueError("Invalid artifact path")

        expected_name = f"{model_id}_v{version}.json"
        try:
            configured_root = validate_path(get_dataset_root(), directory=True)
            processed_dir = validate_path(configured_root / "processed", directory=True)
            dataset_dir = validate_path(processed_dir / dataset_id, directory=True)
            expected_path = validate_path(dataset_dir / expected_name, regular_file=True)
            supplied = validate_path(artifact_path).resolve(strict=False)
            expected = expected_path.resolve(strict=False)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("Unable to validate artifact path") from exc

        if supplied != expected:
            raise ValueError(
                "Artifact path does not match the expected dataset artifact location"
            )

        with self.connect() as conn:
            # Serialize intent recording against stale-job recovery.
            conn.execute("BEGIN IMMEDIATE")

            row = conn.execute(
                """SELECT dataset_id, metadata_json, status
                   FROM dl_training_jobs
                   WHERE job_id=? AND owner_id=? AND workspace_id=?""",
                (job_id, owner_id, workspace_id),
            ).fetchone()

            if row is None:
                raise KeyError("Training job not found")

            if row["status"] != "running" or row["dataset_id"] != dataset_id:
                raise ValueError("Artifact intent does not match the running job")

            metadata = json.loads(row["metadata_json"] or "{}")
            metadata["artifact_intent"] = {
                "model_id": model_id,
                "version": version,
                "dataset_id": dataset_id,
                "artifact_path": str(supplied),
            }

            cursor = conn.execute(
                """UPDATE dl_training_jobs
                   SET metadata_json=?, updated_at=?
                   WHERE job_id=? AND owner_id=? AND workspace_id=?
                     AND status='running' AND dataset_id=?""",
                (
                    json.dumps(metadata, sort_keys=True),
                    _now(),
                    job_id,
                    owner_id,
                    workspace_id,
                    dataset_id,
                ),
            )

            if cursor.rowcount != 1:
                raise RuntimeError(
                    "Artifact intent could not be persisted; refusing artifact creation"
                )


    def record_artifact_identity(
        self,
        job_id: str,
        *,
        owner_id: str,
        workspace_id: str,
        dataset_id: str,
        model_id: str,
        version: int,
        identity: FileIdentity,
        sha256: str | None = None,
    ) -> None:
        """Persist file identity and a securely measured content digest."""
        if not isinstance(identity, FileIdentity) or identity.object_type != "file":
            raise ValueError("A verified regular-file identity is required")
        if (
            not isinstance(identity.backend, str)
            or not identity.backend
            or isinstance(identity.volume_id, bool)
            or not isinstance(identity.volume_id, int)
            or isinstance(identity.file_id, bool)
            or not isinstance(identity.file_id, int)
        ):
            raise ValueError("Artifact file identity is invalid")

        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT dataset_id, status, metadata_json
                   FROM dl_training_jobs
                   WHERE job_id=? AND owner_id=? AND workspace_id=?""",
                (job_id, owner_id, workspace_id),
            ).fetchone()
            if row is None:
                raise KeyError("Training job not found")
            if row["status"] != "running" or row["dataset_id"] != dataset_id:
                raise ValueError("Artifact identity does not match the running job")

            metadata = json.loads(row["metadata_json"] or "{}")
            intent = metadata.get("artifact_intent") or {}
            if (
                intent.get("model_id") != model_id
                or intent.get("version") != version
                or intent.get("dataset_id") != dataset_id
            ):
                raise ValueError("Artifact identity does not match the recorded intent")

            if sha256 is None:
                relative_artifact = dataset_relative_path(intent.get("artifact_path", ""))
                with open_dataset_storage() as storage:
                    measured_identity, sha256 = storage.file_integrity(relative_artifact)
                if measured_identity != identity:
                    raise IdentityMismatchError(
                        "Artifact identity changed while measuring its content digest."
                    )
            if (not isinstance(sha256, str) or len(sha256) != 64
                    or any(char not in "0123456789abcdef" for char in sha256)):
                raise ValueError("A lowercase SHA-256 artifact digest is required")

            metadata["artifact_identity"] = {
                "backend": identity.backend,
                "volume_id": identity.volume_id,
                "file_id": identity.file_id,
                "object_type": identity.object_type,
                "sha256": sha256,
            }
            cursor = conn.execute(
                """UPDATE dl_training_jobs
                   SET metadata_json=?, updated_at=?
                   WHERE job_id=? AND owner_id=? AND workspace_id=?
                     AND status='running' AND dataset_id=?""",
                (
                    json.dumps(metadata, sort_keys=True),
                    _now(),
                    job_id,
                    owner_id,
                    workspace_id,
                    dataset_id,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Artifact identity could not be persisted")

    def _set_artifact_cleanup_state(
        self, job_id: str, state: str, *, error: str | None = None,
    ) -> None:
        now = _now()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT metadata_json FROM dl_training_jobs WHERE job_id=? AND status='failed'",
                (job_id,),
            ).fetchone()
            if row is None:
                return

            metadata = json.loads(row["metadata_json"] or "{}")
            cleanup = metadata.get("artifact_cleanup") or {}
            cleanup["status"] = state
            cleanup["updated_at"] = now
            if error:
                cleanup["last_error"] = error
            else:
                cleanup.pop("last_error", None)
            metadata["artifact_cleanup"] = cleanup

            conn.execute(
                """UPDATE dl_training_jobs
                   SET metadata_json=?, updated_at=?
                   WHERE job_id=? AND status='failed'""",
                (json.dumps(metadata, sort_keys=True), now, job_id),
            )
            conn.execute(
                """UPDATE dl_artifact_cleanup_claims
                   SET status=?, updated_at=?, last_error=?
                   WHERE job_id=?""",
                (state, now, error, job_id),
            )

    def cleanup_failed_job_artifact(
        self, job_id: str, *, require_verified_recovery: bool = False,
    ) -> str:
        """Safely clean one failed job's exact artifact using an atomic DB claim.

        A durable claim serializes cleanup against create_model(). Filesystem
        deletion happens after the claim transaction commits. A failed unlink
        leaves the claim in place so only this same job can retry it.
        """
        with self.connect() as conn:
            row = conn.execute(
                """SELECT job_id, dataset_id, status, error_code, metadata_json
                   FROM dl_training_jobs WHERE job_id=?""",
                (job_id,),
            ).fetchone()

        if row is None or row["status"] != "failed":
            return "not_eligible"

        metadata = json.loads(row["metadata_json"] or "{}")
        recovery = metadata.get("recovery") or {}
        intent = metadata.get("artifact_intent") or {}
        artifact_identity_payload = metadata.get("artifact_identity")
        cleanup = metadata.get("artifact_cleanup") or {}

        if require_verified_recovery:
            if (
                row["error_code"] != "WorkerProcessLost"
                or recovery.get("reason") != "verified_worker_process_not_alive"
            ):
                return "not_eligible"

        if cleanup.get("status") not in {"pending", "retry"}:
            return str(cleanup.get("status") or "not_pending")

        model_id = intent.get("model_id")
        version = intent.get("version")
        dataset_id = intent.get("dataset_id")
        recorded_path = intent.get("artifact_path")

        if (
            not _is_valid_eva_id(model_id, "EVA-MODEL-")
            or isinstance(version, bool)
            or not isinstance(version, int)
            or version < 1
            or not _is_valid_eva_id(dataset_id, "EVA-DSET-")
            or dataset_id != row["dataset_id"]
            or not isinstance(recorded_path, str)
            or not recorded_path
        ):
            self._set_artifact_cleanup_state(job_id, "blocked_invalid_intent")
            return "blocked_invalid_intent"

        # Resolve the exact permitted target and reject symlinked path components.
        try:
            configured_root = validate_path(get_dataset_root(), directory=True)
            root = configured_root.resolve(strict=False)
            processed_dir = validate_path(root / "processed", directory=True)
            dataset_dir = validate_path(processed_dir / dataset_id, directory=True)
            expected = validate_path(
                dataset_dir / f"{model_id}_v{version}.json", regular_file=True
            )
            recorded_candidate = validate_path(recorded_path)

            if (
                _is_unsafe_path_entry(configured_root)
                or _is_unsafe_path_entry(processed_dir)
                or _is_unsafe_path_entry(dataset_dir)
                or _is_unsafe_path_entry(expected)
            ):
                self._set_artifact_cleanup_state(job_id, "blocked_unsafe_path")
                return "blocked_unsafe_path"

            expected_resolved = expected.resolve(strict=False)
            dataset_resolved = dataset_dir.resolve(strict=False)
            recorded_resolved = recorded_candidate.resolve(strict=False)
            relative_artifact_path = dataset_relative_path(recorded_path)
            expected_relative_path = (
                f"processed/{dataset_id}/{model_id}_v{version}.json"
            )

            if (
                recorded_resolved != expected_resolved
                or expected_resolved.parent != dataset_resolved
                or expected_resolved.name != f"{model_id}_v{version}.json"
                or relative_artifact_path != expected_relative_path
            ):
                self._set_artifact_cleanup_state(job_id, "blocked_unsafe_path")
                return "blocked_unsafe_path"
        except (OSError, RuntimeError, ValueError):
            self._set_artifact_cleanup_state(job_id, "blocked_unsafe_path")
            return "blocked_unsafe_path"

        expected_identity = None
        if isinstance(artifact_identity_payload, dict):
            backend = artifact_identity_payload.get("backend")
            volume_id = artifact_identity_payload.get("volume_id")
            file_id = artifact_identity_payload.get("file_id")
            object_type = artifact_identity_payload.get("object_type")
            if (
                backend in {"posix", "windows"}
                and isinstance(volume_id, int)
                and not isinstance(volume_id, bool)
                and isinstance(file_id, int)
                and not isinstance(file_id, bool)
                and object_type == "file"
            ):
                expected_identity = FileIdentity(
                    backend=backend,
                    volume_id=volume_id,
                    file_id=file_id,
                    object_type=object_type,
                )

        if expected_identity is None:
            # A crash may occur after intent but before publication/identity
            # persistence. Missing files need no deletion; existing files
            # without a recorded identity are preserved rather than guessed at.
            try:
                with open_dataset_storage() as storage:
                    storage.file_identity(relative_artifact_path)
            except FileNotFoundError:
                self._set_artifact_cleanup_state(job_id, "removed_or_missing")
                return "removed_or_missing"
            except (OSError, SecureFilesystemError):
                self._set_artifact_cleanup_state(job_id, "blocked_unsafe_path")
                return "blocked_unsafe_path"
            self._set_artifact_cleanup_state(job_id, "blocked_missing_identity")
            return "blocked_missing_identity"

        now = _now()

        # Atomic serialization point: create_model() uses the same write lock.
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                """SELECT dataset_id, status, error_code, metadata_json
                   FROM dl_training_jobs WHERE job_id=?""",
                (job_id,),
            ).fetchone()

            if current is None or current["status"] != "failed":
                return "not_eligible"

            current_metadata = json.loads(current["metadata_json"] or "{}")
            current_intent = current_metadata.get("artifact_intent") or {}
            current_identity = current_metadata.get("artifact_identity")
            current_cleanup = current_metadata.get("artifact_cleanup") or {}

            if (
                current["dataset_id"] != dataset_id
                or current_intent != intent
                or current_identity != artifact_identity_payload
                or current_cleanup.get("status") not in {"pending", "retry"}
            ):
                return "intent_changed"

            if require_verified_recovery:
                current_recovery = current_metadata.get("recovery") or {}
                if (
                    current["error_code"] != "WorkerProcessLost"
                    or current_recovery.get("reason")
                    != "verified_worker_process_not_alive"
                ):
                    return "not_eligible"

            registered = conn.execute(
                """SELECT 1 FROM dl_models
                   WHERE model_id=? AND version=? LIMIT 1""",
                (model_id, version),
            ).fetchone()

            if registered:
                # A registered artifact is never removed.
                current_cleanup["status"] = "skipped_registered"
                current_cleanup["updated_at"] = now
                current_metadata["artifact_cleanup"] = current_cleanup
                conn.execute(
                    """UPDATE dl_training_jobs
                       SET metadata_json=?, updated_at=?
                       WHERE job_id=? AND status='failed'""",
                    (json.dumps(current_metadata, sort_keys=True), now, job_id),
                )
                return "skipped_registered"

            existing_claim = conn.execute(
                """SELECT job_id, dataset_id, artifact_path
                   FROM dl_artifact_cleanup_claims
                   WHERE model_id=? AND version=?""",
                (model_id, version),
            ).fetchone()

            if existing_claim:
                if (
                    existing_claim["job_id"] != job_id
                    or existing_claim["dataset_id"] != dataset_id
                    or existing_claim["artifact_path"] != str(expected_resolved)
                ):
                    current_cleanup["status"] = "blocked_existing_claim"
                    current_cleanup["updated_at"] = now
                    current_metadata["artifact_cleanup"] = current_cleanup
                    conn.execute(
                        """UPDATE dl_training_jobs
                           SET metadata_json=?, updated_at=?
                           WHERE job_id=? AND status='failed'""",
                        (json.dumps(current_metadata, sort_keys=True), now, job_id),
                    )
                    return "blocked_existing_claim"
            else:
                conn.execute(
                    """INSERT INTO dl_artifact_cleanup_claims
                       (model_id, version, job_id, dataset_id, artifact_path,
                        status, created_at, updated_at, last_error)
                       VALUES (?, ?, ?, ?, ?, 'claimed', ?, ?, NULL)""",
                    (
                        model_id, version, job_id, dataset_id,
                        str(expected_resolved), now, now,
                    ),
                )

        # The durable claim is committed. Recheck symlink state immediately
        # before unlinking; do not hold a SQLite transaction during I/O.
        try:
            if (
                _is_unsafe_path_entry(processed_dir)
                or _is_unsafe_path_entry(dataset_dir)
                or _is_unsafe_path_entry(expected)
            ):
                self._set_artifact_cleanup_state(job_id, "blocked_unsafe_path")
                return "blocked_unsafe_path"

            try:
                with open_dataset_storage() as storage:
                    storage.delete_file(
                        relative_artifact_path,
                        expected_identity=expected_identity,
                    )
            except FileNotFoundError:
                state = "removed_or_missing"
            except IdentityMismatchError:
                self._set_artifact_cleanup_state(
                    job_id,
                    "blocked_identity_mismatch",
                )
                return "blocked_identity_mismatch"
            else:
                state = "removed"
            self._set_artifact_cleanup_state(job_id, state)
            return state

        except (RuntimeError, ValueError):
            self._set_artifact_cleanup_state(job_id, "blocked_unsafe_path")
            return "blocked_unsafe_path"
        except OSError as exc:
            self._set_artifact_cleanup_state(
                job_id, "pending", error=type(exc).__name__
            )
            return "pending"

    def cleanup_pending_artifacts(self) -> None:
        """Retry durable cleanup for failed jobs without weakening crash recovery.

        A failed job cannot resume model publication. Its persisted cleanup intent
        is therefore sufficient for retry after a worker crash. Jobs marked as
        WorkerProcessLost additionally retain the verified-dead-process check.
        """
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT job_id, error_code, metadata_json
                   FROM dl_training_jobs WHERE status='failed'"""
            ).fetchall()

        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
                cleanup = metadata.get("artifact_cleanup") or {}
                if cleanup.get("status") not in {"pending", "retry"}:
                    continue
                self.cleanup_failed_job_artifact(
                    row["job_id"],
                    require_verified_recovery=(
                        row["error_code"] == "WorkerProcessLost"
                    ),
                )
            except Exception:
                # One damaged row or transient DB error must not stop other jobs.
                continue

    def recover_stale_jobs(self, *, stale_after_seconds: float = 60.0) -> list[str]:
        """Fail only stale jobs whose recorded local OS process is proven dead.

        Jobs from another host, legacy jobs without process identity, and jobs
        whose process state cannot be verified are deliberately left untouched.
        Jobs are never automatically re-queued.
        """
        if stale_after_seconds < 0:
            raise ValueError("stale_after_seconds must be non-negative")
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=float(stale_after_seconds))
        recovered: list[str] = []
        local_hostname = socket.gethostname()

        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT job_id, worker_token, worker_hostname, worker_pid,
                          worker_process_started_at, heartbeat_at, metadata_json
                   FROM dl_training_jobs
                   WHERE status='running' AND worker_token IS NOT NULL"""
            ).fetchall()

            for row in rows:
                heartbeat = _parse_utc(row["heartbeat_at"])
                if heartbeat is None or heartbeat > cutoff:
                    continue
                if row["worker_hostname"] != local_hostname:
                    continue
                if row["worker_pid"] is None or row["worker_process_started_at"] is None:
                    continue
                try:
                    recorded_pid = int(row["worker_pid"])
                    recorded_start_time = float(row["worker_process_started_at"])
                except (TypeError, ValueError, OverflowError):
                    # Corrupt or legacy process identity is not proof of death.
                    continue
                process_alive = _is_recorded_process_alive(
                    recorded_pid, recorded_start_time
                )
                if process_alive is not False:
                    continue

                metadata = json.loads(row["metadata_json"] or "{}")
                metadata.update({
                    "failure_message": "Training worker process was no longer running; job marked failed during recovery.",
                    "recovery": {
                        "reason": "verified_worker_process_not_alive",
                        "recovered_at": _now(),
                        "worker_hostname": row["worker_hostname"],
                        "worker_pid": row["worker_pid"],
                        "last_heartbeat_at": row["heartbeat_at"],
                    },
                })
                if metadata.get("artifact_intent"):
                    metadata["artifact_cleanup"] = {
                        "status": "pending",
                        "created_at": _now(),
                    }
                cursor = conn.execute(
                    """UPDATE dl_training_jobs
                       SET status='failed', stage='failed', progress=0,
                           error_code='WorkerProcessLost', updated_at=?, metadata_json=?
                       WHERE job_id=? AND status='running' AND worker_token=?""",
                    (_now(), json.dumps(metadata, sort_keys=True),
                     row["job_id"], row["worker_token"]),
                )
                if cursor.rowcount == 1:
                    recovered.append(row["job_id"])
        # The SQLite recovery transaction has committed before filesystem cleanup.
        # Also retries any earlier cleanup that remained pending.
        self.cleanup_pending_artifacts()
        return recovered

    def get_next_queued_job(self) -> Optional[dict[str, str]]:
        """Return the oldest queued job's dispatch identity (worker-internal use)."""
        with self.connect() as conn:
            row = conn.execute("""SELECT job_id,owner_id,workspace_id FROM dl_training_jobs
                WHERE status='queued' ORDER BY created_at ASC LIMIT 1""").fetchone()
        return dict(row) if row else None

    def update_job(self, job_id: str, *, owner_id: str, workspace_id: str,
                   status: str, stage: str, progress: float,
                   error_code: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM dl_training_jobs WHERE job_id=? AND owner_id=? AND workspace_id=?",
                               (job_id, owner_id, workspace_id)).fetchone()
            if row is None:
                raise KeyError("Training job not found")
            allowed_transitions = {
                "queued": {"running"},
                "running": {"running", "completed", "failed"},
            }
            current_status = row["status"]
            if status not in allowed_transitions.get(current_status, set()):
                raise ValueError(
                    f"Invalid training job transition: {current_status} -> {status}"
                )
            current = json.loads(row["metadata_json"] or "{}")
            current.update(metadata or {})
            conn.execute("""UPDATE dl_training_jobs SET status=?,stage=?,progress=?,error_code=?,
                updated_at=?,metadata_json=? WHERE job_id=? AND owner_id=? AND workspace_id=?""",
                (status, stage, max(0.0, min(100.0, float(progress))), error_code, _now(),
                 json.dumps(current, sort_keys=True), job_id, owner_id, workspace_id))
            updated = conn.execute("SELECT * FROM dl_training_jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._public_job(dict(updated))

    def register_model_and_complete_job(
        self, *, job_id: str, model_id: str, version: int, dataset_id: str,
        data_id: str, owner_id: str, workspace_id: str, model_family: str,
        task_type: str, artifact_path: str, metrics: dict[str, Any],
        preprocessing: dict[str, Any], execution: dict[str, Any],
        status: str = "candidate",
    ) -> dict[str, Any]:
        """Atomically register a verified artifact and complete its training job."""
        if not _is_valid_eva_id(model_id, "EVA-MODEL-"):
            raise ValueError("Invalid model ID")
        if not _is_valid_eva_id(dataset_id, "EVA-DSET-"):
            raise ValueError("Invalid dataset ID")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("Model version must be a positive integer")
        if not isinstance(artifact_path, str) or not artifact_path:
            raise ValueError("Model artifact path is required")
        if status != "candidate":
            raise ValueError("Newly trained models must enter the candidate state")

        item = {
            "model_id": model_id, "version": version, "dataset_id": dataset_id,
            "data_id": data_id, "owner_id": owner_id, "workspace_id": workspace_id,
            "model_family": model_family, "task_type": task_type,
            "artifact_path": artifact_path,
            "metrics_json": json.dumps(metrics, sort_keys=True),
            "preprocessing_json": json.dumps(preprocessing, sort_keys=True),
            "status": status, "created_at": _now(),
        }
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute(
                """SELECT dataset_id, data_id, status, metadata_json
                   FROM dl_training_jobs
                   WHERE job_id=? AND owner_id=? AND workspace_id=?""",
                (job_id, owner_id, workspace_id),
            ).fetchone()
            if job is None:
                raise KeyError("Training job not found")
            if job["status"] != "running" or job["dataset_id"] != dataset_id or job["data_id"] != data_id:
                raise ValueError("Model registration does not match the running job")
            metadata = json.loads(job["metadata_json"] or "{}")
            intent = metadata.get("artifact_intent") or {}
            identity = metadata.get("artifact_identity") or {}
            if (
                intent.get("model_id") != model_id
                or intent.get("version") != version
                or intent.get("dataset_id") != dataset_id
                or intent.get("artifact_path") != artifact_path
                or identity.get("object_type") != "file"
                or identity.get("backend") not in {"posix", "windows"}
                or isinstance(identity.get("volume_id"), bool)
                or not isinstance(identity.get("volume_id"), int)
                or isinstance(identity.get("file_id"), bool)
                or not isinstance(identity.get("file_id"), int)
            ):
                raise ValueError("Model artifact does not match its recorded publication identity")
            # Re-open the published artifact through the secure storage backend
            # immediately before registration. A stale identity in job metadata
            # must never authorize a missing or replaced filesystem object.
            expected_sha256 = identity.get("sha256")
            if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
                    or any(char not in "0123456789abcdef" for char in expected_sha256)):
                raise ValueError("Published model artifact SHA-256 is missing or invalid")
            relative_artifact = dataset_relative_path(artifact_path)
            with open_dataset_storage() as storage:
                current_identity, current_sha256 = storage.file_integrity(relative_artifact)
            if (
                current_identity.object_type != "file"
                or current_identity.backend != identity["backend"]
                or current_identity.volume_id != identity["volume_id"]
                or current_identity.file_id != identity["file_id"]
            ):
                raise IdentityMismatchError(
                    "Published model artifact identity changed before registration."
                )
            if current_sha256 != expected_sha256:
                raise IdentityMismatchError(
                    "Published model artifact content changed before registration."
                )
            claim = conn.execute(
                """SELECT job_id FROM dl_artifact_cleanup_claims
                   WHERE model_id=? AND version=? LIMIT 1""",
                (model_id, version),
            ).fetchone()
            if claim:
                raise RuntimeError("Model artifact cleanup has claimed this model identity")
            conn.execute(
                """INSERT INTO dl_models
                   (model_id,version,dataset_id,data_id,owner_id,workspace_id,
                    model_family,task_type,artifact_path,metrics_json,
                    preprocessing_json,status,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (item["model_id"], item["version"], item["dataset_id"], item["data_id"],
                 item["owner_id"], item["workspace_id"], item["model_family"],
                 item["task_type"], item["artifact_path"], item["metrics_json"],
                 item["preprocessing_json"], item["status"], item["created_at"]),
            )
            metadata.update({
                "model_id": model_id,
                "model_version": version,
                "metrics": metrics,
                "execution": execution,
            })
            cursor = conn.execute(
                """UPDATE dl_training_jobs
                   SET status='completed', stage='completed', progress=100,
                       error_code=NULL, updated_at=?, metadata_json=?
                   WHERE job_id=? AND owner_id=? AND workspace_id=? AND status='running'""",
                (_now(), json.dumps(metadata, sort_keys=True), job_id, owner_id, workspace_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Training job completion lost its running-state claim")
            completed = conn.execute(
                "SELECT * FROM dl_training_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return self._public_job(dict(completed))

    def approve_model(
        self, model_id: str, version: int, *, owner_id: str,
        workspace_id: str, approved_by: str,
    ) -> dict[str, Any]:
        """Explicitly promote one verified candidate model to approved status."""
        if not _is_valid_eva_id(model_id, "EVA-MODEL-"):
            raise ValueError("Invalid model ID")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("Model version must be a positive integer")
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise ValueError("An explicit approver identity is required")
        if approved_by.strip() != owner_id:
            raise PermissionError("Only the scoped dataset owner may approve this model")

        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            model = conn.execute(
                """SELECT * FROM dl_models
                   WHERE model_id=? AND version=? AND owner_id=? AND workspace_id=?""",
                (model_id, version, owner_id, workspace_id),
            ).fetchone()
            if model is None:
                raise KeyError("Model not found")
            if model["status"] != "candidate":
                raise ValueError("Only candidate models can be approved")
            dataset = conn.execute(
                """SELECT status, data_id FROM dl_datasets
                   WHERE dataset_id=? AND owner_id=? AND workspace_id=?""",
                (model["dataset_id"], owner_id, workspace_id),
            ).fetchone()
            if dataset is None or dataset["status"] != "approved" or dataset["data_id"] != model["data_id"]:
                raise ValueError("Source dataset is not approved for this model")

            jobs = conn.execute(
                """SELECT metadata_json FROM dl_training_jobs
                   WHERE dataset_id=? AND data_id=? AND owner_id=? AND workspace_id=?
                     AND status='completed' ORDER BY updated_at DESC""",
                (model["dataset_id"], model["data_id"], owner_id, workspace_id),
            ).fetchall()
            publication = None
            for job in jobs:
                metadata = json.loads(job["metadata_json"] or "{}")
                intent = metadata.get("artifact_intent") or {}
                identity = metadata.get("artifact_identity") or {}
                if intent.get("model_id") == model_id and intent.get("version") == version:
                    publication = (intent, identity)
                    break
            if publication is None:
                raise ValueError("Completed training provenance is missing for this model")
            intent, identity = publication
            if (
                intent.get("dataset_id") != model["dataset_id"]
                or intent.get("artifact_path") != model["artifact_path"]
                or identity.get("object_type") != "file"
                or identity.get("backend") not in {"posix", "windows"}
                or isinstance(identity.get("volume_id"), bool)
                or not isinstance(identity.get("volume_id"), int)
                or isinstance(identity.get("file_id"), bool)
                or not isinstance(identity.get("file_id"), int)
            ):
                raise ValueError("Model publication identity is invalid")
            expected_sha256 = identity.get("sha256")
            if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
                    or any(char not in "0123456789abcdef" for char in expected_sha256)):
                raise ValueError("Model artifact SHA-256 is missing or invalid")
            relative_artifact = dataset_relative_path(model["artifact_path"])
            with open_dataset_storage() as storage:
                current_identity, current_sha256 = storage.file_integrity(relative_artifact)
            if (
                current_identity.object_type != "file"
                or current_identity.backend != identity["backend"]
                or current_identity.volume_id != identity["volume_id"]
                or current_identity.file_id != identity["file_id"]
            ):
                raise IdentityMismatchError("Model artifact identity changed before approval.")
            if current_sha256 != expected_sha256:
                raise IdentityMismatchError("Model artifact content changed before approval.")

            # Keep one approved version per model identity. The prior version
            # remains registered for audit/rollback, but is no longer active.
            conn.execute(
                """UPDATE dl_models SET status='superseded'
                   WHERE model_id=? AND owner_id=? AND workspace_id=?
                     AND status='approved' AND version<>?""",
                (model_id, owner_id, workspace_id, version),
            )
            approved_at = _now()
            cursor = conn.execute(
                """UPDATE dl_models SET status='approved', approved_by=?, approved_at=?
                   WHERE model_id=? AND version=? AND owner_id=? AND workspace_id=?
                     AND status='candidate'""",
                (approved_by.strip(), approved_at, model_id, version, owner_id, workspace_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Model approval lost its candidate-state claim")
            conn.execute(
                """INSERT INTO dl_model_lifecycle_events
                   (model_id,version,owner_id,workspace_id,action,actor_id,reason,
                    previous_status,new_status,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (model_id, version, owner_id, workspace_id, "approve",
                 approved_by.strip(), "owner_approval", "candidate", "approved",
                 approved_at),
            )
            approved = conn.execute(
                """SELECT * FROM dl_models
                   WHERE model_id=? AND version=? AND owner_id=? AND workspace_id=?""",
                (model_id, version, owner_id, workspace_id),
            ).fetchone()
        item = dict(approved)
        item["metrics"] = json.loads(item.pop("metrics_json"))
        item["preprocessing"] = json.loads(item.pop("preprocessing_json"))
        item.pop("artifact_path", None)
        return item

    def rollback_model(
        self, model_id: str, version: int, *, owner_id: str,
        workspace_id: str, actor_id: str, reason: str,
    ) -> dict[str, Any]:
        """Restore a verified superseded model version with an audit event."""
        if not _is_valid_eva_id(model_id, "EVA-MODEL-"):
            raise ValueError("Invalid model ID")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("Model version must be a positive integer")
        if not isinstance(actor_id, str) or actor_id.strip() != owner_id:
            raise PermissionError("Only the scoped dataset owner may roll back a model")
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 2000:
            raise ValueError("A rollback reason of 1-2000 characters is required")

        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target = conn.execute(
                """SELECT * FROM dl_models
                   WHERE model_id=? AND version=? AND owner_id=? AND workspace_id=?""",
                (model_id, version, owner_id, workspace_id),
            ).fetchone()
            if target is None:
                raise KeyError("Model version not found")
            if target["status"] != "superseded":
                raise ValueError("Only a superseded model version can be restored")
            active_versions = conn.execute(
                """SELECT version FROM dl_models
                   WHERE model_id=? AND owner_id=? AND workspace_id=? AND status='approved'""",
                (model_id, owner_id, workspace_id),
            ).fetchall()
            if len(active_versions) != 1:
                raise ValueError(
                    "Rollback requires exactly one currently approved model version"
                )

            dataset = conn.execute(
                """SELECT status, data_id FROM dl_datasets
                   WHERE dataset_id=? AND owner_id=? AND workspace_id=?""",
                (target["dataset_id"], owner_id, workspace_id),
            ).fetchone()
            if dataset is None or dataset["status"] != "approved" or dataset["data_id"] != target["data_id"]:
                raise ValueError("Source dataset is not approved for this model version")
            jobs = conn.execute(
                """SELECT metadata_json FROM dl_training_jobs
                   WHERE dataset_id=? AND data_id=? AND owner_id=? AND workspace_id=?
                     AND status='completed' ORDER BY updated_at DESC""",
                (target["dataset_id"], target["data_id"], owner_id, workspace_id),
            ).fetchall()
            publication = None
            for job in jobs:
                metadata = json.loads(job["metadata_json"] or "{}")
                intent = metadata.get("artifact_intent") or {}
                identity = metadata.get("artifact_identity") or {}
                if intent.get("model_id") == model_id and intent.get("version") == version:
                    publication = (intent, identity)
                    break
            if publication is None:
                raise ValueError("Completed training provenance is missing for this model version")
            intent, identity = publication
            if (intent.get("dataset_id") != target["dataset_id"]
                    or intent.get("artifact_path") != target["artifact_path"]
                    or identity.get("object_type") != "file"
                    or identity.get("backend") not in {"posix", "windows"}
                    or isinstance(identity.get("volume_id"), bool)
                    or not isinstance(identity.get("volume_id"), int)
                    or isinstance(identity.get("file_id"), bool)
                    or not isinstance(identity.get("file_id"), int)):
                raise ValueError("Model publication identity is invalid")
            expected_sha256 = identity.get("sha256")
            if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
                    or any(char not in "0123456789abcdef" for char in expected_sha256)):
                raise ValueError("Model artifact SHA-256 is missing or invalid")
            with open_dataset_storage() as storage:
                current_identity, current_sha256 = storage.file_integrity(
                    dataset_relative_path(target["artifact_path"])
                )
            if (current_identity.object_type != "file"
                    or current_identity.backend != identity["backend"]
                    or current_identity.volume_id != identity["volume_id"]
                    or current_identity.file_id != identity["file_id"]):
                raise IdentityMismatchError("Model artifact identity changed before rollback.")
            if current_sha256 != expected_sha256:
                raise IdentityMismatchError("Model artifact content changed before rollback.")

            timestamp = _now()
            old_version = int(active_versions[0]["version"])
            changed = conn.execute(
                """UPDATE dl_models SET status='superseded'
                   WHERE model_id=? AND version=? AND owner_id=? AND workspace_id=?
                     AND status='approved'""",
                (model_id, old_version, owner_id, workspace_id),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Active model changed during rollback")
            restored = conn.execute(
                """UPDATE dl_models SET status='approved'
                   WHERE model_id=? AND version=? AND owner_id=? AND workspace_id=?
                     AND status='superseded'""",
                (model_id, version, owner_id, workspace_id),
            )
            if restored.rowcount != 1:
                raise RuntimeError("Target model changed during rollback")
            conn.execute(
                """INSERT INTO dl_model_lifecycle_events
                   (model_id,version,owner_id,workspace_id,action,actor_id,reason,
                    previous_status,new_status,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (model_id, version, owner_id, workspace_id, "rollback",
                 actor_id.strip(), reason.strip(), "superseded", "approved", timestamp),
            )
            conn.execute(
                """INSERT INTO dl_model_lifecycle_events
                   (model_id,version,owner_id,workspace_id,action,actor_id,reason,
                    previous_status,new_status,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (model_id, old_version, owner_id, workspace_id, "rollback_superseded",
                 actor_id.strip(), reason.strip(), "approved", "superseded", timestamp),
            )
            row = conn.execute(
                """SELECT * FROM dl_models
                   WHERE model_id=? AND version=? AND owner_id=? AND workspace_id=?""",
                (model_id, version, owner_id, workspace_id),
            ).fetchone()
        item = dict(row)
        item["metrics"] = json.loads(item.pop("metrics_json"))
        item["preprocessing"] = json.loads(item.pop("preprocessing_json"))
        item.pop("artifact_path", None)
        return item

    def list_model_lifecycle_events(
        self, model_id: str, *, owner_id: str, workspace_id: str,
    ) -> list[dict[str, Any]]:
        if not _is_valid_eva_id(model_id, "EVA-MODEL-"):
            raise ValueError("Invalid model ID")
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM dl_model_lifecycle_events
                   WHERE model_id=? AND owner_id=? AND workspace_id=?
                   ORDER BY event_id ASC""",
                (model_id, owner_id, workspace_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_model(self, *, model_id: str, version: int, dataset_id: str, data_id: str,
                     owner_id: str, workspace_id: str, model_family: str, task_type: str,
                     artifact_path: str, metrics: dict[str, Any],
                     preprocessing: dict[str, Any], status: str = "candidate") -> dict[str, Any]:
        # This legacy metadata-only helper must never bypass the verified
        # training publication transaction or explicit owner approval.
        if status != "candidate":
            raise ValueError("Models must be registered as candidates; approval requires approve_model().")
        item = {"model_id": model_id, "version": int(version), "dataset_id": dataset_id,
                "data_id": data_id, "owner_id": owner_id, "workspace_id": workspace_id,
                "model_family": model_family, "task_type": task_type,
                "artifact_path": artifact_path, "metrics_json": json.dumps(metrics, sort_keys=True),
                "preprocessing_json": json.dumps(preprocessing, sort_keys=True),
                "status": status, "created_at": _now()}
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            claim = conn.execute(
                """SELECT job_id FROM dl_artifact_cleanup_claims
                   WHERE model_id=? AND version=? LIMIT 1""",
                (model_id, item["version"]),
            ).fetchone()
            if claim:
                raise RuntimeError(
                    "Model artifact cleanup has claimed this model identity; "
                    "registration is blocked."
                )
            conn.execute("""INSERT INTO dl_models
                (model_id,version,dataset_id,data_id,owner_id,workspace_id,model_family,task_type,
                 artifact_path,metrics_json,preprocessing_json,status,created_at)
                VALUES (:model_id,:version,:dataset_id,:data_id,:owner_id,:workspace_id,:model_family,
                 :task_type,:artifact_path,:metrics_json,:preprocessing_json,:status,:created_at)""", item)
        item["metrics"] = json.loads(item.pop("metrics_json"))
        item["preprocessing"] = json.loads(item.pop("preprocessing_json"))
        item.pop("artifact_path", None)
        return item

    def get_approved_model(
        self, model_id: str, version: int, *, owner_id: str,
        workspace_id: str,
    ) -> dict[str, Any] | None:
        """Return an owner-scoped approved model with verified publication metadata."""
        if not _is_valid_eva_id(model_id, "EVA-MODEL-"):
            raise ValueError("Invalid model ID")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("Model version must be a positive integer")
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM dl_models
                   WHERE model_id=? AND version=? AND owner_id=? AND workspace_id=?
                     AND status='approved'""",
                (model_id, version, owner_id, workspace_id),
            ).fetchone()
            if row is None:
                return None
            dataset = conn.execute(
                """SELECT status, data_id FROM dl_datasets
                   WHERE dataset_id=? AND owner_id=? AND workspace_id=?""",
                (row["dataset_id"], owner_id, workspace_id),
            ).fetchone()
            if (dataset is None or dataset["status"] != "approved"
                    or dataset["data_id"] != row["data_id"]):
                raise SecureFilesystemError(
                    "Approved model source dataset is no longer approved."
                )
            jobs = conn.execute(
                """SELECT metadata_json FROM dl_training_jobs
                   WHERE dataset_id=? AND data_id=? AND owner_id=? AND workspace_id=?
                     AND status='completed' ORDER BY updated_at DESC""",
                (row["dataset_id"], row["data_id"], owner_id, workspace_id),
            ).fetchall()
        publication = None
        for job in jobs:
            metadata = json.loads(job["metadata_json"] or "{}")
            intent = metadata.get("artifact_intent") or {}
            identity = metadata.get("artifact_identity") or {}
            if intent.get("model_id") == model_id and intent.get("version") == version:
                publication = (intent, identity)
                break
        if publication is None:
            raise SecureFilesystemError("Approved model publication provenance is missing.")
        intent, identity = publication
        expected_sha256 = identity.get("sha256")
        if (intent.get("dataset_id") != row["dataset_id"]
                or intent.get("artifact_path") != row["artifact_path"]
                or identity.get("object_type") != "file"
                or identity.get("backend") not in {"posix", "windows"}
                or isinstance(identity.get("volume_id"), bool)
                or not isinstance(identity.get("volume_id"), int)
                or isinstance(identity.get("file_id"), bool)
                or not isinstance(identity.get("file_id"), int)
                or not isinstance(expected_sha256, str)
                or len(expected_sha256) != 64
                or any(char not in "0123456789abcdef" for char in expected_sha256)):
            raise SecureFilesystemError("Approved model publication metadata is invalid.")
        item = dict(row)
        item["metrics"] = json.loads(item.pop("metrics_json"))
        item["preprocessing"] = json.loads(item.pop("preprocessing_json"))
        item["artifact_identity"] = identity
        return item

    def list_models(self, *, owner_id: str, workspace_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("""SELECT * FROM dl_models
                WHERE owner_id=? AND workspace_id=? ORDER BY created_at DESC""",
                (owner_id, workspace_id)).fetchall()
        result=[]
        for row in rows:
            item=dict(row)
            item["metrics"]=json.loads(item.pop("metrics_json"))
            item["preprocessing"]=json.loads(item.pop("preprocessing_json"))
            item.pop("artifact_path", None)
            result.append(item)
        return result


registry = DeepLearningRegistry()