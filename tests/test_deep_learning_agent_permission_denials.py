import sqlite3

import pytest

from src.deep_learning.registry import DeepLearningRegistry


def _job(registry):
    registry.create_agent_job(
        "job-denial-1", "inspect project", "/workspace",
        owner_actor_id="authenticated_agent_api_key",
    )
    return "job-denial-1"


def test_permission_denial_audit_records_only_capabilities_and_actor(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "permission-denial.sqlite3")
    job_id = _job(registry)

    event = registry.append_agent_permission_denial(
        job_id,
        actor_id="authenticated_agent_api_key",
        required_permissions=["read", "write"],
        missing_permissions=["write"],
    )

    assert event["job_id"] == job_id
    assert event["required_permissions"] == ["read", "write"]
    assert event["missing_permissions"] == ["write"]
    assert event["actor_id"] == "authenticated_agent_api_key"
    assert registry.list_agent_permission_denials(job_id) == [event]
    assert "action" not in event
    assert "path" not in event


def test_permission_denial_audit_is_append_only(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "permission-denial-immutable.sqlite3")
    job_id = _job(registry)
    event = registry.append_agent_permission_denial(
        job_id, actor_id="authenticated_agent_api_key",
        required_permissions=["execute"], missing_permissions=["execute"],
    )

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with registry.connect() as conn:
            conn.execute(
                "UPDATE agent_permission_denials SET actor_id='mallory' WHERE event_id=?",
                (event["event_id"],),
            )

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with registry.connect() as conn:
            conn.execute(
                "DELETE FROM agent_permission_denials WHERE event_id=?",
                (event["event_id"],),
            )

    assert registry.list_agent_permission_denials(job_id) == [event]


def test_permission_denial_audit_rejects_invalid_permissions_and_missing_job(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "permission-denial-validation.sqlite3")
    with pytest.raises(PermissionError, match="owner mismatch"):
        registry.append_agent_permission_denial(
            "missing-job", actor_id="alice",
            required_permissions=["delete"], missing_permissions=["delete"],
        )
    job_id = _job(registry)
    with pytest.raises(ValueError, match="permission list"):
        registry.append_agent_permission_denial(
            job_id, actor_id="alice",
            required_permissions=["root"], missing_permissions=["root"],
        )
    with pytest.raises(ValueError, match="subset"):
        registry.append_agent_permission_denial(
            job_id, actor_id="alice",
            required_permissions=["read"], missing_permissions=["delete"],
        )
    with pytest.raises(ValueError, match="actor identity"):
        registry.append_agent_permission_denial(
            job_id, actor_id=" ",
            required_permissions=["read"], missing_permissions=["read"],
        )


def test_permission_denial_audit_schema_is_idempotent(tmp_path):
    db_path = tmp_path / "permission-denial-migration.sqlite3"
    first = DeepLearningRegistry(db_path)
    _job(first)
    first.close()

    second = DeepLearningRegistry(db_path)
    assert second.list_agent_permission_denials("job-denial-1") == []


def test_job_retention_preserves_jobs_with_permission_denial_history(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "permission-denial-retention.sqlite3")
    for index in range(100):
        job_id = f"denial-job-{index:03d}"
        registry.create_agent_job(
            job_id, "inspect project", "/workspace", owner_actor_id="alice"
        )
        registry.update_agent_job(job_id, status="done")

    retained_job_id = "denial-job-000"
    registry.append_agent_permission_denial(
        retained_job_id, actor_id="alice",
        required_permissions=["delete"], missing_permissions=["delete"],
    )
    registry.create_agent_job("denial-job-100", "inspect project", "/workspace")

    assert registry.get_agent_job(retained_job_id) is not None
    assert registry.list_agent_permission_denials(retained_job_id)[0]["actor_id"] == "alice"
    assert registry.get_agent_job("denial-job-100") is not None
