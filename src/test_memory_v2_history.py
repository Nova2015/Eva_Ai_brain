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
    memory_id = manager.save_memory(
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
