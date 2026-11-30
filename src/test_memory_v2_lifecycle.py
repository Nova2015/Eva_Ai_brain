import pytest


@pytest.fixture(autouse=True)
def _isolate_memory_archive_hmac_key(tmp_path, monkeypatch):
    from memory import archive_key

    monkeypatch.setattr(
        archive_key, "_default_key_path",
        lambda: tmp_path / "eva-test-key" / "archive_hmac.key",
    )


def _save_validated_memory(manager, *args, **kwargs):
    """Create a normal memory, then use the explicit validation transition."""
    memory_tier = kwargs.pop("memory_tier", "episodic")
    validation_status = kwargs.pop("validation_status", "unvalidated")
    confidence = kwargs.get("confidence", 0.5)
    memory_id = manager.save_memory(*args, **kwargs)
    if memory_tier == "semantic":
        assert validation_status in {"user_confirmed", "system_verified"}
        assert manager.validate_memory(
            args[0],
            memory_id,
            validation_status=validation_status,
            confidence=confidence,
        ) is True
    return memory_id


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
    old_id = _save_validated_memory(manager, 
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
    replacement_id = _save_validated_memory(manager, 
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



def test_clear_user_memory_clears_v1_v2_history_and_facts_but_preserves_memories(
    tmp_path, monkeypatch
):
    import json
    import sqlite3

    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    v2_path = tmp_path / "memory_v2.db"
    v1_path = tmp_path / "memory_v1.db"
    monkeypatch.setattr(store, "DB_PATH", v2_path)
    monkeypatch.setattr(store, "LEGACY_DB_PATH", v1_path)

    manager = MemoryV2Manager()
    manager.add_message("user-a", "user", "V2 private conversation")
    manager.add_message("user-b", "user", "V2 other-user conversation")
    manager.update_facts("user-a", {"v2_fact": "remove me"})
    manager.update_facts("user-b", {"v2_fact": "keep me"})
    manager.save_memory("user-a", "Long-term approved project memory", memory_type="project")
    manager.save_memory("user-b", "Other user's long-term memory", memory_type="project")

    legacy = sqlite3.connect(v1_path)
    legacy.executescript(
        """
        CREATE TABLE conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            timestamp TEXT NOT NULL
        );
        CREATE TABLE user_facts (
            user_id TEXT PRIMARY KEY,
            facts TEXT NOT NULL
        );
        """
    )
    legacy.executemany(
        "INSERT INTO conversations (user_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
        [
            ("user-a", "assistant", "V1 private conversation", "2026-01-01T00:00:00"),
            ("user-b", "assistant", "V1 other-user conversation", "2026-01-01T00:00:01"),
        ],
    )
    legacy.executemany(
        "INSERT INTO user_facts (user_id, facts) VALUES (?, ?)",
        [
            ("user-a", json.dumps({"v1_fact": "remove me"})),
            ("user-b", json.dumps({"v1_fact": "keep me"})),
        ],
    )
    legacy.commit()
    legacy.close()

    result = manager.clear_user_memory("user-a")

    assert result == {"history_deleted": 2, "facts_deleted": 2}
    assert manager.get_history("user-a", last_n=10) == []
    assert manager.get_facts("user-a") == {}
    assert manager.list_memories("user-a")[0]["content"] == "Long-term approved project memory"

    assert manager.get_history("user-b", last_n=10)
    assert manager.get_facts("user-b") == {
        "v1_fact": "keep me",
        "v2_fact": "keep me",
    }
    assert manager.list_memories("user-b")[0]["content"] == "Other user's long-term memory"

    legacy = sqlite3.connect(v1_path)
    assert legacy.execute("SELECT COUNT(*) FROM conversations WHERE user_id = 'user-a'").fetchone()[0] == 0
    assert legacy.execute("SELECT COUNT(*) FROM conversations WHERE user_id = 'user-b'").fetchone()[0] == 1
    assert legacy.execute("SELECT COUNT(*) FROM user_facts WHERE user_id = 'user-a'").fetchone()[0] == 0
    assert legacy.execute("SELECT COUNT(*) FROM user_facts WHERE user_id = 'user-b'").fetchone()[0] == 1
    legacy.close()



def test_duplicate_memory_save_cannot_downgrade_validated_semantic_memory(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = _save_validated_memory(manager, 
        "user-a",
        "Approved EVA engineering constraint",
        memory_type="project",
        memory_tier="semantic",
        confidence=0.8,
        provenance="user_explicit",
        validation_status="user_confirmed",
    )

    duplicate_id = manager.save_memory(
        "user-a",
        "Approved EVA engineering constraint",
        memory_type="project",
        memory_tier="episodic",
        confidence=1.0,
        provenance="chat_auto",
        validation_status="unvalidated",
    )

    assert duplicate_id == memory_id
    memory = manager.list_memories("user-a")[0]
    assert memory["memory_tier"] == "semantic"
    assert memory["validation_status"] == "user_confirmed"
    assert memory["confidence"] == 1.0
    assert memory["provenance"] == "chat_auto"


def test_duplicate_memory_save_cannot_resurrect_superseded_memory(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    old_id = _save_validated_memory(manager, 
        "user-a",
        "Old approved EVA design decision",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
        confidence=1.0,
    )
    replacement_id = _save_validated_memory(manager, 
        "user-a",
        "Replacement approved EVA design decision",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
        confidence=1.0,
    )

    assert manager.supersede_memory("user-a", old_id, replacement_id) is True
    duplicate_id = manager.save_memory(
        "user-a",
        "Old approved EVA design decision",
        memory_type="project",
    )

    assert duplicate_id == old_id
    memories = {item["id"]: item for item in manager.list_memories("user-a")}
    assert memories[old_id]["validation_status"] == "superseded"
    assert memories[old_id]["superseded_by"] == replacement_id

def test_memory_v2_update_cannot_resurrect_or_mutate_superseded_memory(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    old_id = _save_validated_memory(manager, 
        "user-a",
        "Superseded engineering decision",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
    )
    replacement_id = _save_validated_memory(manager, 
        "user-a",
        "Current engineering decision",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
    )

    assert manager.supersede_memory("user-a", old_id, replacement_id) is True
    assert manager.update_memory(
        "user-a", old_id,
        content="Attempted resurrection",
        validation_status="user_confirmed",
    ) is False
    assert manager.update_memory(
        "user-a", old_id, validation_status="superseded",
        superseded_by=replacement_id,
    ) is False

    memories = {item["id"]: item for item in manager.list_memories("user-a")}
    assert memories[old_id]["content"] == "Superseded engineering decision"
    assert memories[old_id]["validation_status"] == "superseded"
    assert memories[old_id]["superseded_by"] == replacement_id


def test_memory_v2_update_cannot_downgrade_validated_lifecycle_state(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = _save_validated_memory(manager, 
        "user-a",
        "Validated semantic engineering constraint",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
    )

    assert manager.update_memory(
        "user-a", memory_id, validation_status="unvalidated"
    ) is False
    assert manager.update_memory(
        "user-a", memory_id, memory_tier="episodic"
    ) is False

    memory = manager.list_memories("user-a")[0]
    assert memory["memory_tier"] == "semantic"
    assert memory["validation_status"] == "user_confirmed"

def test_memory_v2_validate_never_downgrades_system_verified_or_confidence(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = _save_validated_memory(manager, 
        "user-a",
        "System verified engineering constraint",
        memory_type="project",
        memory_tier="semantic",
        validation_status="system_verified",
        confidence=0.95,
    )

    assert manager.validate_memory(
        "user-a", memory_id,
        validation_status="user_confirmed",
        confidence=0.4,
    ) is True
    memory = manager.list_memories("user-a")[0]
    assert memory["validation_status"] == "system_verified"
    assert memory["confidence"] == 0.95


def test_memory_v2_supersede_rechecks_replacement_at_update_time(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    old_id = _save_validated_memory(manager, 
        "user-a", "Old validated design decision",
        memory_type="project", memory_tier="semantic",
        validation_status="user_confirmed",
    )
    replacement_id = _save_validated_memory(manager, 
        "user-a", "Intermediate validated design decision",
        memory_type="project", memory_tier="semantic",
        validation_status="user_confirmed",
    )
    final_id = _save_validated_memory(manager, 
        "user-a", "Final validated design decision",
        memory_type="project", memory_tier="semantic",
        validation_status="user_confirmed",
    )

    assert manager.supersede_memory("user-a", replacement_id, final_id) is True
    assert manager.supersede_memory("user-a", old_id, replacement_id) is False

    memories = {item["id"]: item for item in manager.list_memories("user-a")}
    assert memories[old_id]["validation_status"] == "user_confirmed"
    assert memories[old_id]["superseded_by"] is None
    assert memories[replacement_id]["validation_status"] == "superseded"
    assert memories[replacement_id]["superseded_by"] == final_id



def test_concurrent_duplicate_memory_saves_create_one_record(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    store.init_memory_db()

    def save_duplicate(_):
        return manager.save_memory(
            "user-a",
            "Single canonical concurrent EVA memory",
            memory_type="project",
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        memory_ids = list(executor.map(save_duplicate, range(4)))

    assert len(set(memory_ids)) == 1
    memories = manager.list_memories("user-a")
    assert len(memories) == 1
    assert memories[0]["content"] == "Single canonical concurrent EVA memory"


def test_memory_v2_update_rejects_duplicate_user_type_content_identity(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    canonical_id = manager.save_memory(
        "user-a", "Shared engineering rule",
        memory_type="project",
    )
    type_collision_id = manager.save_memory(
        "user-a", "Shared engineering rule",
        memory_type="preference",
    )
    content_collision_id = manager.save_memory(
        "user-a", "Different engineering rule",
        memory_type="project",
    )

    assert manager.update_memory(
        "user-a", type_collision_id, memory_type="project"
    ) is False
    assert manager.update_memory(
        "user-a", content_collision_id, content="Shared engineering rule"
    ) is False

    memories = {item["id"]: item for item in manager.list_memories("user-a")}
    assert memories[canonical_id]["memory_type"] == "project"
    assert memories[type_collision_id]["memory_type"] == "preference"
    assert memories[content_collision_id]["content"] == "Different engineering rule"


def test_memory_v2_update_cannot_lower_confidence(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "High confidence engineering constraint",
        memory_type="project", confidence=0.92,
    )

    assert manager.update_memory(
        "user-a", memory_id, confidence=0.25
    ) is True
    memory = manager.list_memories("user-a")[0]
    assert memory["confidence"] == 0.92

    assert manager.update_memory(
        "user-a", memory_id, confidence=0.98
    ) is True
    memory = manager.list_memories("user-a")[0]
    assert memory["confidence"] == 0.98

def test_memory_v2_confidence_rejects_non_finite_values(tmp_path, monkeypatch):
    import math

    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()

    for index, confidence in enumerate((math.nan, math.inf, -math.inf)):
        memory_id = manager.save_memory(
            "user-a",
            f"Non-finite confidence case {index}",
            memory_type="project",
            confidence=confidence,
        )
        memory = next(
            item for item in manager.list_memories("user-a")
            if item["id"] == memory_id
        )
        assert memory["confidence"] == 0.5
        assert math.isfinite(memory["confidence"])

def test_memory_v2_update_cannot_self_assert_validation_status(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "Unreviewed engineering observation",
        memory_type="project",
    )

    assert manager.update_memory(
        "user-a", memory_id, validation_status="user_confirmed"
    ) is False
    assert manager.update_memory(
        "user-a", memory_id, validation_status="system_verified"
    ) is False

    memory = manager.list_memories("user-a")[0]
    assert memory["memory_tier"] == "episodic"
    assert memory["validation_status"] == "unvalidated"

    # The dedicated validation operation remains the supported promotion path.
    assert manager.validate_memory(
        "user-a", memory_id, validation_status="user_confirmed"
    ) is True
    validated = manager.list_memories("user-a")[0]
    assert validated["memory_tier"] == "semantic"
    assert validated["validation_status"] == "user_confirmed"



def test_memory_v2_save_cannot_self_assert_validation_or_supersession(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()

    assert manager.save_memory(
        "user-a",
        "Forged user-confirmed memory",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
    ) is None
    assert manager.save_memory(
        "user-a",
        "Forged system-verified memory",
        memory_type="project",
        memory_tier="semantic",
        validation_status="system_verified",
    ) is None
    assert manager.save_memory(
        "user-a",
        "Forged supersession link",
        memory_type="project",
        superseded_by=999,
    ) is None

    memory_id = manager.save_memory(
        "user-a",
        "Ordinary unvalidated memory",
        memory_type="project",
    )
    assert memory_id is not None

    # A duplicate save cannot upgrade an existing row by supplying lifecycle fields.
    assert manager.save_memory(
        "user-a",
        "Ordinary unvalidated memory",
        memory_type="project",
        memory_tier="semantic",
        validation_status="user_confirmed",
    ) is None

    memory = manager.list_memories("user-a")[0]
    assert memory["memory_tier"] == "episodic"
    assert memory["validation_status"] == "unvalidated"
    assert memory["superseded_by"] is None

    assert manager.validate_memory(
        "user-a", memory_id, validation_status="user_confirmed"
    ) is True
    validated = manager.list_memories("user-a")[0]
    assert validated["memory_tier"] == "semantic"
    assert validated["validation_status"] == "user_confirmed"



def test_delete_memory_creates_owner_scoped_recoverable_archive(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory("user-a", "Recoverable engineering memory", memory_type="project")

    archived = manager.archive_delete_memory("user-a", memory_id)
    assert archived["deleted"] is True
    assert isinstance(archived["archive_id"], int)
    assert manager.list_memories("user-a") == []
    assert manager.restore_archive("user-b", archived["archive_id"])["restored"] is False

    restored = manager.restore_archive("user-a", archived["archive_id"])
    assert restored == {"restored": True, "memories_restored": 1, "chats_restored": 0}
    assert manager.list_memories("user-a")[0]["id"] == memory_id
    assert manager.restore_archive("user-a", archived["archive_id"])["restored"] is False


def test_forget_all_archives_memories_and_chats_atomically_and_restores(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory("user-a", "Restore after forget all", memory_type="project")
    manager.save_chat("user-a", "Question", "Answer")
    manager.save_memory("user-b", "Other user's retained memory", memory_type="project")

    result = manager.forget_all("user-a")
    assert result["memories_deleted"] == 1
    assert result["chats_deleted"] == 1
    assert isinstance(result["archive_id"], int)
    assert manager.list_memories("user-a") == []
    assert manager.recent_chats("user-a") == []
    assert manager.list_memories("user-b")[0]["content"] == "Other user's retained memory"

    restored = manager.restore_archive("user-a", result["archive_id"])
    assert restored == {"restored": True, "memories_restored": 1, "chats_restored": 1}
    assert manager.list_memories("user-a")[0]["id"] == memory_id
    assert manager.recent_chats("user-a")[0]["message"] == "Question"


def test_restore_archive_refuses_id_conflicts_without_partial_restore(tmp_path, monkeypatch):
    import sqlite3
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    original_id = manager.save_memory("user-a", "Archived row", memory_type="project")
    archive = manager.archive_delete_memory("user-a", original_id)
    replacement_id = manager.save_memory("user-a", "New row", memory_type="project")
    assert replacement_id != original_id

    # Deliberately occupy the archived ID to exercise the no-overwrite guard.
    conn = store._connect()
    conn.execute("UPDATE memories SET id = ? WHERE id = ?", (original_id, replacement_id))
    conn.commit()
    conn.close()
    try:
        manager.restore_archive("user-a", archive["archive_id"])
    except ValueError as exc:
        assert "ID conflict" in str(exc)
    else:
        raise AssertionError("Restore must reject an occupied primary key")
    assert manager.list_memories("user-a")[0]["content"] == "New row"




def test_delete_archive_failure_keeps_memory_unchanged(tmp_path, monkeypatch):
    import sqlite3
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory("user-a", "Must survive archive failure", memory_type="project")
    conn = store._connect()
    conn.execute("""
        CREATE TRIGGER reject_memory_archive
        BEFORE INSERT ON memory_archives
        BEGIN
            SELECT RAISE(ABORT, 'archive unavailable');
        END;
    """)
    conn.commit()
    conn.close()

    try:
        manager.archive_delete_memory("user-a", memory_id)
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("Archive failure must abort deletion")

    assert manager.list_memories("user-a")[0]["id"] == memory_id




def test_archive_listing_is_owner_scoped_bounded_and_metadata_only(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "Private archived payload must not be listed", memory_type="project"
    )
    archive_a = manager.archive_delete_memory("user-a", memory_id)["archive_id"]
    other_id = manager.save_memory(
        "user-b", "Other user's private archive", memory_type="project"
    )
    archive_b = manager.archive_delete_memory("user-b", other_id)["archive_id"]

    listed = manager.list_archives("user-a", limit=0)
    assert len(listed) == 1
    assert listed[0] == {
        "archive_id": archive_a,
        "operation": "delete_memory",
        "created_at": listed[0]["created_at"],
        "restored_at": None,
        "memories_count": 1,
        "chats_count": 0,
        "integrity_status": "valid",
    }
    assert archive_b not in {item["archive_id"] for item in listed}
    assert "payload" not in listed[0]
    assert "Private archived payload" not in repr(listed)


def test_archive_purge_requires_confirmation_and_is_owner_scoped(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory("user-a", "Purge only selected archive", memory_type="project")
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]
    other_id = manager.save_memory("user-b", "Keep other user's archive", memory_type="project")
    other_archive_id = manager.archive_delete_memory("user-b", other_id)["archive_id"]

    assert manager.purge_archive("user-a", archive_id, confirm=False) is False
    assert manager.purge_archive("user-b", archive_id, confirm=True) is False
    assert manager.purge_archive("user-a", archive_id, confirm=True) is True
    assert manager.purge_archive("user-a", archive_id, confirm=True) is False
    assert [item["archive_id"] for item in manager.list_archives("user-b")] == [other_archive_id]


def test_restored_archive_can_be_explicitly_purged_without_deleting_restored_memory(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory("user-a", "Restored data survives archive purge", memory_type="project")
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]
    assert manager.restore_archive("user-a", archive_id)["restored"] is True

    assert manager.purge_archive("user-a", archive_id, confirm=True) is True
    assert manager.list_archives("user-a") == []
    assert manager.list_memories("user-a")[0]["id"] == memory_id


def test_memory_archive_restore_rejects_payload_tampering_without_partial_restore(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "Original protected archive content", memory_type="project"
    )
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]

    conn = store._connect()
    conn.execute(
        "UPDATE memory_archives SET payload = replace(payload, 'Original', 'Tampered') "
        "WHERE id = ?",
        (archive_id,),
    )
    conn.commit()
    conn.close()

    try:
        manager.restore_archive("user-a", archive_id)
    except ValueError as exc:
        assert "integrity" in str(exc).lower()
    else:
        raise AssertionError("Tampered archive payload must not be restored")
    assert manager.list_memories("user-a") == []


def test_memory_archive_schema_migration_adds_digest_for_existing_archives(
    tmp_path, monkeypatch
):
    import json
    import sqlite3

    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    db_path = tmp_path / "memory.db"
    monkeypatch.setattr(store, "DB_PATH", db_path)
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "Legacy archive remains recoverable", memory_type="project"
    )
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]

    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE memory_archives DROP COLUMN payload_sha256")
    conn.commit()
    conn.close()

    # Reinitialization upgrades the old schema and pins a migration-time digest.
    store.init_memory_db()
    conn = store._connect()
    row = conn.execute(
        "SELECT payload, payload_sha256 FROM memory_archives WHERE id = ?",
        (archive_id,),
    ).fetchone()
    conn.close()
    assert row["payload_sha256"] == store._archive_payload_sha256(row["payload"])
    assert manager.restore_archive("user-a", archive_id)["restored"] is True
    assert manager.list_memories("user-a")[0]["id"] == memory_id

def test_archive_listing_reports_tampered_payload_as_invalid(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "Visible metadata only for integrity check", memory_type="project"
    )
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]

    conn = store._connect()
    conn.execute(
        "UPDATE memory_archives SET payload = replace(payload, 'Visible', 'Altered') "
        "WHERE id = ?",
        (archive_id,),
    )
    conn.commit()
    conn.close()

    listed = manager.list_archives("user-a")
    assert len(listed) == 1
    assert listed[0]["archive_id"] == archive_id
    assert listed[0]["integrity_status"] == "invalid"
    assert "payload" not in listed[0]
    assert "Visible metadata only" not in repr(listed)

def test_new_memory_archives_store_and_verify_local_hmac(tmp_path, monkeypatch):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "HMAC authenticated archive content", memory_type="project"
    )
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]

    conn = store._connect()
    row = conn.execute(
        "SELECT payload, payload_sha256, payload_hmac, integrity_key_version "
        "FROM memory_archives WHERE id = ?", (archive_id,)
    ).fetchone()
    conn.close()
    assert row["payload_sha256"] == store._archive_payload_sha256(row["payload"])
    assert isinstance(row["payload_hmac"], str) and len(row["payload_hmac"]) == 64
    assert row["integrity_key_version"] == 1
    assert manager.list_archives("user-a")[0]["integrity_status"] == "valid"
    assert manager.restore_archive("user-a", archive_id)["restored"] is True


def test_memory_archive_hmac_tampering_is_detected_on_list_and_restore(
    tmp_path, monkeypatch
):
    from memory import memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "HMAC field tamper test", memory_type="project"
    )
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]

    conn = store._connect()
    conn.execute(
        "UPDATE memory_archives SET payload_hmac = ? WHERE id = ?",
        ("0" * 64, archive_id),
    )
    conn.commit()
    conn.close()

    assert manager.list_archives("user-a")[0]["integrity_status"] == "invalid"
    try:
        manager.restore_archive("user-a", archive_id)
    except ValueError as exc:
        assert "integrity" in str(exc).lower()
    else:
        raise AssertionError("Archive with a modified HMAC must not restore")
    assert manager.list_memories("user-a") == []


def test_memory_archive_wrong_local_key_fails_closed(tmp_path, monkeypatch):
    from memory import archive_key, memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "Wrong archive key test", memory_type="project"
    )
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]

    monkeypatch.setattr(
        archive_key, "_default_key_path",
        lambda: tmp_path / "different-user" / "archive_hmac.key",
    )
    assert manager.list_archives("user-a")[0]["integrity_status"] == "invalid"
    try:
        manager.restore_archive("user-a", archive_id)
    except ValueError as exc:
        assert "integrity" in str(exc).lower()
    else:
        raise AssertionError("Archive must not restore with a different local key")
    assert manager.list_memories("user-a") == []


def test_memory_archive_key_unavailable_blocks_restore_and_hides_counts(
    tmp_path, monkeypatch
):
    from memory import archive_key, memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "Unavailable archive key test", memory_type="project"
    )
    archive_id = manager.archive_delete_memory("user-a", memory_id)["archive_id"]

    def unavailable():
        raise archive_key.ArchiveKeyUnavailable("test key unavailable")

    monkeypatch.setattr(archive_key, "load_or_create_archive_key", unavailable)
    listed = manager.list_archives("user-a")
    assert listed[0]["integrity_status"] == "key_unavailable"
    assert listed[0]["memories_count"] == 0
    assert listed[0]["chats_count"] == 0
    try:
        manager.restore_archive("user-a", archive_id)
    except ValueError as exc:
        assert "key unavailable" in str(exc).lower()
    else:
        raise AssertionError("Restore must fail when the local HMAC key is unavailable")
    assert manager.list_memories("user-a") == []


def test_archive_key_failure_keeps_memory_unchanged(tmp_path, monkeypatch):
    from memory import archive_key, memory_store as store
    from memory.memory_manager import MemoryV2Manager

    monkeypatch.setattr(store, "DB_PATH", tmp_path / "memory.db")
    manager = MemoryV2Manager()
    memory_id = manager.save_memory(
        "user-a", "Memory survives missing HMAC key", memory_type="project"
    )

    def unavailable():
        raise archive_key.ArchiveKeyUnavailable("test key unavailable")

    monkeypatch.setattr(archive_key, "load_or_create_archive_key", unavailable)
    try:
        manager.archive_delete_memory("user-a", memory_id)
    except archive_key.ArchiveKeyUnavailable:
        pass
    else:
        raise AssertionError("Archive creation must fail if its authentication key is unavailable")
    assert manager.list_memories("user-a")[0]["id"] == memory_id

