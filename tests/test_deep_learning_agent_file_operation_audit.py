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



def test_file_operation_audit_api_is_authenticated_and_owner_scoped(tmp_path, monkeypatch):
    import importlib
    import os

    monkeypatch.setenv("AGENT_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("AGENT_API_KEYS_JSON", '{"alice":"alice-secret","mallory":"mallory-secret"}')
    monkeypatch.delenv("AGENT_API_KEY", raising=False)
    service = importlib.import_module("src.agent_service")

    registry = DeepLearningRegistry(tmp_path / "file-audit-api.sqlite3")
    registry.create_agent_job(
        "api-owned-job", "inspect workspace", str(tmp_path),
        owner_actor_id="alice",
    )
    registry.append_agent_file_operation_audit(
        "api-owned-job", actor_id="alice", operation="delete",
        backup_id="e" * 32, sha256="f" * 64, outcome="attempted",
    )
    registry.append_agent_file_operation_audit(
        "api-owned-job", actor_id="alice", operation="delete",
        backup_id="e" * 32, sha256="f" * 64, outcome="completed",
    )
    monkeypatch.setattr(service, "_get_agent_registry", lambda: registry)

    assert service.require_key("alice-secret") == "alice"
    assert service.file_operation_audit(
        "api-owned-job", actor_id=service.require_key("alice-secret")
    )["events"] == registry.list_agent_file_operation_audit(
        "api-owned-job", owner_actor_id="alice"
    )

    with pytest.raises(Exception) as denied:
        service.file_operation_audit(
            "api-owned-job", actor_id=service.require_key("mallory-secret")
        )
    assert getattr(denied.value, "status_code", None) == 404

    with pytest.raises(Exception) as unauthenticated:
        service.require_key(None)
    assert getattr(unauthenticated.value, "status_code", None) == 401

    with pytest.raises(Exception) as missing:
        service.file_operation_audit("missing-job", actor_id="alice")
    assert getattr(missing.value, "status_code", None) == 404
    registry.close()
