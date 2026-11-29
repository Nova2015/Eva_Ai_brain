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
    memory_id = manager.save_memory(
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
