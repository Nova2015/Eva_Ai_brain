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



def test_execution_approval_audit_recovery_route_requires_authentication_and_scopes_owner(
    monkeypatch,
):
    calls = {}

    def recover(approval_id, **kwargs):
        calls["approval_id"] = approval_id
        calls.update(kwargs)
        return {"approval_id": approval_id, "status": "recorded"}

    monkeypatch.setattr(
        routes.execution_policy, "recover_execution_approval_audit", recover,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_recover_execution_approval_audit(
            "EVA-EXEC-ONE",
            routes.ExecutionApprovalAuditRecoveryRequest(workspace_id="cad"),
            user_id="anonymous",
        )
    assert error.value.status_code == 401
    assert calls == {}

    result = routes.engineering_recover_execution_approval_audit(
        "EVA-EXEC-ONE",
        routes.ExecutionApprovalAuditRecoveryRequest(workspace_id="cad"),
        user_id="owner-1",
    )
    assert result == {
        "ok": True,
        "audit": {"approval_id": "EVA-EXEC-ONE", "status": "recorded"},
    }
    assert calls == {
        "approval_id": "EVA-EXEC-ONE",
        "owner_id": "owner-1",
        "workspace_id": "cad",
        "actor_id": "owner-1",
    }


def test_execution_approval_audit_recovery_route_maps_policy_errors(monkeypatch):
    def fail(*args, **kwargs):
        raise PermissionError("owner scope denied")

    monkeypatch.setattr(
        routes.execution_policy, "recover_execution_approval_audit", fail,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_recover_execution_approval_audit(
            "EVA-EXEC-ONE",
            routes.ExecutionApprovalAuditRecoveryRequest(workspace_id="cad"),
            user_id="owner-1",
        )
    assert error.value.status_code == 403

    def conflict(*args, **kwargs):
        raise RuntimeError("audit state changed")

    monkeypatch.setattr(
        routes.execution_policy, "recover_execution_approval_audit", conflict,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_recover_execution_approval_audit(
            "EVA-EXEC-ONE",
            routes.ExecutionApprovalAuditRecoveryRequest(workspace_id="cad"),
            user_id="owner-1",
        )
    assert error.value.status_code == 409

    def missing(*args, **kwargs):
        raise KeyError("audit not found")

    monkeypatch.setattr(
        routes.execution_policy, "recover_execution_approval_audit", missing,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_recover_execution_approval_audit(
            "EVA-EXEC-ONE",
            routes.ExecutionApprovalAuditRecoveryRequest(workspace_id="cad"),
            user_id="owner-1",
        )
    assert error.value.status_code == 404

    def invalid(*args, **kwargs):
        raise ValueError("unsupported audit state")

    monkeypatch.setattr(
        routes.execution_policy, "recover_execution_approval_audit", invalid,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_recover_execution_approval_audit(
            "EVA-EXEC-ONE",
            routes.ExecutionApprovalAuditRecoveryRequest(workspace_id="cad"),
            user_id="owner-1",
        )
    assert error.value.status_code == 400



def test_execution_approval_audit_recovery_route_rejects_binding_scope_mismatch(
    monkeypatch,
):
    calls = []

    def reject_mismatch(approval_id, **kwargs):
        calls.append((approval_id, kwargs))
        raise PermissionError("Execution approval audit scope does not match its approval")

    monkeypatch.setattr(
        routes.execution_policy, "recover_execution_approval_audit", reject_mismatch,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_recover_execution_approval_audit(
            "EVA-EXEC-TAMPERED",
            routes.ExecutionApprovalAuditRecoveryRequest(workspace_id="cad"),
            user_id="owner-1",
        )
    assert error.value.status_code == 403
    assert calls == [(
        "EVA-EXEC-TAMPERED",
        {"owner_id": "owner-1", "workspace_id": "cad", "actor_id": "owner-1"},
    )]
