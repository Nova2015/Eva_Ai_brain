import sqlite3

import pytest

from src.deep_learning.registry import DeepLearningRegistry


def _job(registry):
    registry.create_agent_job(\n        "job-audit-1", "inspect project", "/workspace",\n        owner_actor_id="authenticated_agent_api_key",\n    )
    return "job-audit-1"


def test_agent_approval_audit_records_decision_and_actor(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-audit.sqlite3")
    job_id = _job(registry)

    event = registry.append_agent_approval_event(
        job_id, decision=True, actor_id="authenticated_agent_api_key"
    )

    assert event["job_id"] == job_id
    assert event["decision"] is True
    assert event["actor_id"] == "authenticated_agent_api_key"
    assert registry.list_agent_approval_events(job_id) == [event]


def test_agent_approval_audit_is_append_only(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-audit-immutable.sqlite3")
    job_id = _job(registry)
    event = registry.append_agent_approval_event(
        job_id, decision=False, actor_id="authenticated_agent_api_key"
    )

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with registry.connect() as conn:
            conn.execute(
                "UPDATE agent_approval_audit SET decision=1 WHERE event_id=?",
                (event["event_id"],),
            )

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with registry.connect() as conn:
            conn.execute(
                "DELETE FROM agent_approval_audit WHERE event_id=?",
                (event["event_id"],),
            )

    assert registry.list_agent_approval_events(job_id) == [event]


def test_agent_approval_audit_rejects_missing_job_and_invalid_actor(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-audit-validation.sqlite3")
    with pytest.raises(sqlite3.IntegrityError):
        registry.append_agent_approval_event(
            "missing-job", decision=True, actor_id="authenticated_agent_api_key"
        )
    job_id = _job(registry)
    with pytest.raises(ValueError, match="actor identity"):
        registry.append_agent_approval_event(job_id, decision=True, actor_id=" ")



def test_job_retention_preserves_jobs_with_immutable_approval_history(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-audit-retention.sqlite3")
    for index in range(100):
        job_id = f"job-{index:03d}"
        registry.create_agent_job(job_id, "inspect project", "/workspace")
        registry.update_agent_job(job_id, status="done")

    retained_job_id = "job-000"
    registry.append_agent_approval_event(
        retained_job_id, decision=True, actor_id="authenticated_agent_api_key"
    )

    registry.create_agent_job("job-100", "inspect project", "/workspace")

    assert registry.get_agent_job(retained_job_id) is not None
    assert registry.list_agent_approval_events(retained_job_id)[0]["decision"] is True
    assert registry.get_agent_job("job-100") is not None


def test_agent_approval_state_and_audit_commit_atomically(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-audit-atomic.sqlite3")
    job_id = _job(registry)
    assert registry.get_agent_job(job_id)["owner_actor_id"] == "authenticated_agent_api_key"
    registry.update_agent_job(job_id, status="waiting_approval")
    assert registry.get_agent_job(job_id)["status"] == "waiting_approval"

    event = registry.record_agent_approval(
        job_id, decision=True, actor_id="authenticated_agent_api_key"
    )

    job = registry.get_agent_job(job_id)
    assert job["status"] == "approval_received"
    assert job["approved"] is True
    assert registry.list_agent_approval_events(job_id) == [event]


def test_agent_approval_audit_failure_rolls_back_job_state(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-audit-rollback.sqlite3")
    job_id = _job(registry)
    assert registry.get_agent_job(job_id)["owner_actor_id"] == "authenticated_agent_api_key"
    registry.update_agent_job(job_id, status="waiting_approval")
    assert registry.get_agent_job(job_id)["status"] == "waiting_approval"
    with registry.connect() as conn:
        conn.execute(
            """CREATE TRIGGER reject_test_approval_audit
               BEFORE INSERT ON agent_approval_audit
               BEGIN SELECT RAISE(ABORT, 'forced audit failure'); END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="forced audit failure"):
        registry.record_agent_approval(
            job_id, decision=True, actor_id="authenticated_agent_api_key"
        )

    job = registry.get_agent_job(job_id)
    assert job["status"] == "waiting_approval"
    assert job["approved"] is None
    assert registry.list_agent_approval_events(job_id) == []



def test_agent_job_owner_scope_blocks_cross_actor_reads_and_approvals(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "agent-owner-scope.sqlite3")
    registry.create_agent_job(
        "owned-job", "inspect project", "/workspace", owner_actor_id="alice"
    )
    registry.update_agent_job("owned-job", status="waiting_approval")

    assert registry.get_agent_job("owned-job", owner_actor_id="alice") is not None
    assert registry.get_agent_job("owned-job", owner_actor_id="mallory") is None

    with pytest.raises(RuntimeError, match="not awaiting approval"):
        registry.record_agent_approval(
            "owned-job", decision=True, actor_id="mallory"
        )

    job = registry.get_agent_job("owned-job", owner_actor_id="alice")
    assert job["status"] == "waiting_approval"
    assert registry.list_agent_approval_events("owned-job") == []


def test_legacy_agent_jobs_migrate_to_shared_principal_scope(tmp_path):
    db_path = tmp_path / "legacy-agent.sqlite3"
    registry = DeepLearningRegistry(db_path)
    registry.create_agent_job("legacy-job", "inspect project", "/workspace")
    with registry.connect() as conn:
        conn.execute("ALTER TABLE agent_jobs DROP COLUMN owner_actor_id")
    registry.close()

    migrated = DeepLearningRegistry(db_path)
    job = migrated.get_agent_job("legacy-job")
    assert job["owner_actor_id"] == "legacy_shared_agent_api_key"
