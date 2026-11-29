import sqlite3

import pytest

from src.deep_learning.registry import DeepLearningRegistry


def _registry(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "file-audit.sqlite3")
    registry.create_agent_job(
        "file-audit-job", "inspect workspace", "/workspace",
        owner_actor_id="alice",
    )
    return registry


def _append(registry, *, actor_id="alice", outcome="attempted"):
    return registry.append_agent_file_operation_audit(
        "file-audit-job",
        actor_id=actor_id,
        operation="delete",
        backup_id="a" * 32,
        sha256="b" * 64,
        outcome=outcome,
    )


def test_file_operation_audit_is_owner_bound_and_minimal(tmp_path):
    registry = _registry(tmp_path)
    event = _append(registry)

    assert event["job_id"] == "file-audit-job"
    assert event["actor_id"] == "alice"
    assert event["operation"] == "delete"
    assert event["backup_id"] == "a" * 32
    assert event["sha256"] == "b" * 64
    assert event["outcome"] == "attempted"
    assert registry.list_agent_file_operation_audit(
        "file-audit-job", owner_actor_id="alice"
    ) == [event]
    assert registry.list_agent_file_operation_audit(
        "file-audit-job", owner_actor_id="mallory"
    ) == []
    assert "path" not in event
    assert "content" not in event


def test_file_operation_audit_rejects_cross_owner_append(tmp_path):
    registry = _registry(tmp_path)
    with pytest.raises(PermissionError, match="owner mismatch"):
        _append(registry, actor_id="mallory")
    assert registry.list_agent_file_operation_audit(
        "file-audit-job", owner_actor_id="alice"
    ) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"operation": "execute"},
        {"outcome": "failed"},
        {"backup_id": "../" + "a" * 29},
        {"sha256": "not-a-digest"},
    ],
)
def test_file_operation_audit_rejects_invalid_metadata(tmp_path, kwargs):
    registry = _registry(tmp_path)
    values = {
        "operation": "delete",
        "backup_id": "a" * 32,
        "sha256": "b" * 64,
        "outcome": "attempted",
    }
    values.update(kwargs)
    with pytest.raises(ValueError):
        registry.append_agent_file_operation_audit(
            "file-audit-job", actor_id="alice", **values
        )


def test_file_operation_audit_is_append_only(tmp_path):
    registry = _registry(tmp_path)
    event = _append(registry)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with registry.connect() as conn:
            conn.execute(
                "UPDATE agent_file_operation_audit SET outcome='completed' "
                "WHERE event_id=?",
                (event["event_id"],),
            )
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with registry.connect() as conn:
            conn.execute(
                "DELETE FROM agent_file_operation_audit WHERE event_id=?",
                (event["event_id"],),
            )
    assert registry.list_agent_file_operation_audit(
        "file-audit-job", owner_actor_id="alice"
    ) == [event]


def test_file_operation_audit_schema_migration_is_idempotent(tmp_path):
    db_path = tmp_path / "file-audit-migration.sqlite3"
    first = DeepLearningRegistry(db_path)
    first.create_agent_job(
        "migration-job", "inspect", "/workspace", owner_actor_id="alice"
    )
    first.close()

    second = DeepLearningRegistry(db_path)
    assert second.list_agent_file_operation_audit(
        "migration-job", owner_actor_id="alice"
    ) == []


def test_job_retention_preserves_jobs_with_file_operation_audit(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "file-audit-retention.sqlite3")
    for index in range(100):
        job_id = f"file-job-{index:03d}"
        registry.create_agent_job(job_id, "inspect", "/workspace")
        registry.update_agent_job(job_id, status="done")

    registry.append_agent_file_operation_audit(
        "file-job-000", actor_id="legacy_shared_agent_api_key",
        operation="restore", backup_id="c" * 32, sha256="d" * 64,
        outcome="completed",
    )
    registry.create_agent_job("file-job-100", "inspect", "/workspace")

    assert registry.get_agent_job("file-job-000") is not None
    assert len(registry.list_agent_file_operation_audit(
        "file-job-000", owner_actor_id="legacy_shared_agent_api_key"
    )) == 1




def test_file_operation_audit_api_helper_authenticates_owner_scope(tmp_path):
    from pathlib import Path

    from src.agent_file_audit_api import list_owner_file_operation_audit

    registry = _registry(tmp_path)
    _append(registry, outcome="attempted")
    _append(registry, outcome="completed")

    events = list_owner_file_operation_audit(
        registry, job_id="file-audit-job", actor_id="alice"
    )
    assert [event["outcome"] for event in events] == ["attempted", "completed"]
    assert list_owner_file_operation_audit(
        registry, job_id="file-audit-job", actor_id="mallory"
    ) is None
    assert list_owner_file_operation_audit(
        registry, job_id="missing-job", actor_id="alice"
    ) is None

    service_source = (
        Path(__file__).resolve().parents[1] / "src" / "agent_service.py"
    ).read_text(encoding="utf-8")
    route_start = service_source.index(
        'def file_operation_audit(job_id: str, actor_id: str = Depends(require_key)):'
    )
    route_end = service_source.index('\n\n@router.', route_start)
    route = service_source[route_start:route_end]
    assert "Depends(require_key)" in route
    assert "list_owner_file_operation_audit(" in route
    assert 'HTTPException(404, "job not found")' in route



def test_local_file_audit_persists_authenticated_owner_context(tmp_path, monkeypatch):
    import json

    from src import agent_file_audit

    class _Storage:
        def __init__(self):
            self.files = {}

        def ensure_directory_tree(self, path):
            assert path == "audit"

        def atomic_write(self, path, data, *, replace=False):
            assert replace is False
            assert path.startswith("audit/")
            self.files[path] = data

    storage = _Storage()
    registry_events = []
    monkeypatch.setattr(
        agent_file_audit,
        "_append_registry_audit",
        lambda **kwargs: registry_events.append(kwargs),
    )

    event = agent_file_audit.record_file_operation_audit(
        storage,
        operation="delete",
        backup_id="e" * 32,
        sha256="f" * 64,
        outcome="attempted",
        job_id="owner-job",
        actor_id="alice",
    )

    persisted = json.loads(storage.files[f"audit/{event['event_id']}.json"])
    assert persisted["job_id"] == "owner-job"
    assert persisted["actor_id"] == "alice"
    assert registry_events == [{
        "job_id": "owner-job",
        "actor_id": "alice",
        "operation": "delete",
        "backup_id": "e" * 32,
        "sha256": "f" * 64,
        "outcome": "attempted",
    }]
