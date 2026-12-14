import pytest
from fastapi import HTTPException

from src.engineering import routes


def test_pending_execution_approval_audit_route_requires_authentication_and_scopes_owner(
    monkeypatch,
):
    calls = {}

    def list_pending(**kwargs):
        calls.update(kwargs)
        return [{"approval_id": "EVA-EXEC-ONE", "governance_audit_status": "pending"}]

    monkeypatch.setattr(
        routes.execution_policy,
        "list_pending_execution_approval_audits",
        list_pending,
    )

    with pytest.raises(HTTPException) as error:
        routes.engineering_pending_execution_approval_audits(
            workspace_id="cad", user_id="anonymous",
        )
    assert error.value.status_code == 401
    assert calls == {}

    result = routes.engineering_pending_execution_approval_audits(
        workspace_id="cad", user_id="owner-1",
    )
    assert result == {
        "ok": True,
        "pending_audits": [
            {"approval_id": "EVA-EXEC-ONE", "governance_audit_status": "pending"}
        ],
    }
    assert calls == {
        "owner_id": "owner-1",
        "workspace_id": "cad",
        "actor_id": "owner-1",
    }


def test_pending_execution_approval_audit_route_maps_policy_errors(monkeypatch):
    def fail(**kwargs):
        raise PermissionError("owner scope denied")

    monkeypatch.setattr(
        routes.execution_policy,
        "list_pending_execution_approval_audits",
        fail,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_pending_execution_approval_audits(
            workspace_id="cad", user_id="owner-1",
        )
    assert error.value.status_code == 403
