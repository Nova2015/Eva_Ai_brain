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


def test_memory_v2_retrieval_includes_relevant_memory_and_recent_chat(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = _save_validated_memory(manager,
        "user-a",
        "EVA CAD manufacturing workflow",
        memory_type="project",
        validation_status="user_confirmed",
        confidence=1.0,
    )
    manager.save_chat(
        "user-a",
        "How do I validate CAD geometry?",
        "Run geometry and mesh checks before simulation.",
    )

    results = manager.retrieve_items("user-a", "CAD geometry", limit=10)

    assert any(item.get("id") == memory_id for item in results)
    assert any("validate CAD geometry" in item.get("content", "") for item in results)


def test_memory_v2_retrieval_never_returns_another_users_data(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    _save_validated_memory(manager,
        "user-b",
        "Private secret project phrase",
        memory_type="project",
        validation_status="user_confirmed",
    )
    manager.save_chat("user-b", "Private question", "Private answer")

    results = manager.retrieve_items("user-a", "Private secret project phrase", limit=20)

    assert results == []


def test_memory_v2_delete_is_scoped_to_owner(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory("user-a", "Owner A project", memory_type="project")

    assert manager.delete_memory("user-b", memory_id) is False
    assert manager.list_memories("user-a")[0]["id"] == memory_id
    assert manager.delete_memory("user-a", memory_id) is True
    assert manager.list_memories("user-a") == []
