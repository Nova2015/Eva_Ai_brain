import json
import sqlite3

import pytest


def _create_legacy_database(path, rows=None, facts=None):
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_facts (
            user_id TEXT PRIMARY KEY,
            facts TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    for row in rows or []:
        conn.execute(
            """
            INSERT INTO conversations (user_id, role, content, timestamp)
            VALUES (?, ?, ?, ?)
            """,
            row,
        )
    for user_id, value, updated_at in facts or []:
        conn.execute(
            "INSERT INTO user_facts (user_id, facts, updated_at) VALUES (?, ?, ?)",
            (user_id, json.dumps(value), updated_at),
        )
    conn.commit()
    conn.close()


def test_same_database_migration_is_dry_run_by_default_and_idempotent(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    db_path = tmp_path / "memory.db"
    monkeypatch.setattr(store, "DB_PATH", db_path)
    manager = MemoryV2Manager()
    _create_legacy_database(
        db_path,
        rows=[
            ("user-a", "user", "old question", "2026-01-01T10:00:00"),
            ("user-a", "assistant", "old answer", "2026-01-01T10:00:01"),
        ],
        facts=[("user-a", {"profession": "engineer"}, "2026-01-01")],
    )

    import hashlib
    before_preview = hashlib.sha256(db_path.read_bytes()).hexdigest()

    preview = manager.migrate_legacy_data(source_db_path=db_path)
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_preview
    assert preview["same_database"] is True
    assert preview["dry_run"] is True
    assert preview["conversations_available"] == 2
    assert preview["conversations_to_copy"] == 2
    assert preview["conversations_copied"] == 0
    assert preview["facts_available"] == 1
    assert preview["facts_to_copy"] == 0

    assert manager.get_history("user-a") == []
    migrated = manager.migrate_legacy_data(source_db_path=db_path, dry_run=False)
    assert migrated["conversations_copied"] == 2
    assert manager.get_history("user-a") == [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
    ]

    # The V2 read-through must not duplicate rows that migration copied.
    assert manager.get_history("user-a", last_n=10) == [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
    ]

    repeated = manager.migrate_legacy_data(source_db_path=db_path, dry_run=False)
    assert repeated["conversations_to_copy"] == 0
    assert repeated["conversations_copied"] == 0

    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 2
    conn.close()


def test_separate_database_migration_preserves_existing_v2_facts(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    source = tmp_path / "legacy.db"
    destination = tmp_path / "v2.db"
    _create_legacy_database(
        source,
        rows=[("user-a", "user", "legacy conversation", "2026-02-01T09:00:00")],
        facts=[
            ("user-a", {"profession": "legacy engineer"}, "2026-01-01"),
            ("user-b", {"location": "Pune"}, "2026-01-02"),
        ],
    )

    monkeypatch.setattr(store, "DB_PATH", destination)
    manager = MemoryV2Manager()
    manager.update_facts("user-a", {"profession": "current V2 engineer"})

    preview = manager.migrate_legacy_data(source_db_path=source)
    assert preview["same_database"] is False
    assert preview["conversations_to_copy"] == 1
    assert preview["facts_available"] == 2
    assert preview["facts_to_copy"] == 1
    assert manager.get_history("user-a") == []

    result = manager.migrate_legacy_data(source_db_path=source, dry_run=False)
    assert result["conversations_copied"] == 1
    assert result["facts_copied"] == 1
    assert manager.get_facts("user-a") == {"profession": "current V2 engineer"}
    assert manager.get_facts("user-b") == {"location": "Pune"}

    repeated = manager.migrate_legacy_data(source_db_path=source, dry_run=False)
    assert repeated["conversations_copied"] == 0
    assert repeated["facts_copied"] == 0

    source_conn = sqlite3.connect(source)
    assert source_conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1
    source_conn.close()


def test_missing_legacy_database_returns_empty_migration_report(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "v2.db")
    manager = MemoryV2Manager()
    result = manager.migrate_legacy_data(source_db_path=tmp_path / "missing.db")

    assert result["conversations_available"] == 0
    assert result["conversations_to_copy"] == 0
    assert result["facts_available"] == 0
    assert result["facts_to_copy"] == 0


def test_separate_database_migration_never_modifies_legacy_source(tmp_path, monkeypatch):
    import hashlib
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    source = tmp_path / "legacy-source.db"
    destination = tmp_path / "v2-destination.db"
    _create_legacy_database(
        source,
        rows=[
            ("user-a", "user", "legacy source question", "2026-03-01T10:00:00"),
            ("user-b", "assistant", "other user legacy answer", "2026-03-01T10:00:01"),
        ],
        facts=[("user-a", {"profession": "engineer"}, "2026-03-01")],
    )

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    original_digest = digest(source)
    monkeypatch.setattr(store, "DB_PATH", destination)
    manager = MemoryV2Manager()

    preview = manager.migrate_legacy_data(source_db_path=source)
    assert preview["dry_run"] is True
    assert digest(source) == original_digest
    assert not destination.exists() or destination.stat().st_size > 0

    copied = manager.migrate_legacy_data(source_db_path=source, dry_run=False)
    assert copied["conversations_copied"] == 2
    assert copied["facts_copied"] == 1
    assert digest(source) == original_digest

    assert manager.get_history("user-a") == [
        {"role": "user", "content": "legacy source question"},
    ]
    assert manager.get_history("user-b") == [
        {"role": "assistant", "content": "other user legacy answer"},
    ]

def test_separate_database_path_with_spaces_and_hash_migrates_read_only(
    tmp_path, monkeypatch
):
    import hashlib
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    source_dir = tmp_path / "legacy # archive"
    source_dir.mkdir()
    source = source_dir / "legacy source.db"
    destination = tmp_path / "v2-destination.db"
    _create_legacy_database(
        source,
        rows=[("user-a", "user", "special path question", "2026-04-01T10:00:00")],
    )
    original_digest = hashlib.sha256(source.read_bytes()).hexdigest()

    monkeypatch.setattr(store, "DB_PATH", destination)
    manager = MemoryV2Manager()
    result = manager.migrate_legacy_data(source_db_path=source, dry_run=False)

    assert result["conversations_copied"] == 1
    assert manager.get_history("user-a") == [
        {"role": "user", "content": "special path question"},
    ]
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original_digest

def test_migration_preserves_identical_legacy_messages_and_is_idempotent(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    source = tmp_path / "legacy-duplicates.db"
    destination = tmp_path / "v2-duplicates.db"
    duplicate = ("user-a", "user", "repeat this question", "2026-05-01T10:00:00")
    _create_legacy_database(source, rows=[duplicate, duplicate])

    monkeypatch.setattr(store, "DB_PATH", destination)
    manager = MemoryV2Manager()

    preview = manager.migrate_legacy_data(source_db_path=source)
    assert preview["conversations_available"] == 2
    assert preview["conversations_to_copy"] == 2

    result = manager.migrate_legacy_data(source_db_path=source, dry_run=False)
    assert result["conversations_copied"] == 2
    assert manager.get_history("user-a") == [
        {"role": "user", "content": "repeat this question"},
        {"role": "user", "content": "repeat this question"},
    ]

    repeated = manager.migrate_legacy_data(source_db_path=source, dry_run=False)
    assert repeated["conversations_to_copy"] == 0
    assert repeated["conversations_copied"] == 0

def test_migration_rolls_back_all_destination_writes_on_insert_failure(
    tmp_path, monkeypatch
):
    import pytest
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    source = tmp_path / "legacy-rollback.db"
    destination = tmp_path / "v2-rollback.db"
    _create_legacy_database(
        source,
        rows=[
            ("user-a", "user", "first message", "2026-06-01T10:00:00"),
            ("user-a", "assistant", "abort this insert", "2026-06-01T10:00:01"),
        ],
        facts=[("user-a", {"profession": "engineer"}, "2026-06-01")],
    )

    monkeypatch.setattr(store, "DB_PATH", destination)
    manager = MemoryV2Manager()

    conn = sqlite3.connect(destination)
    conn.execute(
        """
        CREATE TRIGGER reject_selected_legacy_message
        BEFORE INSERT ON conversation_messages
        WHEN NEW.content = 'abort this insert'
        BEGIN
            SELECT RAISE(ABORT, 'simulated migration write failure');
        END
        """
    )
    conn.commit()
    conn.close()

    with pytest.raises(sqlite3.IntegrityError, match="simulated migration write failure"):
        manager.migrate_legacy_data(source_db_path=source, dry_run=False)

    conn = sqlite3.connect(destination)
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM user_facts").fetchone()[0] == 0
    conn.execute("DROP TRIGGER reject_selected_legacy_message")
    conn.commit()
    conn.close()

    retry = manager.migrate_legacy_data(source_db_path=source, dry_run=False)
    assert retry["conversations_copied"] == 2
    assert retry["facts_copied"] == 1
    assert manager.get_history("user-a") == [
        {"role": "user", "content": "first message"},
        {"role": "assistant", "content": "abort this insert"},
    ]
    assert manager.get_facts("user-a") == {"profession": "engineer"}



def test_migration_rolls_back_conversations_when_fact_insert_fails(
    tmp_path, monkeypatch
):
    import pytest
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    source = tmp_path / "legacy-fact-rollback.db"
    destination = tmp_path / "v2-fact-rollback.db"
    _create_legacy_database(
        source,
        rows=[
            ("user-a", "user", "copied before fact failure", "2026-07-01T10:00:00"),
        ],
        facts=[("user-a", {"profession": "engineer"}, "2026-07-01")],
    )

    monkeypatch.setattr(store, "DB_PATH", destination)
    manager = MemoryV2Manager()

    conn = sqlite3.connect(destination)
    conn.execute(
        """
        CREATE TRIGGER reject_legacy_fact
        BEFORE INSERT ON user_facts
        WHEN NEW.user_id = 'user-a'
        BEGIN
            SELECT RAISE(ABORT, 'simulated fact migration failure');
        END
        """
    )
    conn.commit()
    conn.close()

    with pytest.raises(sqlite3.IntegrityError, match="simulated fact migration failure"):
        manager.migrate_legacy_data(source_db_path=source, dry_run=False)

    conn = sqlite3.connect(destination)
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM user_facts").fetchone()[0] == 0
    conn.execute("DROP TRIGGER reject_legacy_fact")
    conn.commit()
    conn.close()

    retry = manager.migrate_legacy_data(source_db_path=source, dry_run=False)
    assert retry["conversations_copied"] == 1
    assert retry["facts_copied"] == 1
    assert manager.get_history("user-a") == [
        {"role": "user", "content": "copied before fact failure"},
    ]
    assert manager.get_facts("user-a") == {"profession": "engineer"}


def test_preview_counts_match_actual_partial_migration_with_duplicates_and_facts(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    source = tmp_path / "legacy-partial-preview.db"
    destination = tmp_path / "v2-partial-preview.db"
    repeated = ("user-a", "user", "same legacy message", "2026-08-03T10:00:00")
    _create_legacy_database(
        source,
        rows=[repeated, repeated, repeated],
        facts=[
            ("user-a", {"profession": "legacy"}, "2026-08-03"),
            ("user-b", {"location": "Pune"}, "2026-08-03"),
        ],
    )

    monkeypatch.setattr(store, "DB_PATH", destination)
    manager = MemoryV2Manager()
    conn = sqlite3.connect(destination)
    conn.execute(
        """
        INSERT INTO conversation_messages (user_id, role, content, created_at)
        VALUES (?, ?, ?, ?)
        """,
        ("user-a", "user", "same legacy message", "2026-08-03T10:00:00"),
    )
    conn.commit()
    conn.close()
    manager.update_facts("user-a", {"profession": "current V2"})

    preview = store.preview_legacy_data(source_db_path=source)
    assert preview["conversations_available"] == 3
    assert preview["conversations_to_copy"] == 2
    assert preview["facts_available"] == 2
    assert preview["facts_to_copy"] == 1

    migrated = manager.migrate_legacy_data(source_db_path=source, dry_run=False)
    assert migrated["conversations_copied"] == preview["conversations_to_copy"]
    assert migrated["facts_copied"] == preview["facts_to_copy"]
    assert manager.get_history("user-a") == [
        {"role": "user", "content": "same legacy message"},
        {"role": "user", "content": "same legacy message"},
        {"role": "user", "content": "same legacy message"},
    ]
    assert manager.get_facts("user-a") == {"profession": "current V2"}
    assert manager.get_facts("user-b") == {"location": "Pune"}


def test_read_only_preview_does_not_create_destination_or_modify_source(
    tmp_path, monkeypatch
):
    import hashlib
    from memory import memory_store as store

    source = tmp_path / "legacy-preview.db"
    destination = tmp_path / "missing-v2.db"
    _create_legacy_database(
        source,
        rows=[("user-a", "user", "preview only", "2026-08-01T10:00:00")],
        facts=[("user-a", {"profession": "engineer"}, "2026-08-01")],
    )
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setattr(store, "DB_PATH", destination)

    report = store.preview_legacy_data(source_db_path=source)

    assert report["dry_run"] is True
    assert report["conversations_available"] == 1
    assert report["conversations_to_copy"] == 1
    assert report["facts_available"] == 1
    # A missing destination will be initialized during migration, so all
    # legacy facts are eligible to copy even though preview must not create it.
    assert report["facts_to_copy"] == 1
    assert not destination.exists()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before


def test_read_only_preview_does_not_modify_existing_destination(
    tmp_path, monkeypatch
):
    import hashlib
    from memory import memory_store as store

    source = tmp_path / "legacy-preview-existing.db"
    destination = tmp_path / "v2-preview-existing.db"
    _create_legacy_database(
        source,
        rows=[("user-a", "user", "not yet copied", "2026-08-02T10:00:00")],
        facts=[("user-a", {"profession": "engineer"}, "2026-08-02")],
    )
    # An existing destination with the V2 table is inspected, never initialized.
    conn = sqlite3.connect(destination)
    conn.execute(
        """
        CREATE TABLE conversation_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()
    before = hashlib.sha256(destination.read_bytes()).hexdigest()
    monkeypatch.setattr(store, "DB_PATH", destination)

    report = store.preview_legacy_data(source_db_path=source)

    assert report["conversations_to_copy"] == 1
    # The destination has no user_facts table yet; migration initialization
    # creates it, so the preview must still count this missing fact.
    assert report["facts_to_copy"] == 1
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("operation", ["preview", "migrate"])
def test_memory_destination_replacement_during_sqlite_open_is_rejected(
    tmp_path, monkeypatch, operation
):
    import pytest
    from memory import memory_store as store

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory-race-destination.db")
    source = tmp_path / "legacy-race-source.db"
    destination = tmp_path / "memory-race-destination.db"
    protected = tmp_path / "protected-race-target.db"
    displaced = tmp_path / "original-destination.db"
    _create_legacy_database(
        source,
        rows=[("user-a", "user", "must not reach protected DB", "2026-09-01T10:00:00")],
    )

    protected_conn = sqlite3.connect(protected)
    protected_conn.execute(
        "CREATE TABLE protected_data (value TEXT NOT NULL)"
    )
    protected_conn.execute(
        "INSERT INTO protected_data VALUES ('must remain unchanged')"
    )
    protected_conn.commit()
    protected_conn.close()

    if operation == "preview":
        existing = sqlite3.connect(destination)
        existing.execute(
            "CREATE TABLE conversation_messages ("
            "id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, "
            "content TEXT, created_at TEXT)"
        )
        existing.commit()
        existing.close()

    original_connect = store.sqlite3.connect
    destination_open_count = 0
    swapped = False

    def replace_destination_during_open(database, *args, **kwargs):
        nonlocal destination_open_count, swapped
        if str(destination) in str(database) and not swapped:
            destination_open_count += 1
            # Migration initializes the V2 database first; replace it only
            # for the subsequent migration connection.
            target_open = 2 if operation == "migrate" else 1
            if destination_open_count == target_open:
                destination.rename(displaced)
                try:
                    destination.symlink_to(protected)
                except (NotImplementedError, OSError):
                    displaced.rename(destination)
                    pytest.skip("Symbolic links are unavailable in this environment")
                swapped = True
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(store.sqlite3, "connect", replace_destination_during_open)

    with pytest.raises(
        ValueError,
        match="symbolic link or junction|changed while opening SQLite",
    ):
        if operation == "preview":
            store.preview_legacy_data(source_db_path=source)
        else:
            store.migrate_legacy_data(source_db_path=source, dry_run=False)

    assert swapped is True
    assert destination.is_symlink()

    verify = original_connect(protected)
    assert verify.execute(
        "SELECT value FROM protected_data"
    ).fetchone()[0] == "must remain unchanged"
    assert verify.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='conversation_messages'"
    ).fetchone() is None
    verify.close()


@pytest.mark.parametrize("operation", ["preview", "migrate"])
def test_legacy_source_replacement_during_sqlite_open_is_rejected(
    tmp_path, monkeypatch, operation
):
    from memory import memory_store as store

    source = tmp_path / "legacy-race-source.db"
    displaced = tmp_path / "original-legacy-source.db"
    replacement = tmp_path / "replacement-legacy-source.db"
    destination = tmp_path / "memory-race-destination.db"
    _create_legacy_database(
        source,
        rows=[("user-a", "user", "original source row", "2026-10-01T10:00:00")],
    )
    _create_legacy_database(
        replacement,
        rows=[("user-a", "user", "replacement row must not be read", "2026-10-02T10:00:00")],
    )
    monkeypatch.setattr(store, "DB_PATH", destination)

    original_connect = store.sqlite3.connect
    swapped = False

    def replace_source_before_open(database, *args, **kwargs):
        nonlocal swapped
        if not swapped and str(database).startswith(source.as_uri()):
            swapped = True
            source.rename(displaced)
            replacement.rename(source)
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(store.sqlite3, "connect", replace_source_before_open)

    with pytest.raises(ValueError, match="Legacy source changed while opening SQLite"):
        if operation == "preview":
            store.preview_legacy_data(source_db_path=source)
        else:
            store.migrate_legacy_data(source_db_path=source, dry_run=False)

    assert swapped is True
    assert displaced.exists()
    assert source.exists()
    # The replacement source remains unchanged; the connection was rejected
    # before any legacy rows could be copied into the V2 destination.
    verify = original_connect(source)
    assert verify.execute(
        "SELECT content FROM conversations WHERE user_id = 'user-a'"
    ).fetchone()[0] == "replacement row must not be read"
    verify.close()
    if destination.exists():
        destination_conn = original_connect(destination)
        if operation == "migrate":
            assert destination_conn.execute(
                "SELECT COUNT(*) FROM conversation_messages"
            ).fetchone()[0] == 0
        destination_conn.close()
