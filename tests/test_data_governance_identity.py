import hashlib
from concurrent.futures import ThreadPoolExecutor
import threading
from pathlib import Path

import pytest

from src.data_governance import (
    get_record,
    approve_content_revision,
    list_records,
    list_reconciliation_events,
    list_audit_events,
    list_versions,
    record_revision,
    register_import,
    recover_location,
    record_governance_event,
    record_reconciliation_event,
    set_training_approval,
    set_classification,
    update_location,
)


def _register(path: Path):
    return register_import(
        path,
        source="local_upload",
        owner_id="user-1",
        workspace_id="workspace-1",
        actor_id="user-1",
    )


def test_each_import_gets_distinct_persistent_data_id(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    first_file = tmp_path / "first.txt"
    second_file = tmp_path / "second.txt"
    first_file.write_text("same bytes", encoding="utf-8")
    second_file.write_text("same bytes", encoding="utf-8")

    first = _register(first_file)
    second = _register(second_file)

    assert first["data_id"] != second["data_id"]
    assert first["sha256"] == second["sha256"]
    assert first["training_approval"] == "pending"
    assert get_record(first["data_id"])["data_id"] == first["data_id"]


def test_source_path_registration_is_atomic_under_concurrency(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "concurrent-source.json"
    source.write_text('{"instruction":"hello","output":"world"}', encoding="utf-8")
    barrier = threading.Barrier(8)

    def register_same_path(_):
        barrier.wait(timeout=10)
        return register_import(
            source,
            source="eva_dataset_agent",
            owner_id="owner-1",
            workspace_id="workspace-1",
            actor_id="actor-1",
            deduplicate_source_path=True,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(register_same_path, range(8)))

    assert len({record["data_id"] for record in records}) == 1
    assert sum(record["registration_created"] for record in records) == 1
    stored = list_records(owner_id="owner-1", workspace_id="workspace-1")
    assert len(stored) == 1
    assert len(list_audit_events(stored[0]["data_id"])) == 1
    assert len(list_versions(stored[0]["data_id"])) == 1


def test_source_path_idempotency_rejects_changed_bytes_and_is_scope_limited(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "same-source.json"
    source.write_text('{"instruction":"first","output":"one"}', encoding="utf-8")
    first = register_import(
        source, source="eva_dataset_agent", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="actor-1",
        deduplicate_source_path=True,
    )

    source.write_text('{"instruction":"changed","output":"two"}', encoding="utf-8")
    with pytest.raises(ValueError, match="different content"):
        register_import(
            source, source="eva_dataset_agent", owner_id="owner-1",
            workspace_id="workspace-1", actor_id="actor-1",
            deduplicate_source_path=True,
        )

    other_owner = register_import(
        source, source="eva_dataset_agent", owner_id="owner-2",
        workspace_id="workspace-1", actor_id="actor-2",
        deduplicate_source_path=True,
    )
    other_workspace = register_import(
        source, source="eva_dataset_agent", owner_id="owner-1",
        workspace_id="workspace-2", actor_id="actor-1",
        deduplicate_source_path=True,
    )
    assert len({first["data_id"], other_owner["data_id"], other_workspace["data_id"]}) == 3


def test_rename_and_move_preserves_data_id(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    original = tmp_path / "source.txt"
    original.write_text("engineering data", encoding="utf-8")
    record = _register(original)

    moved = tmp_path / "renamed.txt"
    original.rename(moved)
    updated = update_location(
        record["data_id"], moved, owner_id="user-1",
        workspace_id="workspace-1", actor_id="user-1",
    )

    assert updated["data_id"] == record["data_id"]
    assert updated["file_name"] == "renamed.txt"
    assert updated["sha256"] == hashlib.sha256(b"engineering data").hexdigest()


def test_content_change_creates_new_version(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "part.step"
    source.write_text("revision one", encoding="utf-8")
    record = _register(source)

    unchanged = record_revision(
        record["data_id"], owner_id="user-1",
        workspace_id="workspace-1", actor_id="user-1",
    )
    assert unchanged["changed"] is False
    assert unchanged["version"] == 1

    source.write_text("revision two", encoding="utf-8")
    changed = record_revision(
        record["data_id"], owner_id="user-1",
        workspace_id="workspace-1", actor_id="user-1",
    )
    assert changed["changed"] is True
    assert changed["version"] == 2
    assert [v["version"] for v in list_versions(record["data_id"])] == [1, 2]


def test_training_data_requires_explicit_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "sample.jsonl"
    source.write_text('{"text":"example"}', encoding="utf-8")
    record = _register(source)

    assert get_record(record["data_id"])["training_approval"] == "pending"
    approved = set_training_approval(record["data_id"], "approved", actor_id="reviewer-1")
    assert approved["training_approval"] == "approved"


def test_invalid_classification_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "sample.txt"
    source.write_text("private", encoding="utf-8")

    with pytest.raises(ValueError):
        register_import(
            source,
            source="local_upload",
            owner_id="user-1",
            workspace_id="workspace-1",
            actor_id="user-1",
            classification="unknown",
        )



def test_list_records_is_scoped_to_owner_and_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    first_file = tmp_path / "first.txt"
    second_file = tmp_path / "second.txt"
    third_file = tmp_path / "third.txt"
    first_file.write_text("owner one workspace one", encoding="utf-8")
    second_file.write_text("owner one workspace two", encoding="utf-8")
    third_file.write_text("owner two workspace one", encoding="utf-8")

    first = register_import(
        first_file, source="test", owner_id="user-1", workspace_id="workspace-1",
        actor_id="user-1",
    )
    register_import(
        second_file, source="test", owner_id="user-1", workspace_id="workspace-2",
        actor_id="user-1",
    )
    register_import(
        third_file, source="test", owner_id="user-2", workspace_id="workspace-1",
        actor_id="user-2",
    )

    scoped = list_records(owner_id="user-1", workspace_id="workspace-1")
    owner_records = list_records(owner_id="user-1")

    assert [record["data_id"] for record in scoped] == [first["data_id"]]
    assert len(owner_records) == 2
    assert all(record["owner_id"] == "user-1" for record in owner_records)



def test_recover_location_preserves_data_id_and_requires_matching_hash(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    governed_root = tmp_path / "governed"
    governed_root.mkdir()
    original = governed_root / "original.txt"
    recovered = governed_root / "renamed.txt"
    original.write_text("same approved bytes", encoding="utf-8")
    record = register_import(
        original,
        source="test",
        owner_id="user-1",
        workspace_id="workspace-1",
        actor_id="user-1",
    )
    original.rename(recovered)

    updated = recover_location(
        record["data_id"],
        recovered,
        owner_id="user-1",
        workspace_id="workspace-1",
        actor_id="user-1",
        allowed_root=governed_root,
    )

    assert updated["data_id"] == record["data_id"]
    assert updated["file_path"] == str(recovered.resolve())
    assert updated["version"] == record["version"]
    assert list_audit_events(record["data_id"])[-1]["action"] == "location_recovered"


def test_recover_location_rejects_hash_mismatch_and_outside_root(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    governed_root = tmp_path / "governed"
    governed_root.mkdir()
    original = governed_root / "original.txt"
    changed = governed_root / "changed.txt"
    outside = tmp_path / "outside.txt"
    original.write_text("approved bytes", encoding="utf-8")
    changed.write_text("different bytes", encoding="utf-8")
    outside.write_text("approved bytes", encoding="utf-8")
    record = register_import(
        original,
        source="test",
        owner_id="user-1",
        workspace_id="workspace-1",
        actor_id="user-1",
    )

    with pytest.raises(ValueError, match="SHA-256"):
        recover_location(
            record["data_id"], changed, owner_id="user-1",
            workspace_id="workspace-1", actor_id="user-1",
            allowed_root=governed_root,
        )
    with pytest.raises(ValueError, match="inside"):
        recover_location(
            record["data_id"], outside, owner_id="user-1",
            workspace_id="workspace-1", actor_id="user-1",
            allowed_root=governed_root,
        )



def test_approved_content_revision_increments_version_and_audits(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "revision.txt"
    source.write_text("version one", encoding="utf-8")
    record = _register(source)
    source.write_text("version two", encoding="utf-8")

    result = approve_content_revision(
        record["data_id"],
        owner_id="user-1",
        workspace_id="workspace-1",
        actor_id="user-1",
        expected_sha256=record["sha256"],
    )

    assert result["changed"] is True
    assert result["version"] == 2
    assert list_versions(record["data_id"])[-1]["sha256"] == result["sha256"]
    assert list_audit_events(record["data_id"])[-1]["action"] == "content_revision_approved"


def test_content_revision_approval_rejects_stale_hash_and_wrong_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "revision.txt"
    source.write_text("version one", encoding="utf-8")
    record = _register(source)
    source.write_text("version two", encoding="utf-8")

    with pytest.raises(KeyError):
        approve_content_revision(
            record["data_id"], owner_id="other-user",
            workspace_id="workspace-1", actor_id="other-user",
            expected_sha256=record["sha256"],
        )
    with pytest.raises(ValueError, match="revision changed"):
        approve_content_revision(
            record["data_id"], owner_id="user-1",
            workspace_id="workspace-1", actor_id="user-1",
            expected_sha256="stale-hash",
        )



def test_governance_events_are_owner_scoped_and_append_only(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "audit.txt"
    source.write_text("audit data", encoding="utf-8")
    record = _register(source)

    with pytest.raises(KeyError):
        record_governance_event(
            record["data_id"], "unauthorized_action",
            owner_id="other-user", workspace_id="workspace-1",
            actor_id="other-user",
        )

    record_governance_event(
        record["data_id"], "approved_repair",
        owner_id="user-1", workspace_id="workspace-1",
        actor_id="user-1", details={"action": "reindex_missing"},
    )
    events = list_audit_events(record["data_id"])
    assert events[-1]["action"] == "approved_repair"
    assert events[-1]["actor_id"] == "user-1"



def test_reconciliation_audit_supports_orphan_without_governance_record(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))

    record_reconciliation_event(
        "ORPHAN-DATA-ID",
        owner_id="user-1",
        workspace_id="workspace-1",
        action="orphan_rag_index_cleaned",
        actor_id="user-1",
        details={"deleted_chunks": 4, "source_files_deleted": False},
    )

    events = list_reconciliation_events(
        owner_id="user-1",
        workspace_id="workspace-1",
        data_id="ORPHAN-DATA-ID",
    )
    assert len(events) == 1
    assert events[0]["action"] == "orphan_rag_index_cleaned"
    assert events[0]["details"]["source_files_deleted"] is False
    assert list_reconciliation_events(
        owner_id="other-user", workspace_id="workspace-1",
        data_id="ORPHAN-DATA-ID",
    ) == []


def test_register_import_accepts_preverified_secure_upload_metadata(tmp_path, monkeypatch):
    import src.data_governance.identity_store as identity_store

    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    payload = b"already-read-through-secure-storage"
    source = tmp_path / "secure-upload.bin"
    source.write_bytes(payload)

    def reject_path_hash(_path):
        pytest.fail("preverified upload registration must not reread file bytes")

    monkeypatch.setattr(identity_store, "sha256_file", reject_path_hash)
    record = identity_store.register_import(
        source,
        source="deep_learning_dataset_upload",
        owner_id="user-1",
        workspace_id="workspace-1",
        actor_id="user-1",
        content_sha256=hashlib.sha256(payload).hexdigest(),
        content_size_bytes=len(payload),
    )

    assert record["sha256"] == hashlib.sha256(payload).hexdigest()
    assert record["size_bytes"] == len(payload)
    assert Path(record["file_path"]) == source.absolute()


def test_register_import_rejects_symlink_with_preverified_metadata(tmp_path, monkeypatch):
    import src.data_governance.identity_store as identity_store

    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    target = tmp_path / "target.bin"
    target.write_bytes(b"target")
    link = tmp_path / "link.bin"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable")

    with pytest.raises(ValueError, match="not a link"):
        identity_store.register_import(
            link,
            source="deep_learning_dataset_upload",
            owner_id="user-1",
            workspace_id="workspace-1",
            actor_id="user-1",
            content_sha256=hashlib.sha256(b"target").hexdigest(),
            content_size_bytes=len(b"target"),
        )

def test_set_permissions_allows_owner_and_audits_change(tmp_path, monkeypatch):
    from src.data_governance import set_permissions

    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "permissions.txt"
    source.write_text("private data", encoding="utf-8")
    record = _register(source)

    updated = set_permissions(
        record["data_id"],
        {
            "read": ["user-1"],
            "write": ["user-1"],
            "execute": ["user-1"],
        },
        actor_id="user-1",
    )

    assert updated["permissions"]["execute"] == ["user-1"]
    events = list_audit_events(record["data_id"])
    assert events[-1]["action"] == "permissions_changed"
    assert events[-1]["actor_id"] == "user-1"


def test_set_permissions_rejects_non_owner(tmp_path, monkeypatch):
    from src.data_governance import set_permissions

    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "permissions.txt"
    source.write_text("private data", encoding="utf-8")
    record = _register(source)

    with pytest.raises(PermissionError, match="Only the data owner"):
        set_permissions(
            record["data_id"],
            {"read": ["attacker"], "execute": ["attacker"]},
            actor_id="attacker",
        )

    assert get_record(record["data_id"])["permissions"] == record["permissions"]


def test_governance_event_idempotency_key_prevents_duplicate_audit_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "idempotent-audit.txt"
    source.write_text("audit payload", encoding="utf-8")
    record = _register(source)

    kwargs = {
        "owner_id": "user-1",
        "workspace_id": "workspace-1",
        "actor_id": "user-1",
        "details": {"approval_id": "EVA-EXEC-ONE", "tool_id": "gmsh"},
        "idempotency_key": "EVA-EXEC-ONE:grant",
    }
    record_governance_event(record["data_id"], "cad_execution_approval_granted", **kwargs)
    record_governance_event(record["data_id"], "cad_execution_approval_granted", **kwargs)

    events = [
        event for event in list_audit_events(record["data_id"])
        if event["action"] == "cad_execution_approval_granted"
    ]
    assert len(events) == 1
    assert events[0]["details"] == kwargs["details"]


def test_governance_event_idempotency_key_rejects_different_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "idempotency-conflict.txt"
    source.write_text("audit payload", encoding="utf-8")
    record = _register(source)

    record_governance_event(
        record["data_id"], "cad_execution_approval_granted",
        owner_id="user-1", workspace_id="workspace-1", actor_id="user-1",
        details={"approval_id": "EVA-EXEC-ONE"},
        idempotency_key="EVA-EXEC-ONE:grant",
    )
    with pytest.raises(ValueError, match="already bound"):
        record_governance_event(
            record["data_id"], "cad_execution_approval_revoked",
            owner_id="user-1", workspace_id="workspace-1", actor_id="user-1",
            details={"approval_id": "EVA-EXEC-ONE"},
            idempotency_key="EVA-EXEC-ONE:grant",
        )
    events = list_audit_events(record["data_id"])
    assert len([event for event in events if event["details"].get("approval_id") == "EVA-EXEC-ONE"]) == 1


def test_governance_event_idempotency_key_is_safe_under_concurrency(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "concurrent-idempotent-audit.txt"
    source.write_text("audit payload", encoding="utf-8")
    record = _register(source)
    barrier = threading.Barrier(8)
    kwargs = {
        "owner_id": "user-1",
        "workspace_id": "workspace-1",
        "actor_id": "user-1",
        "details": {"approval_id": "EVA-EXEC-CONCURRENT", "tool_id": "gmsh"},
        "idempotency_key": "EVA-EXEC-CONCURRENT:grant",
    }

    def write_event():
        barrier.wait(timeout=10)
        record_governance_event(
            record["data_id"], "cad_execution_approval_granted", **kwargs,
        )
        return "recorded"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: write_event(), range(8)))

    assert results == ["recorded"] * 8
    events = [
        event for event in list_audit_events(record["data_id"])
        if event["action"] == "cad_execution_approval_granted"
        and event["details"].get("approval_id") == "EVA-EXEC-CONCURRENT"
    ]
    assert len(events) == 1
    assert events[0]["details"] == kwargs["details"]

def test_owner_default_acl_allows_read_write_but_denies_execute_delete(tmp_path, monkeypatch):
    from src.data_governance import authorize_data_action

    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "owner-default-acl.txt"
    source.write_text("private data", encoding="utf-8")
    record = _register(source)

    for action in ("read", "write"):
        assert authorize_data_action(
            record["data_id"], actor_id="user-1",
            workspace_id="workspace-1", action=action,
        ) is True

    for action in ("execute", "delete"):
        assert authorize_data_action(
            record["data_id"], actor_id="user-1",
            workspace_id="workspace-1", action=action,
        ) is False


def test_owner_execute_and_delete_require_explicit_acl_grants(tmp_path, monkeypatch):
    from src.data_governance import authorize_data_action, set_permissions

    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "owner-explicit-acl.txt"
    source.write_text("private data", encoding="utf-8")
    record = _register(source)

    set_permissions(
        record["data_id"],
        {
            "read": ["user-1"],
            "write": ["user-1"],
            "execute": ["user-1"],
            "delete": ["user-1"],
        },
        actor_id="user-1",
    )

    for action in ("execute", "delete"):
        assert authorize_data_action(
            record["data_id"], actor_id="user-1",
            workspace_id="workspace-1", action=action,
        ) is True


def test_non_owner_requires_explicit_acl_grant_for_each_action(tmp_path, monkeypatch):
    from src.data_governance import authorize_data_action, set_permissions

    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "non-owner-acl.txt"
    source.write_text("private data", encoding="utf-8")
    record = _register(source)

    set_permissions(
        record["data_id"],
        {
            "read": ["user-1", "reviewer-1"],
            "write": ["user-1"],
            "execute": [],
            "delete": [],
        },
        actor_id="user-1",
    )

    assert authorize_data_action(
        record["data_id"], actor_id="reviewer-1",
        workspace_id="workspace-1", action="read",
    ) is True
    for action in ("write", "execute", "delete"):
        assert authorize_data_action(
            record["data_id"], actor_id="reviewer-1",
            workspace_id="workspace-1", action=action,
        ) is False

def test_governance_mutations_require_scoped_write_access(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "governed.txt"
    source.write_text("version one", encoding="utf-8")
    record = _register(source)

    updated = set_classification(
        record["data_id"], "confidential",
        owner_id="user-1", workspace_id="workspace-1", actor_id="user-1",
    )
    assert updated["classification"] == "confidential"
    assert list_audit_events(record["data_id"])[-1]["action"] == "classification_changed"

    with pytest.raises(PermissionError, match="not authorized"):
        set_classification(
            record["data_id"], "restricted",
            owner_id="user-1", workspace_id="workspace-1", actor_id="intruder",
        )
    with pytest.raises(KeyError):
        set_classification(
            record["data_id"], "restricted",
            owner_id="other-owner", workspace_id="workspace-1", actor_id="user-1",
        )
    assert get_record(record["data_id"])["classification"] == "confidential"


def test_location_and_revision_mutations_reject_wrong_scope_and_actor(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "source.txt"
    source.write_text("version one", encoding="utf-8")
    record = _register(source)
    moved = tmp_path / "moved.txt"
    moved.write_text("version one", encoding="utf-8")

    with pytest.raises(PermissionError, match="not authorized"):
        update_location(
            record["data_id"], moved, owner_id="user-1",
            workspace_id="workspace-1", actor_id="intruder",
        )
    with pytest.raises(KeyError):
        record_revision(
            record["data_id"], owner_id="user-1",
            workspace_id="wrong-workspace", actor_id="user-1",
        )
    with pytest.raises(PermissionError, match="not authorized"):
        record_revision(
            record["data_id"], owner_id="user-1",
            workspace_id="workspace-1", actor_id="intruder",
        )
    assert get_record(record["data_id"])["file_path"] == str(source.resolve())
    assert get_record(record["data_id"])["version"] == 1

