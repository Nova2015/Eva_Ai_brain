def test_memory_agent_uses_memory_v2_manager_and_recent_chats(tmp_path, monkeypatch):
    from memory import memory_store as store
    from agents.memory_agent import run_memory_task

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    from memory.memory_manager import MemoryV2Manager

    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a",
        "EVA CAD project",
        memory_type="project",
    )
    assert manager.validate_memory(
        "user-a", memory_id, validation_status="user_confirmed"
    ) is True
    manager.save_chat("user-a", "hello", "welcome")

    result = run_memory_task(user_id="user-a")

    assert result["status"] == "completed"
    assert "1 memories and 1 recent chats" in result["summary"]
    assert "EVA CAD project" in result["project_summary"]
