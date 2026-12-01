def _save_validated_memory(manager, *args, **kwargs):
    """Create an unvalidated memory, then explicitly promote it."""
    validation_status = kwargs.pop("validation_status", "unvalidated")
    kwargs.pop("memory_tier", None)
    confidence = kwargs.get("confidence", 0.5)
    memory_id = manager.save_memory(*args, **kwargs)
    assert manager.validate_memory(
        args[0], memory_id,
        validation_status=validation_status,
        confidence=confidence,
    ) is True
    return memory_id


import pytest


def test_memory_v2_conversation_history_isolated_and_ordered(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()

    assert manager.add_message("user-a", "user", "first question")
    assert manager.add_message("user-a", "assistant", "first answer")
    assert manager.add_message("user-a", "user", "second question")
    assert manager.add_message("user-b", "user", "private other-user message")

    assert manager.get_history("user-a", last_n=2) == [
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "second question"},
    ]
    assert manager.get_history("user-b") == [
        {"role": "user", "content": "private other-user message"},
    ]


def test_memory_v2_rejects_invalid_conversation_messages(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()

    assert manager.add_message("user-a", "tool", "unexpected role") is False
    assert manager.add_message("user-a", "user", "   ") is False
    assert manager.add_message("", "user", "missing user") is False
    assert manager.get_history("user-a") == []


def test_clearing_conversation_history_preserves_long_term_memory(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    manager.add_message("user-a", "user", "temporary chat")
    memory_id = _save_validated_memory(manager,
        "user-a",
        "EVA project preference",
        memory_type="project",
        memory_tier="episodic",
        validation_status="user_confirmed",
        provenance="user_explicit",
        confidence=1.0,
    )

    assert manager.clear_conversation_history("user-a") == 1
    assert manager.get_history("user-a") == []
    assert manager.list_memories("user-a")[0]["id"] == memory_id



def test_memory_v2_structured_facts_are_isolated_and_merged(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()

    assert manager.update_facts("user-a", {"profession": "engineer"})
    assert manager.update_facts("user-a", {"location": "Pune"})
    assert manager.update_facts("user-b", {"profession": "designer"})
    assert manager.get_facts("user-a") == {
        "profession": "engineer",
        "location": "Pune",
    }
    assert manager.get_facts("user-b") == {"profession": "designer"}


def test_memory_v2_legacy_fact_extraction_and_summary(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()

    assert manager.extract_and_save_facts(
        "user-a", "My name is Keshav. I work as Mechanical Engineer."
    )
    assert manager.get_facts("user-a") == {
        "name": "Keshav",
        "profession": "Mechanical Engineer",
    }
    manager.add_message("user-a", "user", "Please remember this project.")
    assert "Known facts:" in manager.get_memory_summary("user-a")
    assert "Recent chat:" in manager.get_memory_summary("user-a")


def test_memory_v2_clear_legacy_memory_preserves_long_term_memories(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    manager.add_message("user-a", "user", "temporary chat")
    manager.update_facts("user-a", {"profession": "engineer"})
    memory_id = _save_validated_memory(manager,
        "user-a",
        "EVA project preference",
        memory_type="project",
        memory_tier="episodic",
        validation_status="user_confirmed",
        provenance="user_explicit",
        confidence=1.0,
    )

    result = manager.clear_user_memory("user-a")
    assert result["history_deleted"] == 1
    assert result["facts_deleted"] == 1
    assert manager.get_history("user-a") == []
    assert manager.get_facts("user-a") == {}
    assert manager.list_memories("user-a")[0]["id"] == memory_id



def test_memory_v2_history_reads_legacy_rows_without_migration(tmp_path, monkeypatch):
    import sqlite3
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    destination = tmp_path / "v2.db"
    legacy = tmp_path / "legacy.db"
    monkeypatch.setattr(store, "DB_PATH", destination)
    monkeypatch.setattr(store, "LEGACY_DB_PATH", legacy)

    legacy_conn = sqlite3.connect(legacy)
    legacy_conn.execute(
        """
        CREATE TABLE conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL
        )
        """
    )
    legacy_conn.executemany(
        "INSERT INTO conversations (user_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        [
            ("user-a", "user", "legacy question", "2026-01-01T10:00:00"),
            ("user-a", "assistant", "legacy answer", "2026-01-01T10:00:01"),
            ("user-b", "user", "other user's private message", "2026-01-01T10:00:02"),
        ],
    )
    legacy_conn.commit()
    legacy_conn.close()

    manager = MemoryV2Manager()
    assert manager.add_message("user-a", "user", "new V2 question")
    history = manager.get_history("user-a", last_n=10)
    assert history[:2] == [
        {"role": "user", "content": "legacy question"},
        {"role": "assistant", "content": "legacy answer"},
    ]
    assert history[-1] == {"role": "user", "content": "new V2 question"}
    assert all("other user's" not in item["content"] for item in history)

    source_conn = sqlite3.connect(legacy)
    assert source_conn.execute(
        "SELECT COUNT(*) FROM conversations WHERE user_id = ?", ("user-a",)
    ).fetchone()[0] == 2
    source_conn.close()


def test_clear_user_memory_removes_legacy_rows_across_separate_database(tmp_path, monkeypatch):
    import sqlite3
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    destination = tmp_path / "v2.db"
    legacy = tmp_path / "legacy.db"
    monkeypatch.setattr(store, "DB_PATH", destination)
    monkeypatch.setattr(store, "LEGACY_DB_PATH", legacy)

    conn = sqlite3.connect(legacy)
    conn.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, content TEXT, timestamp TEXT)"
    )
    conn.execute(
        "CREATE TABLE user_facts (user_id TEXT PRIMARY KEY, facts TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.executemany(
        "INSERT INTO conversations (user_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        [
            ("user-a", "user", "legacy user-a chat", "2026-01-01"),
            ("user-b", "user", "legacy user-b private chat", "2026-01-02"),
        ],
    )
    conn.executemany(
        "INSERT INTO user_facts (user_id, facts, updated_at) VALUES (?, ?, ?)",
        [
            ("user-a", "{}", "2026-01-01"),
            ("user-b", "{}", "2026-01-02"),
        ],
    )
    conn.commit()
    conn.close()

    manager = MemoryV2Manager()
    manager.add_message("user-a", "user", "new V2 chat")
    manager.update_facts("user-a", {"profession": "engineer"})
    result = manager.clear_user_memory("user-a")

    assert result["history_deleted"] == 2
    assert result["facts_deleted"] == 2
    assert manager.get_history("user-a") == []
    assert manager.get_facts("user-a") == {}

    conn = sqlite3.connect(legacy)
    assert conn.execute("SELECT COUNT(*) FROM conversations WHERE user_id='user-a'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM user_facts WHERE user_id='user-a'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM conversations WHERE user_id='user-b'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM user_facts WHERE user_id='user-b'").fetchone()[0] == 1
    conn.close()


def test_memory_v2_reads_legacy_facts_without_migration_and_v2_wins(tmp_path, monkeypatch):
    import json
    import sqlite3
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    destination = tmp_path / "v2.db"
    legacy = tmp_path / "legacy.db"
    monkeypatch.setattr(store, "DB_PATH", destination)
    monkeypatch.setattr(store, "LEGACY_DB_PATH", legacy)

    conn = sqlite3.connect(legacy)
    conn.execute(
        "CREATE TABLE user_facts (user_id TEXT PRIMARY KEY, facts TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO user_facts VALUES (?, ?, ?)",
        ("user-a", json.dumps({"profession": "legacy engineer", "location": "Pune"}), "2026-01-01"),
    )
    conn.commit()
    conn.close()

    manager = MemoryV2Manager()
    assert manager.get_facts("user-a") == {
        "profession": "legacy engineer",
        "location": "Pune",
    }
    assert manager.update_facts("user-a", {"profession": "V2 engineer"})
    assert manager.get_facts("user-a") == {
        "profession": "V2 engineer",
        "location": "Pune",
    }
    assert manager.get_facts("user-b") == {}


@pytest.mark.parametrize("reader", ["history", "facts"])
def test_memory_read_through_refuses_symlinked_legacy_database(tmp_path, monkeypatch, reader):
    import json
    import sqlite3
    from memory import memory_store as store

    target = tmp_path / "actual-legacy.db"
    conn = sqlite3.connect(target)
    conn.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, content TEXT, timestamp TEXT)"
    )
    conn.execute(
        "INSERT INTO conversations VALUES (1, 'user-a', 'user', 'private legacy message', '2026-01-01')"
    )
    conn.execute(
        "CREATE TABLE user_facts (user_id TEXT PRIMARY KEY, facts TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO user_facts VALUES (?, ?, ?)",
        ("user-a", json.dumps({"private_fact": "must not be read"}), "2026-01-01"),
    )
    conn.commit()
    conn.close()

    linked = tmp_path / "legacy.db"
    try:
        linked.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("Symbolic links are unavailable in this environment")

    monkeypatch.setattr(store, "LEGACY_DB_PATH", linked)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory-v2.db")

    if reader == "history":
        assert store.get_history("user-a") == []
    else:
        assert store.get_facts("user-a") == {}

    # The symlink target remains untouched and available only through its real path.
    verify = sqlite3.connect(target)
    if reader == "history":
        assert verify.execute(
            "SELECT content FROM conversations WHERE user_id = 'user-a'"
        ).fetchone()[0] == "private legacy message"
    else:
        assert json.loads(verify.execute(
            "SELECT facts FROM user_facts WHERE user_id = 'user-a'"
        ).fetchone()[0]) == {"private_fact": "must not be read"}
    verify.close()


def test_clear_legacy_user_data_refuses_symbolic_link_target(tmp_path, monkeypatch):
    import sqlite3

    from memory import memory_store as store

    target = tmp_path / "actual-legacy.db"
    conn = sqlite3.connect(target)
    conn.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, content TEXT, timestamp TEXT)"
    )
    conn.execute(
        "INSERT INTO conversations (user_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        ("user-a", "user", "must remain", "2026-01-01"),
    )
    conn.commit()
    conn.close()

    link = tmp_path / "legacy.db"
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("Symbolic links are unavailable in this environment")

    monkeypatch.setattr(store, "LEGACY_DB_PATH", link)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory-v2.db")

    with pytest.raises(ValueError, match="symbolic link"):
        store.clear_legacy_user_data("user-a")

    conn = sqlite3.connect(target)
    assert conn.execute("SELECT content FROM conversations").fetchone()[0] == "must remain"
    conn.close()


def test_clear_legacy_user_data_refuses_symlinked_parent_directory(tmp_path, monkeypatch):
    import sqlite3

    from memory import memory_store as store

    real_directory = tmp_path / "real"
    real_directory.mkdir()
    target = real_directory / "legacy.db"
    conn = sqlite3.connect(target)
    conn.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, content TEXT, timestamp TEXT)"
    )
    conn.execute(
        "INSERT INTO conversations (user_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        ("user-a", "user", "must remain", "2026-01-01"),
    )
    conn.commit()
    conn.close()

    linked_directory = tmp_path / "linked"
    try:
        linked_directory.symlink_to(real_directory, target_is_directory=True)
    except (NotImplementedError, OSError):
        pytest.skip("Directory symbolic links are unavailable in this environment")

    monkeypatch.setattr(store, "LEGACY_DB_PATH", linked_directory / "legacy.db")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory-v2.db")

    with pytest.raises(ValueError, match="symbolic link or junction"):
        store.clear_legacy_user_data("user-a")

    conn = sqlite3.connect(target)
    assert conn.execute("SELECT content FROM conversations").fetchone()[0] == "must remain"
    conn.close()



def test_clear_legacy_user_data_refuses_wal_database(tmp_path, monkeypatch):
    import sqlite3

    from memory import memory_store as store

    legacy = tmp_path / "legacy-wal.db"
    conn = sqlite3.connect(legacy)
    conn.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, content TEXT, timestamp TEXT)"
    )
    conn.execute(
        "INSERT INTO conversations (user_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        ("user-a", "user", "must remain", "2026-01-01"),
    )
    wal_mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower()
    conn.commit()
    conn.close()
    if wal_mode != "wal":
        pytest.skip("SQLite WAL mode is unavailable on this runner filesystem")

    monkeypatch.setattr(store, "LEGACY_DB_PATH", legacy)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory-v2.db")

    with pytest.raises(ValueError, match="rollback-journal mode"):
        store.clear_legacy_user_data("user-a")

    conn = sqlite3.connect(legacy)
    assert conn.execute("SELECT content FROM conversations").fetchone()[0] == "must remain"
    conn.close()


def test_clear_legacy_user_data_refuses_wal_header(tmp_path, monkeypatch):
    import sqlite3

    from memory import memory_store as store

    legacy = tmp_path / "legacy-wal-header.db"
    conn = sqlite3.connect(legacy)
    conn.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, content TEXT)"
    )
    conn.execute(
        "INSERT INTO conversations (user_id, content) VALUES (?, ?)",
        ("user-a", "must remain"),
    )
    conn.commit()
    conn.close()

    # SQLite database header bytes 18 and 19 identify the read/write format.
    # Value 2 denotes WAL; mutate only the header so this test is portable to
    # filesystems where SQLite cannot enable WAL mode.
    with legacy.open("r+b") as database_file:
        database_file.seek(18)
        database_file.write(b"\\x02\\x02")

    monkeypatch.setattr(store, "LEGACY_DB_PATH", legacy)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory-v2.db")

    with pytest.raises(ValueError, match="rollback-journal mode"):
        store.clear_legacy_user_data("user-a")


def test_clear_legacy_user_data_refuses_existing_sqlite_sidecar(tmp_path, monkeypatch):
    import sqlite3

    from memory import memory_store as store

    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, content TEXT)"
    )
    conn.execute(
        "INSERT INTO conversations (user_id, content) VALUES (?, ?)",
        ("user-a", "must remain"),
    )
    conn.commit()
    conn.close()
    (tmp_path / "legacy.db-wal").write_bytes(b"untrusted sidecar")

    monkeypatch.setattr(store, "LEGACY_DB_PATH", legacy)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory-v2.db")

    with pytest.raises(ValueError, match="sidecar files exist"):
        store.clear_legacy_user_data("user-a")

    conn = sqlite3.connect(legacy)
    assert conn.execute("SELECT content FROM conversations").fetchone()[0] == "must remain"
    conn.close()


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="Pinned SQLite FD support is Linux-only")
@pytest.mark.parametrize("replace_parent", [False, True])
def test_legacy_cleanup_pinned_connection_fails_closed_after_path_replacement(
    tmp_path, replace_parent
):
    import sqlite3
    from memory import memory_store as store

    directory = tmp_path / "legacy-dir"
    directory.mkdir()
    legacy = directory / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.execute("CREATE TABLE conversations (user_id TEXT, content TEXT)")
    conn.execute("INSERT INTO conversations VALUES ('user-a', 'original')")
    conn.commit()
    conn.close()

    fd, parent_fd, pinned = store._open_legacy_sqlite_for_cleanup(legacy)
    try:
        if replace_parent:
            moved_directory = tmp_path / "moved-legacy-dir"
            directory.rename(moved_directory)
            directory.mkdir()
            replacement = directory / "legacy.db"
        else:
            moved_database = directory / "original.db"
            legacy.rename(moved_database)
            replacement = legacy

        replacement_conn = sqlite3.connect(replacement)
        replacement_conn.execute(
            "CREATE TABLE conversations (user_id TEXT, content TEXT)"
        )
        replacement_conn.execute(
            "INSERT INTO conversations VALUES ('user-a', 'replacement')"
        )
        replacement_conn.commit()
        replacement_conn.close()

        with pytest.raises(sqlite3.OperationalError):
            pinned.execute(
                "DELETE FROM conversations WHERE user_id = ?", ("user-a",)
            )
            pinned.commit()
        pinned.rollback()

        verify = sqlite3.connect(replacement)
        assert verify.execute(
            "SELECT content FROM conversations"
        ).fetchone()[0] == "replacement"
        verify.close()
        assert not (replacement.parent / (replacement.name + "-journal")).exists()
        assert not (replacement.parent / (replacement.name + "-wal")).exists()
        assert not (replacement.parent / (replacement.name + "-shm")).exists()
    finally:
        pinned.close()
        __import__("os").close(fd)
        __import__("os").close(parent_fd)



@pytest.mark.skipif(__import__("sys").platform != "linux", reason="Pinned SQLite FD support is Linux-only")
def test_legacy_cleanup_pins_parent_before_leaf_open_race(tmp_path, monkeypatch):
    import os
    import sqlite3
    from memory import memory_store as store

    directory = tmp_path / "legacy-dir"
    replacement_directory = tmp_path / "replacement-dir"
    directory.mkdir()
    replacement_directory.mkdir()

    legacy = directory / "legacy.db"
    for db_path, value in (
        (legacy, "original"),
        (replacement_directory / "legacy.db", "replacement"),
    ):
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE conversations (user_id TEXT, content TEXT)")
        conn.execute("INSERT INTO conversations VALUES ('user-a', ?)", (value,))
        conn.commit()
        conn.close()

    real_open = os.open
    swapped = False

    def swap_parent_before_leaf_open(file, flags, *args, **kwargs):
        nonlocal swapped
        if file == "legacy.db" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            moved_directory = tmp_path / "moved-legacy-dir"
            directory.rename(moved_directory)
            replacement_directory.rename(directory)
        return real_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(store.os, "open", swap_parent_before_leaf_open)
    fd = parent_fd = pinned = None
    try:
        fd, parent_fd, pinned = store._open_legacy_sqlite_for_cleanup(legacy)
        assert swapped
        deleted = pinned.execute(
            "DELETE FROM conversations WHERE user_id = ?", ("user-a",)
        ).rowcount
        pinned.commit()
        assert deleted == 1
    finally:
        if pinned is not None:
            pinned.close()
        if fd is not None:
            os.close(fd)
        if parent_fd is not None:
            os.close(parent_fd)

    moved_legacy = tmp_path / "moved-legacy-dir" / "legacy.db"
    original_verify = sqlite3.connect(moved_legacy)
    assert original_verify.execute(
        "SELECT COUNT(*) FROM conversations WHERE user_id = 'user-a'"
    ).fetchone()[0] == 0
    original_verify.close()

    replacement_verify = sqlite3.connect(legacy)
    assert replacement_verify.execute(
        "SELECT content FROM conversations"
    ).fetchone()[0] == "replacement"
    replacement_verify.close()

def test_legacy_cleanup_fails_closed_on_non_linux_platform(tmp_path, monkeypatch):
    import sqlite3
    import sys
    from memory import memory_store as store

    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.execute("CREATE TABLE conversations (user_id TEXT, content TEXT)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(ValueError, match="pinned-descriptor SQLite support"):
        store._open_legacy_sqlite_for_cleanup(legacy)


@pytest.mark.parametrize("operation", ["preview", "migrate"])
def test_legacy_migration_refuses_symlinked_source_before_database_changes(
    tmp_path, monkeypatch, operation
):
    import sqlite3
    from memory import memory_store as store

    target = tmp_path / "actual-legacy.db"
    conn = sqlite3.connect(target)
    conn.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, content TEXT, timestamp TEXT)"
    )
    conn.execute(
        "INSERT INTO conversations VALUES (1, 'user-a', 'user', 'private source', '2026-01-01')"
    )
    conn.commit()
    conn.close()

    linked_source = tmp_path / "legacy-link.db"
    try:
        linked_source.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("Symbolic links are unavailable in this environment")

    destination = tmp_path / "memory-v2.db"
    monkeypatch.setattr(store, "LEGACY_DB_PATH", linked_source)
    monkeypatch.setattr(store, "DB_PATH", destination)

    with pytest.raises(ValueError, match="symbolic link or junction"):
        if operation == "preview":
            store.preview_legacy_data()
        else:
            store.migrate_legacy_data(dry_run=False)

    assert not destination.exists()
    verify = sqlite3.connect(target)
    assert verify.execute(
        "SELECT content FROM conversations WHERE user_id = 'user-a'"
    ).fetchone()[0] == "private source"
    verify.close()


@pytest.mark.parametrize("operation", ["preview", "migrate"])
def test_legacy_migration_refuses_symlinked_v2_destination_before_writes(
    tmp_path, monkeypatch, operation
):
    import sqlite3
    from memory import memory_store as store

    legacy = tmp_path / "legacy.db"
    source = sqlite3.connect(legacy)
    source.execute(
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, content TEXT, timestamp TEXT)"
    )
    source.execute(
        "INSERT INTO conversations VALUES (1, 'user-a', 'user', 'source row', '2026-01-01')"
    )
    source.commit()
    source.close()

    target = tmp_path / "protected-target.db"
    protected = sqlite3.connect(target)
    protected.execute("CREATE TABLE protected_data (value TEXT)")
    protected.execute("INSERT INTO protected_data VALUES ('must remain')")
    protected.commit()
    protected.close()

    destination_link = tmp_path / "memory-v2-link.db"
    try:
        destination_link.symlink_to(target)
    except (NotImplementedError, OSError):
        pytest.skip("Symbolic links are unavailable in this environment")

    monkeypatch.setattr(store, "LEGACY_DB_PATH", legacy)
    monkeypatch.setattr(store, "DB_PATH", destination_link)

    with pytest.raises(ValueError, match="memory destination through a symbolic link"):
        if operation == "preview":
            store.preview_legacy_data()
        else:
            store.migrate_legacy_data(dry_run=False)

    assert destination_link.is_symlink()
    verify = sqlite3.connect(target)
    assert verify.execute("SELECT value FROM protected_data").fetchone()[0] == "must remain"
    assert verify.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='conversation_messages'"
    ).fetchone() is None
    verify.close()


@pytest.mark.parametrize("reader", ["init", "history", "facts"])
def test_memory_v2_rejects_symlinked_destination_before_sqlite_access(
    tmp_path, monkeypatch, reader
):
    import sqlite3
    from memory import memory_store as store

    protected = tmp_path / "protected.db"
    conn = sqlite3.connect(protected)
    conn.execute("CREATE TABLE protected_data (value TEXT NOT NULL)")
    conn.execute("INSERT INTO protected_data VALUES ('must remain unchanged')")
    conn.commit()
    conn.close()

    linked_destination = tmp_path / "memory-v2.db"
    try:
        linked_destination.symlink_to(protected)
    except (NotImplementedError, OSError):
        pytest.skip("Symbolic links are unavailable in this environment")

    monkeypatch.setattr(store, "DB_PATH", linked_destination)

    with pytest.raises(ValueError, match="memory destination through a symbolic link"):
        if reader == "init":
            store.init_memory_db()
        elif reader == "history":
            store.get_history("user-a")
        else:
            store.get_facts("user-a")

    assert linked_destination.is_symlink()
    verify = sqlite3.connect(protected)
    assert verify.execute(
        "SELECT value FROM protected_data"
    ).fetchone()[0] == "must remain unchanged"
    assert verify.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='memories'"
    ).fetchone() is None
    verify.close()


@pytest.mark.parametrize("reader", ["history", "facts"])
def test_memory_read_through_rejects_legacy_replacement_during_open(
    tmp_path, monkeypatch, reader
):
    import json
    import sqlite3
    from memory import memory_store as store

    source = tmp_path / "legacy-read-through.db"
    displaced = tmp_path / "original-legacy-read-through.db"
    replacement = tmp_path / "replacement-legacy-read-through.db"
    destination = tmp_path / "memory-v2-read-through.db"

    def create_legacy(path, message, fact):
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE conversations (id INTEGER PRIMARY KEY, user_id TEXT, role TEXT, content TEXT, timestamp TEXT)"
        )
        conn.execute(
            "INSERT INTO conversations VALUES (1, 'user-a', 'user', ?, '2026-01-01')",
            (message,),
        )
        conn.execute(
            "CREATE TABLE user_facts (user_id TEXT PRIMARY KEY, facts TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO user_facts VALUES (?, ?, ?)",
            ("user-a", json.dumps({"private_fact": fact}), "2026-01-01"),
        )
        conn.commit()
        conn.close()

    create_legacy(source, "original private message", "original secret")
    create_legacy(replacement, "replacement private message", "replacement secret")
    monkeypatch.setattr(store, "LEGACY_DB_PATH", source)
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

    if reader == "history":
        assert store.get_history("user-a") == []
    else:
        assert store.get_facts("user-a") == {}

    assert swapped is True
    assert displaced.exists()
    assert source.exists()
    verify = original_connect(source)
    if reader == "history":
        assert verify.execute(
            "SELECT content FROM conversations WHERE user_id='user-a'"
        ).fetchone()[0] == "replacement private message"
    else:
        assert json.loads(verify.execute(
            "SELECT facts FROM user_facts WHERE user_id='user-a'"
        ).fetchone()[0]) == {"private_fact": "replacement secret"}
    verify.close()
