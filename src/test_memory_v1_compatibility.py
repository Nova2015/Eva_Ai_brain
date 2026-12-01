import sqlite3


def test_legacy_import_path_delegates_to_memory_v2_without_creating_v1_tables(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager
    from memory_manager import MemoryManager

    database = tmp_path / "memory-v2.db"
    monkeypatch.setattr(store, "DB_PATH", database)

    manager = MemoryManager()
    assert isinstance(manager, MemoryV2Manager)
    assert manager.add_message("user-a", "user", "V2 compatibility message")
    assert manager.get_history("user-a") == [
        {"role": "user", "content": "V2 compatibility message"}
    ]

    connection = sqlite3.connect(database)
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    connection.close()

    assert "conversation_messages" in tables
    assert "conversations" not in tables
