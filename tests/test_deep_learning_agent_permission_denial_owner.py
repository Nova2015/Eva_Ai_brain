import pytest

from src.deep_learning.registry import DeepLearningRegistry


def test_permission_denial_audit_requires_authenticated_job_owner(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "permission-denial-owner.sqlite3")
    registry.create_agent_job(
        "owned-agent-job",
        "Inspect the CAD workspace",
        str(tmp_path),
        owner_actor_id="alice",
    )

    with pytest.raises(PermissionError, match="owner mismatch"):
        registry.append_agent_permission_denial(
            "owned-agent-job",
            actor_id="mallory",
            required_permissions=["delete"],
            missing_permissions=["delete"],
        )

    assert registry.list_agent_permission_denials("owned-agent-job") == []

    event = registry.append_agent_permission_denial(
        "owned-agent-job",
        actor_id="alice",
        required_permissions=["delete"],
        missing_permissions=["delete"],
    )
    assert event["actor_id"] == "alice"
    assert registry.list_agent_permission_denials("owned-agent-job") == [event]
    registry.close()


def test_permission_denial_audit_rejects_unknown_job(tmp_path):
    registry = DeepLearningRegistry(tmp_path / "permission-denial-missing-job.sqlite3")

    with pytest.raises(PermissionError, match="owner mismatch"):
        registry.append_agent_permission_denial(
            "missing-agent-job",
            actor_id="alice",
            required_permissions=["write"],
            missing_permissions=["write"],
        )

    registry.close()
