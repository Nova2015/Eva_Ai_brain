import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
from pathlib import Path
from datetime import datetime


DB_PATH = Path(os.getenv("EVA_MEMORY_DB", Path(__file__).resolve().parents[2] / "memory.db"))
LEGACY_DB_PATH = Path(__file__).resolve().parents[2] / "memory.db"

MEMORY_TIERS = frozenset({"episodic", "semantic"})
VALIDATION_STATUSES = frozenset({
    "unvalidated",
    "user_confirmed",
    "system_verified",
    "superseded",
})

_VALIDATION_RANK = {
    "unvalidated": 0,
    "user_confirmed": 1,
    "system_verified": 2,
    "superseded": -1,
}

SENSITIVE_MEMORY_PATTERN = re.compile(
    r"(password|passcode|api[_\s-]?key|secret|private\s+key|access\s+token|bearer\s+|bank\s+account|credit\s+card|ssn|cvv)",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.utcnow().isoformat()


def _archive_payload_sha256(payload: str) -> str:
    """Return the SHA-256 digest of the exact UTF-8 archive payload bytes."""
    if not isinstance(payload, str):
        raise TypeError("Archive payload must be text")
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _archive_payload_hmac(payload: str) -> str:
    """Authenticate exact archive bytes with the local-only version-1 key."""
    if not isinstance(payload, str):
        raise TypeError("Archive payload must be text")
    from .archive_key import load_or_create_archive_key

    key = load_or_create_archive_key()
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _connect():
    # Route every standard V2 connection through the path-identity recheck.
    destination_path = _validated_memory_destination_path()
    return _connect_memory_destination(destination_path)


def _path_has_symlink_or_junction(path: Path) -> bool:
    """Return whether a path or any existing ancestor is a link/junction."""
    absolute = Path(os.path.abspath(Path(path).expanduser()))
    for component in (absolute, *absolute.parents):
        is_junction = getattr(component, "is_junction", lambda: False)
        if component.is_symlink() or is_junction():
            return True
    return False


def _validated_legacy_source_path(source_db_path=None) -> Path:
    """Return an absolute legacy source path without traversing links."""
    configured = (
        Path(source_db_path).expanduser()
        if source_db_path is not None
        else Path(LEGACY_DB_PATH).expanduser()
    )
    absolute = Path(os.path.abspath(configured))
    if _path_has_symlink_or_junction(absolute):
        raise ValueError(
            "Refusing legacy migration through a symbolic link or junction"
        )
    return absolute


def _validated_memory_destination_path() -> Path:
    """Return the V2 database path only when no component is a link."""
    absolute = Path(os.path.abspath(Path(DB_PATH).expanduser()))
    if _path_has_symlink_or_junction(absolute):
        raise ValueError(
            "Refusing memory destination through a symbolic link or junction"
        )
    return absolute


def _memory_destination_identity(path: Path):
    """Return the identity of a regular, non-linked destination database."""
    import stat

    if _path_has_symlink_or_junction(path):
        raise ValueError(
            "Refusing memory destination through a symbolic link or junction"
        )
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Refusing non-regular memory destination database")
    return info.st_dev, info.st_ino


def _legacy_source_identity(path: Path):
    """Return the identity of a regular, non-linked legacy source database."""
    import stat

    if _path_has_symlink_or_junction(path):
        raise ValueError(
            "Refusing legacy migration through a symbolic link or junction"
        )
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Refusing non-regular legacy source database")
    return info.st_dev, info.st_ino


def _connect_legacy_source(path: Path):
    """Open a read-only legacy DB and reject detectable path replacement."""
    validated = _validated_legacy_source_path(path)
    if validated != Path(path):
        raise ValueError("Legacy source path changed before SQLite connection")
    before = _legacy_source_identity(validated)
    conn = sqlite3.connect(validated.as_uri() + "?mode=ro", uri=True)
    try:
        after_path = _validated_legacy_source_path(path)
        after = _legacy_source_identity(after_path)
        if after_path != validated or before != after:
            raise ValueError("Legacy source changed while opening SQLite")
    except Exception:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


def _connect_memory_destination(path: Path, *, readonly=False):
    """Open the validated destination and detect path replacement during open.

    This is a cross-platform replacement check, not an OS-level pinned-handle
    guarantee against an attacker who can swap the path back before recheck.
    """
    validated = _validated_memory_destination_path()
    if validated != Path(path):
        raise ValueError("Memory destination changed before SQLite connection")
    before = (
        _memory_destination_identity(validated)
        if validated.exists()
        else None
    )
    if readonly:
        if before is None:
            raise ValueError("Memory destination does not exist for read-only access")
        conn = sqlite3.connect(validated.as_uri() + "?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(validated)
    try:
        after_path = _validated_memory_destination_path()
        after = _memory_destination_identity(after_path)
        if after_path != validated or (before is not None and before != after):
            raise ValueError("Memory destination changed while opening SQLite")
    except Exception:
        conn.close()
        raise
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_memory_lifecycle_columns(conn):
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
    }
    additions = {
        "memory_tier": "TEXT NOT NULL DEFAULT 'episodic'",
        "confidence": "REAL NOT NULL DEFAULT 0.5",
        "provenance": "TEXT NOT NULL DEFAULT 'chat_auto'",
        "validation_status": "TEXT NOT NULL DEFAULT 'unvalidated'",
        "superseded_by": "INTEGER",
        "updated_at": "TEXT",
    }
    for name, definition in additions.items():
        if name not in columns:
            conn.execute(
                f"ALTER TABLE memories ADD COLUMN {name} {definition}"
            )


def _normalise_tier(memory_tier: str) -> str | None:
    tier = (memory_tier or "episodic").strip().lower()
    return tier if tier in MEMORY_TIERS else None


def _normalise_validation_status(status: str) -> str | None:
    value = (status or "unvalidated").strip().lower()
    return value if value in VALIDATION_STATUSES else None


def _normalise_confidence(confidence) -> float:
    try:
        value = float(confidence)
    except (TypeError, ValueError, OverflowError):
        value = 0.5
    # NaN is unordered and can bypass ordinary min/max clamping; keep
    # persisted confidence finite so SQLite comparisons remain predictable.
    if not math.isfinite(value):
        value = 0.5
    return max(0.0, min(value, 1.0))


def _normalise_importance(importance) -> int:
    try:
        value = int(importance or 1)
    except (TypeError, ValueError):
        value = 1
    return max(1, min(value, 5))


def _lifecycle_values(memory_tier, confidence, provenance, validation_status):
    tier = _normalise_tier(memory_tier)
    status = _normalise_validation_status(validation_status)

    if tier is None or status is None:
        return None

    # Semantic memory must have an explicit validation state.
    if tier == "semantic" and status not in {"user_confirmed", "system_verified"}:
        return None

    return (
        tier,
        _normalise_confidence(confidence),
        str(provenance or "chat_auto").strip()[:120] or "chat_auto",
        status,
    )


def init_memory_db():
    conn = _connect()

    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            email TEXT UNIQUE,
            role TEXT DEFAULT 'user',
            created_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            title TEXT,
            message TEXT NOT NULL,
            response TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            memory_type TEXT NOT NULL,
            content TEXT NOT NULL,
            importance INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            memory_tier TEXT NOT NULL DEFAULT 'episodic',
            confidence REAL NOT NULL DEFAULT 0.5,
            provenance TEXT NOT NULL DEFAULT 'chat_auto',
            validation_status TEXT NOT NULL DEFAULT 'unvalidated',
            superseded_by INTEGER,
            updated_at TEXT
        )
    """)

    _ensure_memory_lifecycle_columns(conn)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS memory_archives (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('delete_memory', 'forget_all')),
            payload TEXT NOT NULL,
            payload_sha256 TEXT,
            payload_hmac TEXT,
            integrity_key_version INTEGER,
            created_at TEXT NOT NULL,
            restored_at TEXT
        )
    """)
    archive_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(memory_archives)").fetchall()
    }
    if "payload_sha256" not in archive_columns:
        conn.execute("ALTER TABLE memory_archives ADD COLUMN payload_sha256 TEXT")
    if "payload_hmac" not in archive_columns:
        conn.execute("ALTER TABLE memory_archives ADD COLUMN payload_hmac TEXT")
    if "integrity_key_version" not in archive_columns:
        conn.execute("ALTER TABLE memory_archives ADD COLUMN integrity_key_version INTEGER")
    # Existing archives receive a migration-time baseline digest. This preserves
    # restorability while making subsequent payload changes detectable.
    for archive_row in conn.execute(
        "SELECT id, payload FROM memory_archives WHERE payload_sha256 IS NULL"
    ).fetchall():
        conn.execute(
            "UPDATE memory_archives SET payload_sha256 = ? WHERE id = ?",
            (_archive_payload_sha256(archive_row["payload"]), archive_row["id"]),
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_archives_user_created "
        "ON memory_archives(user_id, created_at)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_facts (
            user_id TEXT PRIMARY KEY,
            facts TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversation_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('user', 'assistant', 'system')),
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chats_user_created ON chats(user_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_user_type ON memories(user_id, memory_type)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_user_created ON memories(user_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_user_tier "
        "ON memories(user_id, memory_tier, validation_status)"
    )

    conn.commit()
    conn.close()


def upsert_user(user_id: str, name: str = "", email: str = "", role: str = "user"):
    init_memory_db()
    value = email or user_id

    conn = _connect()
    conn.execute("""
        INSERT INTO users (name, email, role, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(email) DO UPDATE SET
            name = COALESCE(NULLIF(excluded.name, ''), users.name),
            role = COALESCE(NULLIF(excluded.role, ''), users.role)
    """, (name or user_id, value, role or "user", _utc_now()))

    conn.commit()
    conn.close()


def save_chat(user_id: str, message: str, response: str, title: str = "Chat"):
    init_memory_db()

    conn = _connect()
    conn.execute("""
        INSERT INTO chats (user_id, title, message, response, created_at)
        VALUES (?, ?, ?, ?, ?)
    """, (user_id, title, message, response, _utc_now()))

    conn.commit()
    conn.close()


def save_memory(
    user_id: str,
    content: str,
    memory_type: str = "long_term",
    importance: int = 1,
    memory_tier: str = "episodic",
    confidence: float = 0.5,
    provenance: str = "chat_auto",
    validation_status: str = "unvalidated",
    superseded_by: int | None = None,
):
    init_memory_db()

    text = (content or "").strip()
    if not text or SENSITIVE_MEMORY_PATTERN.search(text):
        return None

    # Initial saves may only create unvalidated episodic records. Lifecycle
    # promotion and supersession must use their dedicated atomic operations.
    if (
        _normalise_tier(memory_tier) != "episodic"
        or _normalise_validation_status(validation_status) != "unvalidated"
        or superseded_by is not None
    ):
        return None

    lifecycle = _lifecycle_values(
        "episodic",
        confidence,
        provenance,
        "unvalidated",
    )
    if lifecycle is None:
        return None

    conn = _connect()
    # Serialize duplicate lookup + insert so concurrent auto-saves cannot
    # create multiple rows for the same user/type/content identity.
    conn.execute("BEGIN IMMEDIATE")

    existing_memory = conn.execute("""
        SELECT id, validation_status, memory_tier, confidence
        FROM memories
        WHERE user_id = ? AND memory_type = ? AND content = ?
    """, (user_id, memory_type, text)).fetchone()

    if existing_memory:
        new_tier, new_confidence, new_provenance, new_status = lifecycle
        old_status = existing_memory["validation_status"] or "unvalidated"

        # A superseded record is historical evidence and must never be
        # resurrected by a duplicate auto-save.
        if old_status != "superseded":
            old_rank = _VALIDATION_RANK.get(old_status, 0)
            new_rank = _VALIDATION_RANK[new_status]
            old_confidence = _normalise_confidence(existing_memory["confidence"])
            resulting_status = (
                new_status if new_rank > old_rank else old_status
            )
            resulting_tier = (
                "semantic"
                if existing_memory["memory_tier"] == "semantic"
                or new_tier == "semantic"
                else "episodic"
            )
            resulting_confidence = max(old_confidence, new_confidence)

            if (
                resulting_status != old_status
                or resulting_tier != existing_memory["memory_tier"]
                or resulting_confidence != old_confidence
            ):
                conn.execute("""
                    UPDATE memories
                    SET memory_tier = ?,
                        confidence = ?,
                        provenance = ?,
                        validation_status = ?,
                        updated_at = ?
                    WHERE id = ? AND user_id = ?
                      AND validation_status != 'superseded'
                """, (
                    resulting_tier,
                    resulting_confidence,
                    new_provenance,
                    resulting_status,
                    _utc_now(),
                    existing_memory["id"],
                    user_id,
                ))
                conn.commit()

        conn.close()
        return existing_memory["id"]

    cur = conn.execute("""
        INSERT INTO memories (
            user_id,
            memory_type,
            content,
            importance,
            created_at,
            memory_tier,
            confidence,
            provenance,
            validation_status,
            superseded_by,
            updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        user_id,
        memory_type,
        text,
        _normalise_importance(importance),
        _utc_now(),
        lifecycle[0],
        lifecycle[1],
        lifecycle[2],
        lifecycle[3],
        superseded_by,
        None,
    ))

    conn.commit()
    memory_id = cur.lastrowid
    conn.close()
    return memory_id


def validate_memory(
    user_id: str,
    memory_id: int,
    validation_status: str = "user_confirmed",
    confidence: float = 1.0,
) -> bool:
    status = _normalise_validation_status(validation_status)

    if status not in {"user_confirmed", "system_verified"}:
        return False

    init_memory_db()

    conn = _connect()
    try:
        # Keep validation monotonic even when a stale/lower-ranked validation
        # request races with a stronger verification.
        incoming_rank = _VALIDATION_RANK[status]
        rank_case = (
            "CASE validation_status "
            "WHEN 'unvalidated' THEN 0 "
            "WHEN 'user_confirmed' THEN 1 "
            "WHEN 'system_verified' THEN 2 "
            "ELSE -1 END"
        )
        cur = conn.execute(f"""
            UPDATE memories
            SET memory_tier = 'semantic',
                validation_status = CASE
                    WHEN {rank_case} > ? THEN validation_status
                    ELSE ?
                END,
                confidence = MAX(COALESCE(confidence, 0), ?),
                updated_at = ?
            WHERE id = ?
              AND user_id = ?
              AND validation_status != 'superseded'
        """, (
            incoming_rank,
            status,
            _normalise_confidence(confidence),
            _utc_now(),
            memory_id,
            user_id,
        ))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def supersede_memory(
    user_id: str,
    memory_id: int,
    replacement_memory_id: int,
) -> bool:
    if int(memory_id) == int(replacement_memory_id):
        return False

    init_memory_db()

    conn = _connect()

    try:
        replacement = conn.execute("""
            SELECT memory_tier, validation_status
            FROM memories
            WHERE id = ?
              AND user_id = ?
        """, (
            replacement_memory_id,
            user_id,
        )).fetchone()

        # A validated semantic memory may only be replaced by another
        # validated semantic memory. Unvalidated episodic information
        # must never overwrite established knowledge.
        if not replacement:
            return False

        if replacement["memory_tier"] != "semantic":
            return False

        if replacement["validation_status"] not in {
            "user_confirmed",
            "system_verified",
        }:
            return False

        cur = conn.execute("""
            UPDATE memories
            SET validation_status = 'superseded',
                superseded_by = ?,
                updated_at = ?
            WHERE id = ?
              AND user_id = ?
              AND validation_status != 'superseded'
              AND EXISTS (
                  SELECT 1
                  FROM memories AS replacement
                  WHERE replacement.id = ?
                    AND replacement.user_id = ?
                    AND replacement.memory_tier = 'semantic'
                    AND replacement.validation_status IN (
                        'user_confirmed', 'system_verified'
                    )
              )
        """, (
            replacement_memory_id,
            _utc_now(),
            memory_id,
            user_id,
            replacement_memory_id,
            user_id,
        ))

        conn.commit()
        return cur.rowcount > 0

    finally:
        conn.close()

def update_memory(
    user_id: str,
    memory_id: int,
    content: str = None,
    memory_type: str = None,
    importance: int = None,
    memory_tier: str = None,
    confidence: float = None,
    provenance: str = None,
    validation_status: str = None,
    superseded_by: int = None,
) -> bool:
    # Superseding is a dedicated operation: callers cannot forge the link or
    # mark a record superseded without validating its replacement.
    if superseded_by is not None:
        return False
    # Validation is a privileged lifecycle transition and must go through
    # validate_memory(), which is the single explicit validation operation.
    # Ordinary content/metadata updates cannot self-assert user/system review.
    if validation_status is not None:
        return False

    init_memory_db()

    fields = []
    params = []

    if content is not None:
        text = content.strip()
        if not text or SENSITIVE_MEMORY_PATTERN.search(text):
            return False
        fields.append("content = ?")
        params.append(text)

    if memory_type:
        fields.append("memory_type = ?")
        params.append(memory_type)

    if importance is not None:
        fields.append("importance = ?")
        params.append(_normalise_importance(importance))

    if memory_tier is not None:
        tier = _normalise_tier(memory_tier)
        if tier is None:
            return False
        fields.append("memory_tier = ?")
        params.append(tier)

    if confidence is not None:
        # Confidence is monotonic across lifecycle operations: an ordinary
        # update cannot erase a stronger prior validation signal.
        fields.append("confidence = MAX(COALESCE(confidence, 0), ?)")
        params.append(_normalise_confidence(confidence))

    if provenance is not None:
        value = str(provenance).strip()[:120]
        fields.append("provenance = ?")
        params.append(value or "chat_auto")

    if not fields:
        return False

    conn = _connect()

    try:
        # Serialize identity check + update so concurrent edits cannot
        # create a second row with the same user/type/content identity.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT memory_type, content, memory_tier, validation_status
            FROM memories
            WHERE id = ? AND user_id = ?
        """, (memory_id, user_id)).fetchone()

        if not row:
            return False

        resulting_content = text if content is not None else row["content"]
        resulting_memory_type = memory_type if memory_type else row["memory_type"]
        if content is not None or memory_type:
            duplicate = conn.execute("""
                SELECT 1
                FROM memories
                WHERE user_id = ?
                  AND memory_type = ?
                  AND content = ?
                  AND id != ?
                LIMIT 1
            """, (
                user_id,
                resulting_memory_type,
                resulting_content,
                memory_id,
            )).fetchone()
            if duplicate:
                return False

        old_tier = row["memory_tier"] or "episodic"
        old_status = row["validation_status"] or "unvalidated"

        # Superseded records are immutable. Lifecycle state is monotonic:
        # updates may promote validation, but cannot demote it or semantic tier.
        if old_status == "superseded":
            return False

        resulting_tier = (
            _normalise_tier(memory_tier)
            if memory_tier is not None
            else old_tier
        )
        resulting_status = old_status

        if resulting_tier is None or resulting_status is None:
            return False
        if _VALIDATION_RANK[resulting_status] < _VALIDATION_RANK.get(old_status, 0):
            return False
        if old_tier == "semantic" and resulting_tier != "semantic":
            return False
        if resulting_tier == "semantic" and resulting_status not in {
            "user_confirmed",
            "system_verified",
        }:
            return False

        fields.append("updated_at = ?")
        params.append(_utc_now())
        params.extend([memory_id, user_id, old_status, old_tier])

        cur = conn.execute(
            f"UPDATE memories SET {', '.join(fields)} "
            "WHERE id = ? AND user_id = ? "
            "AND validation_status = ? AND memory_tier = ? "
            "AND validation_status != 'superseded'",
            params,
        )

        conn.commit()
        return cur.rowcount > 0

    finally:
        conn.close()

def list_memories(
    user_id: str,
    query: str = "",
    memory_type: str = "",
    limit: int = 100,
):
    init_memory_db()

    clauses = ["user_id = ?"]
    params = [user_id]

    if memory_type:
        clauses.append("memory_type = ?")
        params.append(memory_type)

    if query:
        clauses.append("content LIKE ?")
        params.append(f"%{query}%")

    sql = f"""
        SELECT
            id,
            user_id,
            memory_type,
            content,
            importance,
            created_at,
            memory_tier,
            confidence,
            provenance,
            validation_status,
            superseded_by,
            updated_at
        FROM memories
        WHERE {' AND '.join(clauses)}
        ORDER BY importance DESC, created_at DESC
        LIMIT ?
    """

    params.append(max(1, min(int(limit or 100), 1000)))

    conn = _connect()
    rows = [
        dict(row)
        for row in conn.execute(sql, params).fetchall()
    ]
    conn.close()
    return rows


def recent_chats(user_id: str, limit: int = 10):
    init_memory_db()

    conn = _connect()
    rows = [
        dict(row)
        for row in conn.execute("""
            SELECT id, user_id, title, message, response, created_at
            FROM chats
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
        """, (
            user_id,
            max(1, min(int(limit or 10), 1000)),
        )).fetchall()
    ]
    conn.close()
    return rows


def archive_delete_memory(user_id: str, memory_id: int) -> dict:
    """Archive one owned memory and delete it atomically; fail without mutation."""
    if not user_id:
        return {"deleted": False, "archive_id": None}
    init_memory_db()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM memories WHERE id = ? AND user_id = ?",
            (memory_id, user_id),
        ).fetchone()
        if row is None:
            conn.rollback()
            return {"deleted": False, "archive_id": None}
        payload = json.dumps(
            {"version": 1, "memories": [dict(row)], "chats": []},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        archive_cur = conn.execute(
            """INSERT INTO memory_archives
               (user_id, operation, payload, payload_sha256, payload_hmac,
                integrity_key_version, created_at)
               VALUES (?, 'delete_memory', ?, ?, ?, 1, ?)""",
            (user_id, payload, _archive_payload_sha256(payload), _archive_payload_hmac(payload), _utc_now()),
        )
        conn.execute(
            "DELETE FROM memories WHERE id = ? AND user_id = ?",
            (memory_id, user_id),
        )
        conn.commit()
        return {"deleted": True, "archive_id": archive_cur.lastrowid}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_memory(user_id: str, memory_id: int) -> bool:
    """Backward-compatible delete wrapper; deletion is recoverably archived."""
    return archive_delete_memory(user_id, memory_id)["deleted"]


def archive_forget_all_memories(user_id: str) -> dict:
    """Archive all owned memories and chats before deleting them in one transaction."""
    if not user_id:
        return {"archive_id": None, "memories_deleted": 0, "chats_deleted": 0}
    init_memory_db()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        memories = [dict(row) for row in conn.execute(
            "SELECT * FROM memories WHERE user_id = ? ORDER BY id", (user_id,)
        ).fetchall()]
        chats = [dict(row) for row in conn.execute(
            "SELECT * FROM chats WHERE user_id = ? ORDER BY id", (user_id,)
        ).fetchall()]
        archive_id = None
        if memories or chats:
            payload = json.dumps(
                {"version": 1, "memories": memories, "chats": chats},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            archive_cur = conn.execute(
                """INSERT INTO memory_archives
                   (user_id, operation, payload, payload_sha256, payload_hmac,
                    integrity_key_version, created_at)
                   VALUES (?, 'forget_all', ?, ?, ?, 1, ?)""",
                (user_id, payload, _archive_payload_sha256(payload), _archive_payload_hmac(payload), _utc_now()),
            )
            archive_id = archive_cur.lastrowid
        memory_cur = conn.execute(
            "DELETE FROM memories WHERE user_id = ?", (user_id,)
        )
        chat_cur = conn.execute(
            "DELETE FROM chats WHERE user_id = ?", (user_id,)
        )
        conn.commit()
        return {
            "archive_id": archive_id,
            "memories_deleted": memory_cur.rowcount,
            "chats_deleted": chat_cur.rowcount,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def forget_all_memories(user_id: str) -> dict:
    """Backward-compatible forget-all wrapper with transactional recovery archive."""
    return archive_forget_all_memories(user_id)


def restore_memory_archive(user_id: str, archive_id: int) -> dict:
    """Restore an owned, unused archive without overwriting any existing row."""
    if not user_id:
        return {"restored": False, "memories_restored": 0, "chats_restored": 0}
    init_memory_db()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        archive = conn.execute(
            """SELECT operation, payload, payload_sha256, payload_hmac,
                      integrity_key_version FROM memory_archives
               WHERE id = ? AND user_id = ? AND restored_at IS NULL""", 
            (archive_id, user_id),
        ).fetchone()
        if archive is None:
            conn.rollback()
            return {"restored": False, "memories_restored": 0, "chats_restored": 0}
        try:
            stored_digest = archive["payload_sha256"]
            actual_digest = _archive_payload_sha256(archive["payload"])
            if not isinstance(stored_digest, str) or not hmac.compare_digest(
                stored_digest, actual_digest
            ):
                raise ValueError("Memory archive integrity check failed")
            stored_hmac = archive["payload_hmac"]
            key_version = archive["integrity_key_version"]
            if stored_hmac is not None:
                if key_version != 1:
                    raise ValueError("Unsupported memory archive integrity key version")
                try:
                    actual_hmac = _archive_payload_hmac(archive["payload"])
                except Exception as exc:
                    raise ValueError("Memory archive integrity key unavailable") from exc
                if not hmac.compare_digest(stored_hmac, actual_hmac):
                    raise ValueError("Memory archive integrity check failed")
            payload = json.loads(archive["payload"])
            if payload.get("version") != 1:
                raise ValueError("Unsupported memory archive version")
            memories = payload.get("memories", [])
            chats = payload.get("chats", [])
            if not isinstance(memories, list) or not isinstance(chats, list):
                raise ValueError("Invalid memory archive payload")
            if archive["operation"] == "delete_memory" and chats:
                raise ValueError("Invalid single-memory archive")
            if archive["operation"] == "forget_all" and not (memories or chats):
                raise ValueError("Empty forget-all archive")
            for row in memories:
                if not isinstance(row, dict) or row.get("user_id") != user_id:
                    raise ValueError("Archive ownership mismatch")
                if conn.execute("SELECT 1 FROM memories WHERE id = ?", (row.get("id"),)).fetchone():
                    raise ValueError("Memory ID conflict; refusing partial restore")
            for row in chats:
                if not isinstance(row, dict) or row.get("user_id") != user_id:
                    raise ValueError("Archive ownership mismatch")
                if conn.execute("SELECT 1 FROM chats WHERE id = ?", (row.get("id"),)).fetchone():
                    raise ValueError("Chat ID conflict; refusing partial restore")
            memory_columns = (
                "id, user_id, memory_type, content, importance, created_at, "
                "memory_tier, confidence, provenance, validation_status, superseded_by, updated_at"
            )
            memory_placeholders = ", ".join("?" for _ in memory_columns.split(", "))
            for row in memories:
                values = tuple(row.get(column.strip()) for column in memory_columns.split(", "))
                conn.execute(
                    f"INSERT INTO memories ({memory_columns}) VALUES ({memory_placeholders})",
                    values,
                )
            chat_columns = "id, user_id, title, message, response, created_at"
            chat_placeholders = ", ".join("?" for _ in chat_columns.split(", "))
            for row in chats:
                values = tuple(row.get(column.strip()) for column in chat_columns.split(", "))
                conn.execute(
                    f"INSERT INTO chats ({chat_columns}) VALUES ({chat_placeholders})",
                    values,
                )
        except (TypeError, ValueError, KeyError, sqlite3.Error):
            conn.rollback()
            raise
        cur = conn.execute(
            "UPDATE memory_archives SET restored_at = ? "
            "WHERE id = ? AND user_id = ? AND restored_at IS NULL",
            (_utc_now(), archive_id, user_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return {"restored": False, "memories_restored": 0, "chats_restored": 0}
        conn.commit()
        return {
            "restored": True,
            "memories_restored": len(memories),
            "chats_restored": len(chats),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_memory_archives(user_id: str, limit: int = 100) -> list[dict]:
    """List archive metadata only; never return archived memory/chat payloads."""
    if not user_id:
        return []
    init_memory_db()
    bounded_limit = max(1, min(int(limit or 100), 500))
    conn = _connect()
    try:
        rows = conn.execute(
            """SELECT id, operation, payload, payload_sha256, payload_hmac,
                      integrity_key_version, created_at, restored_at
               FROM memory_archives
               WHERE user_id = ?
               ORDER BY id DESC
               LIMIT ?""",
            (user_id, bounded_limit),
        ).fetchall()
        result = []
        for row in rows:
            memory_count = 0
            chat_count = 0
            integrity_status = "invalid"
            try:
                stored_digest = row["payload_sha256"]
                actual_digest = _archive_payload_sha256(row["payload"])
                if (
                    isinstance(stored_digest, str)
                    and hmac.compare_digest(stored_digest, actual_digest)
                ):
                    stored_hmac = row["payload_hmac"]
                    key_version = row["integrity_key_version"]
                    if stored_hmac is None:
                        integrity_status = "legacy_unkeyed"
                    elif key_version == 1:
                        try:
                            actual_hmac = _archive_payload_hmac(row["payload"])
                        except Exception:
                            integrity_status = "key_unavailable"
                        else:
                            integrity_status = (
                                "valid" if hmac.compare_digest(stored_hmac, actual_hmac)
                                else "invalid"
                            )
                    payload = None
                    if integrity_status in {"valid", "legacy_unkeyed"}:
                        payload = json.loads(row["payload"])
                    if (
                        isinstance(payload, dict)
                        and isinstance(payload.get("memories", []), list)
                        and isinstance(payload.get("chats", []), list)
                    ):
                        memories = payload.get("memories", [])
                        chats = payload.get("chats", [])
                        memory_count = len(memories)
                        chat_count = len(chats)
                    elif integrity_status in {"valid", "legacy_unkeyed"}:
                        integrity_status = "invalid"
            except (TypeError, ValueError):
                pass
            result.append({
                "archive_id": row["id"],
                "operation": row["operation"],
                "created_at": row["created_at"],
                "restored_at": row["restored_at"],
                "memories_count": memory_count,
                "chats_count": chat_count,
                "integrity_status": integrity_status,
            })
        return result
    finally:
        conn.close()


def permanently_purge_memory_archive(
    user_id: str, archive_id: int, *, confirm: bool = False
) -> bool:
    """Permanently remove one owned archive only after explicit confirmation."""
    if not user_id or confirm is not True:
        return False
    init_memory_db()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "DELETE FROM memory_archives WHERE id = ? AND user_id = ?",
            (archive_id, user_id),
        )
        conn.commit()
        return cur.rowcount == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def export_memories(user_id: str) -> dict:
    return {
        "user_id": user_id,
        "memories": list_memories(user_id, limit=1000),
        "recent_chats": recent_chats(user_id, limit=100),
        "exported_at": _utc_now(),
    }

def add_message(user_id: str, role: str, content: str):
    """Persist one conversation turn in the Memory V2 database."""
    role_value = (role or "").strip().lower()
    text = (content or "").strip()
    if not user_id or role_value not in {"user", "assistant", "system"} or not text:
        return False
    init_memory_db()
    conn = _connect()
    try:
        conn.execute(
            "INSERT INTO conversation_messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role_value, text, _utc_now()),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def get_history(user_id: str, last_n: int = 6) -> list[dict]:
    """Return V2 and legacy V1 messages in chronological order for one user.

    Legacy rows are read-only and remain in their source database. This
    read-through keeps existing conversations visible before explicit migration.
    """
    if not user_id:
        return []
    try:
        limit = max(1, min(int(last_n), 100))
    except (TypeError, ValueError):
        limit = 6
    init_memory_db()
    destination_path = _validated_memory_destination_path()
    configured_legacy_path = Path(os.path.abspath(Path(LEGACY_DB_PATH).expanduser()))
    legacy_path = (
        configured_legacy_path
        if not _path_has_symlink_or_junction(configured_legacy_path)
        else None
    )
    conn = _connect()
    legacy_conn = None
    try:
        combined = []
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_messages'"
        ).fetchone():
            combined.extend(
                (row["created_at"], 1, row["id"], row["role"], row["content"])
                for row in conn.execute(
                    "SELECT id, role, content, created_at FROM conversation_messages WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
            )

        if legacy_path is not None and legacy_path.is_file():
            if legacy_path == destination_path:
                legacy_conn = conn
            else:
                # A replaced or otherwise unsafe legacy source must not break
                # V2 reads; fail closed by omitting legacy read-through.
                try:
                    legacy_conn = _connect_legacy_source(legacy_path)
                except (OSError, ValueError):
                    legacy_conn = None
            if legacy_conn is not None:
                legacy_table = legacy_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations'"
                ).fetchone()
                if legacy_table:
                    combined.extend(
                        (row["timestamp"], 0, row["id"], row["role"], row["content"])
                        for row in legacy_conn.execute(
                            "SELECT id, role, content, timestamp FROM conversations WHERE user_id = ?",
                            (user_id,),
                        ).fetchall()
                    )

        # Migration copies preserve timestamps. Suppress only the matching
        # number of legacy rows, not every row with the same message identity:
        # identical messages can legitimately occur more than once.
        migrated_counts = {}
        for item in combined:
            if item[1] == 1:
                key = (item[0], item[3], item[4])
                migrated_counts[key] = migrated_counts.get(key, 0) + 1

        filtered = []
        for item in combined:
            key = (item[0], item[3], item[4])
            if item[1] == 0 and migrated_counts.get(key, 0) > 0:
                migrated_counts[key] -= 1
                continue
            filtered.append(item)
        combined = filtered
        combined.sort(key=lambda item: (item[0] or "", item[1], item[2]))
        recent = combined[-limit:]
        return [{"role": item[3], "content": item[4]} for item in recent]
    finally:
        if legacy_conn is not None and legacy_conn is not conn:
            legacy_conn.close()
        conn.close()


def clear_conversation_history(user_id: str) -> int:
    """Clear only conversation messages for a user; long-term memories remain."""
    if not user_id:
        return 0
    init_memory_db()
    conn = _connect()
    try:
        cur = conn.execute(
            "DELETE FROM conversation_messages WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def get_facts(user_id: str) -> dict:
    """Return V2 facts overlaid on legacy V1 facts without requiring migration."""
    if not user_id:
        return {}
    import json
    init_memory_db()
    destination_path = _validated_memory_destination_path()
    configured_legacy_path = Path(os.path.abspath(Path(LEGACY_DB_PATH).expanduser()))
    legacy_path = (
        configured_legacy_path
        if not _path_has_symlink_or_junction(configured_legacy_path)
        else None
    )
    conn = _connect()
    try:
        result = {}
        row = conn.execute(
            "SELECT facts FROM user_facts WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if legacy_path is not None and legacy_path != destination_path and legacy_path.is_file():
            try:
                legacy_conn = _connect_legacy_source(legacy_path)
            except (OSError, ValueError):
                # Keep V2 facts available while refusing an unsafe legacy source.
                legacy_conn = None
            if legacy_conn is not None:
                try:
                    table = legacy_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_facts'"
                    ).fetchone()
                    if table:
                        legacy_row = legacy_conn.execute(
                            "SELECT facts FROM user_facts WHERE user_id = ?", (user_id,)
                        ).fetchone()
                        if legacy_row:
                            try:
                                legacy_value = json.loads(legacy_row["facts"])
                                if isinstance(legacy_value, dict):
                                    result.update(legacy_value)
                            except (TypeError, ValueError):
                                pass
                finally:
                    legacy_conn.close()
        if row:
            try:
                v2_value = json.loads(row["facts"])
                if isinstance(v2_value, dict):
                    result.update(v2_value)
            except (TypeError, ValueError):
                pass
        return result
    finally:
        conn.close()


def update_facts(user_id: str, new_facts: dict) -> bool:
    """Merge structured facts without promoting them to validated memories."""
    if not user_id or not isinstance(new_facts, dict) or not new_facts:
        return False
    import json
    current = get_facts(user_id)
    current.update(new_facts)
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO user_facts (user_id, facts, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                facts = excluded.facts,
                updated_at = excluded.updated_at
            """,
            (user_id, json.dumps(current, ensure_ascii=False), _utc_now()),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def clear_user_facts(user_id: str) -> int:
    if not user_id:
        return 0
    init_memory_db()
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM user_facts WHERE user_id = ?", (user_id,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def _open_legacy_sqlite_for_cleanup(path: Path):
    """Open a legacy DB without following any directory or file symlink.

    Parent components are opened relative to pinned directory descriptors.
    Keep the final parent and file descriptors alive while SQLite is open.
    """
    import stat
    import sys

    if sys.platform != "linux" or not Path("/proc/self/fd").is_dir():
        raise ValueError(
            "Refusing legacy memory cleanup without pinned-descriptor SQLite support"
        )

    absolute = Path(os.path.abspath(path))
    if not absolute.name or absolute.name in {".", ".."}:
        raise ValueError("Invalid legacy SQLite database path")

    directory_flags = (
        os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    file_flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = os.open("/", directory_flags)
    fd = None
    conn = None

    def has_sidecars():
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                os.stat(absolute.name + suffix, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return True
        return False

    try:
        for component in absolute.parent.parts[1:]:
            next_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd

        if has_sidecars():
            raise ValueError(
                "Refusing to clear legacy memory while SQLite sidecar files exist"
            )

        fd = os.open(absolute.name, file_flags, dir_fd=parent_fd)
        opened = os.fstat(fd)
        current = os.stat(absolute.name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(opened.st_mode) or (
            opened.st_dev, opened.st_ino
        ) != (current.st_dev, current.st_ino):
            raise ValueError("Legacy SQLite database path changed during safe open")

        header = os.pread(fd, 20, 0)
        if (
            len(header) < 20
            or header[:16] != b"SQLite format 3\x00"
            or header[18:20] != b"\x01\x01"
        ):
            raise ValueError(
                "Refusing to clear legacy memory unless SQLite uses rollback-journal mode"
            )
        if has_sidecars():
            raise ValueError(
                "Refusing to clear legacy memory while SQLite sidecar files exist"
            )

        conn = sqlite3.connect(f"file:/proc/self/fd/{fd}?mode=rw", uri=True)
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
        if journal_mode != "delete":
            raise ValueError(
                "Refusing to clear legacy memory unless SQLite uses rollback-journal mode"
            )
        if has_sidecars():
            raise ValueError(
                "Refusing to clear legacy memory while SQLite sidecar files exist"
            )
        return fd, parent_fd, conn
    except Exception:
        if conn is not None:
            conn.close()
        if fd is not None:
            os.close(fd)
        os.close(parent_fd)
        raise

def clear_legacy_user_data(user_id: str) -> dict:
    """Clear legacy V1 rows for one user without touching other users.

    WAL databases and databases with SQLite sidecars are rejected because
    stdlib SQLite can create pathname-based sidecars during a write. When V1
    and V2 share a database, V2 clear functions already remove shared facts.
    """
    if not user_id:
        return {"history_deleted": 0, "facts_deleted": 0}
    configured_legacy_path = Path(LEGACY_DB_PATH).expanduser()
    absolute_legacy_path = Path(os.path.abspath(configured_legacy_path))
    path_parts = (absolute_legacy_path, *absolute_legacy_path.parents)
    for path_part in path_parts:
        is_junction = getattr(path_part, "is_junction", lambda: False)
        if path_part.is_symlink() or is_junction():
            raise ValueError(
                "Refusing to clear legacy memory through a symbolic link or junction"
            )
    legacy_path = absolute_legacy_path
    destination_path = _validated_memory_destination_path()
    if not legacy_path.is_file():
        return {"history_deleted": 0, "facts_deleted": 0}
    fd, parent_fd, conn = _open_legacy_sqlite_for_cleanup(legacy_path)
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        history_deleted = 0
        facts_deleted = 0
        if "conversations" in tables:
            cur = conn.execute(
                "DELETE FROM conversations WHERE user_id = ?", (user_id,)
            )
            history_deleted = cur.rowcount
        if legacy_path != destination_path and "user_facts" in tables:
            cur = conn.execute(
                "DELETE FROM user_facts WHERE user_id = ?", (user_id,)
            )
            facts_deleted = cur.rowcount
        conn.commit()
        return {
            "history_deleted": history_deleted,
            "facts_deleted": facts_deleted,
        }
    finally:
        conn.close()
        os.close(fd)
        os.close(parent_fd)




def preview_legacy_data(source_db_path=None):
    """Build a migration preview using read-only SQLite connections only.

    This function never initializes, creates, or writes the destination database.
    """
    destination_path = _validated_memory_destination_path()
    legacy_path = _validated_legacy_source_path(source_db_path)
    same_database = legacy_path == destination_path
    report = {
        "source_db": str(legacy_path),
        "destination_db": str(destination_path),
        "same_database": same_database,
        "dry_run": True,
        "conversations_available": 0,
        "conversations_to_copy": 0,
        "conversations_copied": 0,
        "facts_available": 0,
        "facts_to_copy": 0,
        "facts_copied": 0,
    }
    if not legacy_path.is_file():
        return report

    source_conn = None
    destination_conn = None
    try:
        source_conn = _connect_legacy_source(legacy_path)
        if same_database:
            destination_conn = source_conn
        elif destination_path.is_file():
            destination_conn = _connect_memory_destination(
                destination_path, readonly=True
            )

        source_tables = {
            row[0] for row in source_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        destination_tables = set()
        if destination_conn is not None:
            destination_tables = {
                row[0] for row in destination_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }

        if "conversations" in source_tables:
            legacy_messages = source_conn.execute(
                "SELECT user_id, role, content, timestamp FROM conversations ORDER BY id"
            ).fetchall()
            report["conversations_available"] = len(legacy_messages)
            existing_counts = {}
            if "conversation_messages" in destination_tables:
                for row in destination_conn.execute(
                    "SELECT user_id, role, content, created_at FROM conversation_messages"
                ).fetchall():
                    identity = tuple(row)
                    existing_counts[identity] = existing_counts.get(identity, 0) + 1
            legacy_counts = {}
            for row in legacy_messages:
                identity = tuple(row)
                legacy_counts[identity] = legacy_counts.get(identity, 0) + 1
            report["conversations_to_copy"] = sum(
                max(0, count - existing_counts.get(identity, 0))
                for identity, count in legacy_counts.items()
            ) if "conversation_messages" in destination_tables else len(legacy_messages)

        if "user_facts" in source_tables:
            legacy_facts = source_conn.execute(
                "SELECT user_id, facts, updated_at FROM user_facts ORDER BY user_id"
            ).fetchall()
            report["facts_available"] = len(legacy_facts)
            existing_users = set()
            if "user_facts" in destination_tables:
                existing_users = {
                    row[0] for row in destination_conn.execute(
                        "SELECT user_id FROM user_facts"
                    ).fetchall()
                }
            report["facts_to_copy"] = (
                sum(1 for row in legacy_facts if row[0] not in existing_users)
                if not same_database
                else 0
            )
        return report
    finally:
        if source_conn is not None:
            source_conn.close()
        if destination_conn is not None and destination_conn is not source_conn:
            destination_conn.close()


def migrate_legacy_data(source_db_path=None, dry_run=True):
    """Safely copy V1 conversations and missing facts into the V2 database.

    Dry-run is the default. The source database and its legacy tables are
    never modified. Existing V2 facts win on user_id conflicts.
    """
    destination_path = _validated_memory_destination_path()
    legacy_path = _validated_legacy_source_path(source_db_path)
    same_database = legacy_path == destination_path
    if dry_run:
        return preview_legacy_data(source_db_path)
    init_memory_db()

    report = {
        "source_db": str(legacy_path),
        "destination_db": str(destination_path),
        "same_database": same_database,
        "dry_run": bool(dry_run),
        "conversations_available": 0,
        "conversations_to_copy": 0,
        "conversations_copied": 0,
        "facts_available": 0,
        "facts_to_copy": 0,
        "facts_copied": 0,
    }
    if not same_database and not legacy_path.is_file():
        return report

    source_conn = None
    destination_conn = None
    try:
        if same_database:
            destination_conn = _connect_memory_destination(destination_path)
            source_conn = destination_conn
        else:
            source_conn = _connect_legacy_source(legacy_path)
            destination_conn = _connect_memory_destination(destination_path)

        source_tables = {
            row[0] for row in source_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        destination_tables = {
            row[0] for row in destination_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        legacy_messages = []
        if "conversations" in source_tables and "conversation_messages" in destination_tables:
            legacy_messages = source_conn.execute(
                """
                SELECT user_id, role, content, timestamp
                FROM conversations ORDER BY id
                """
            ).fetchall()
            existing_messages = {}
            for row in destination_conn.execute(
                """
                SELECT user_id, role, content, created_at
                FROM conversation_messages
                """
            ).fetchall():
                identity = tuple(row)
                existing_messages[identity] = existing_messages.get(identity, 0) + 1

            legacy_message_counts = {}
            for row in legacy_messages:
                identity = tuple(row)
                legacy_message_counts[identity] = legacy_message_counts.get(identity, 0) + 1

            report["conversations_available"] = len(legacy_messages)
            report["conversations_to_copy"] = sum(
                max(0, count - existing_messages.get(identity, 0))
                for identity, count in legacy_message_counts.items()
            )

        legacy_facts = []
        if "user_facts" in source_tables and "user_facts" in destination_tables:
            legacy_facts = source_conn.execute(
                "SELECT user_id, facts, updated_at FROM user_facts ORDER BY user_id"
            ).fetchall()
            existing_fact_users = {
                row[0] for row in destination_conn.execute(
                    "SELECT user_id FROM user_facts"
                ).fetchall()
            }
            report["facts_available"] = len(legacy_facts)
            if not same_database:
                report["facts_to_copy"] = sum(
                    1 for row in legacy_facts if row[0] not in existing_fact_users
                )

        if dry_run:
            return report

        destination_conn.execute("BEGIN IMMEDIATE")
        if report["conversations_to_copy"]:
            existing_messages = {}
            for row in destination_conn.execute(
                """
                SELECT user_id, role, content, created_at
                FROM conversation_messages
                """
            ).fetchall():
                identity = tuple(row)
                existing_messages[identity] = existing_messages.get(identity, 0) + 1

            for row in legacy_messages:
                identity = tuple(row)
                if existing_messages.get(identity, 0) > 0:
                    existing_messages[identity] -= 1
                    continue
                destination_conn.execute(
                    """
                    INSERT INTO conversation_messages
                        (user_id, role, content, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    identity,
                )
                report["conversations_copied"] += 1

        if report["facts_to_copy"]:
            existing_fact_users = {
                row[0] for row in destination_conn.execute(
                    "SELECT user_id FROM user_facts"
                ).fetchall()
            }
            for user_id, facts, updated_at in legacy_facts:
                if user_id in existing_fact_users:
                    continue
                destination_conn.execute(
                    """
                    INSERT INTO user_facts (user_id, facts, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (user_id, facts, updated_at),
                )
                existing_fact_users.add(user_id)
                report["facts_copied"] += 1

        destination_conn.commit()
        return report
    except Exception:
        if destination_conn is not None:
            destination_conn.rollback()
        raise
    finally:
        if source_conn is not None:
            source_conn.close()
        if destination_conn is not None and destination_conn is not source_conn:
            destination_conn.close()
