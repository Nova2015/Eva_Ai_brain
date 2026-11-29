import sqlite3

import pytest

from src.deep_learning.registry import DeepLearningRegistry


def _job(registry):
    registry.create_agent_job("job-audit-1", "inspect project", "/workspace")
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
