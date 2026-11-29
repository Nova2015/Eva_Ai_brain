def test_memory_v2_validate_and_update_are_scoped_to_owner(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a",
        "EVA project baseline",
        memory_type="project",
    )

    assert manager.validate_memory("user-b", memory_id) is False
    assert manager.update_memory("user-b", memory_id, content="Changed by other user") is False
    assert manager.list_memories("user-a")[0]["content"] == "EVA project baseline"

    assert manager.validate_memory("user-a", memory_id) is True
    promoted = manager.list_memories("user-a")[0]
    assert promoted["memory_tier"] == "semantic"
    assert promoted["validation_status"] == "user_confirmed"


def test_memory_v2_supersede_requires_owned_validated_semantic_replacement(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    old_id = manager.save_memory(
        "user-a",
        "Old EVA design decision",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
        confidence=1.0,
    )
    unvalidated_id = manager.save_memory(
        "user-a",
        "Unreviewed EVA design decision",
        memory_type="project",
    )
    replacement_id = manager.save_memory(
        "user-a",
        "Approved EVA design decision",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
        confidence=1.0,
    )

    assert manager.supersede_memory("user-b", old_id, replacement_id) is False
    assert manager.supersede_memory("user-a", old_id, unvalidated_id) is False
    assert manager.supersede_memory("user-a", old_id, old_id) is False
    assert manager.supersede_memory("user-a", old_id, replacement_id) is True

    memories = {item["id"]: item for item in manager.list_memories("user-a")}
    assert memories[old_id]["validation_status"] == "superseded"
    assert memories[old_id]["superseded_by"] == replacement_id
    assert memories[replacement_id]["validation_status"] == "user_confirmed"


def test_memory_v2_forget_all_is_scoped_to_user(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    manager.save_memory("user-a", "A private saved memory", memory_type="project")
    manager.save_memory("user-b", "B private saved memory", memory_type="project")
    manager.save_chat("user-a", "A question", "A answer")
    manager.save_chat("user-b", "B question", "B answer")

    result = manager.forget_all("user-a")

    assert result["memories_deleted"] == 1
    assert result["chats_deleted"] == 1
    assert manager.list_memories("user-a") == []
    assert manager.recent_chats("user-a") == []
    assert manager.list_memories("user-b")[0]["content"] == "B private saved memory"
    assert manager.recent_chats("user-b")[0]["message"] == "B question"
