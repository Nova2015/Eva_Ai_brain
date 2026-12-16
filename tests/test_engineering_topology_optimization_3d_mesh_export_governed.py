import json

import pytest

from src.data_governance import get_record, register_import, sha256_file
from src.engineering.calculix_mesh_converter import parse_gmsh_msh22_ascii
from src.engineering.topology_optimization_3d import (
    approve_topology_optimization_3d_mesh_export,
    run_governed_topology_optimization_3d_mesh_export,
)


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX_DIR", str(tmp_path / "sandbox"))


def _source_result(tmp_path):
    payload = {
        "element_type": "HEX8",
        "analysis_type": "3D_solid",
        "mesh": {"nx": 2, "ny": 1, "nz": 1, "domain_mm": [20.0, 10.0, 10.0]},
        "density_grid_z_y_x": [[[0.9, 0.1]]],
    }
    path = tmp_path / "topology-3d-result.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    record = register_import(
        path, source="test:topology_optimization_3d_result",
        owner_id="owner-3d", workspace_id="engineering-3d",
        actor_id="owner-3d", classification="confidential",
        permissions={"read": ["owner-3d"], "write": ["owner-3d"]},
        project_id="project-3d", component_id="bracket",
    )
    return path, record


def _approve(record, threshold=0.5):
    return approve_topology_optimization_3d_mesh_export(
        record["data_id"], density_threshold=threshold,
        owner_id="owner-3d", workspace_id="engineering-3d",
        actor_id="owner-3d", approved=True,
    )


def test_mesh_export_requires_separate_approval_and_registers_non_executable_mesh(
    tmp_path, monkeypatch
):
    _isolate(tmp_path, monkeypatch)
    _, source = _source_result(tmp_path)
    assert source["permissions"] == {"read": ["owner-3d"], "write": ["owner-3d"]}
    approval = _approve(source)

    result = run_governed_topology_optimization_3d_mesh_export(
        source["data_id"], approval["approval_id"], density_threshold=0.5,
        owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
    )

    assert result["approval_token_verified"] is True
    assert result["execution_performed"] is False
    assert result["solver_execution_performed"] is False
    assert result["geometry_export_performed"] is False
    assert result["machine_or_controller_started"] is False
    assert result["mesh_format"] == "gmsh-msh-2.2-ascii"
    assert result["retained_element_count"] == 1
    artifact = result["mesh_artifact"]
    registered = get_record(artifact["data_id"])
    assert registered["owner_id"] == "owner-3d"
    assert registered["workspace_id"] == "engineering-3d"
    assert registered["classification"] == "confidential"
    assert registered["project_id"] == "project-3d"
    assert registered["component_id"] == "bracket"
    assert registered["permissions"] == {
        "read": ["owner-3d"], "write": ["owner-3d"],
    }
    assert registered["source"] == (
        "engineering_generated:topology_optimization_3d_hex8_mesh"
    )
    assert sha256_file(registered["file_path"]) == artifact["sha256"]
    parsed = parse_gmsh_msh22_ascii(registered["file_path"])
    assert parsed["element_type"] == "C3D8"
    assert parsed["element_count"] == 1
    with pytest.raises(PermissionError, match="already consumed"):
        run_governed_topology_optimization_3d_mesh_export(
            source["data_id"], approval["approval_id"], density_threshold=0.5,
            owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        )


def test_mesh_export_approval_is_bound_to_density_threshold(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    _, source = _source_result(tmp_path)
    approval = _approve(source, threshold=0.5)
    with pytest.raises(PermissionError, match="identity"):
        run_governed_topology_optimization_3d_mesh_export(
            source["data_id"], approval["approval_id"], density_threshold=0.6,
            owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        )


def test_mesh_export_rejects_source_tampering_after_approval(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    path, source = _source_result(tmp_path)
    approval = _approve(source)
    path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        run_governed_topology_optimization_3d_mesh_export(
            source["data_id"], approval["approval_id"], density_threshold=0.5,
            owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        )


def test_mesh_export_requires_explicit_approval(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    _, source = _source_result(tmp_path)
    with pytest.raises(PermissionError, match="explicit approval"):
        approve_topology_optimization_3d_mesh_export(
            source["data_id"], density_threshold=0.5,
            owner_id="owner-3d", workspace_id="engineering-3d",
            actor_id="owner-3d", approved=False,
        )


def test_mesh_export_rejects_non_owner(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    _, source = _source_result(tmp_path)
    with pytest.raises(PermissionError, match="data owner"):
        approve_topology_optimization_3d_mesh_export(
            source["data_id"], density_threshold=0.5,
            owner_id="owner-3d", workspace_id="engineering-3d",
            actor_id="different-user", approved=True,
        )


def test_mesh_export_api_approval_and_execution_lifecycle(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.auth_dependency import get_user_id
    from src.engineering.topology_routes import router

    _isolate(tmp_path, monkeypatch)
    _, source = _source_result(tmp_path)
    app = FastAPI()
    app.include_router(router, prefix="/engineering")
    app.dependency_overrides[get_user_id] = lambda: "owner-3d"

    with TestClient(app) as client:
        approved = client.post("/engineering/topology/3d/mesh-export/approve", json={
            "result_data_id": source["data_id"], "workspace_id": "engineering-3d",
            "density_threshold": 0.5, "approved": True,
        })
        assert approved.status_code == 200, approved.text
        body = approved.json()
        assert body["mesh_export_performed"] is False
        executed = client.post("/engineering/topology/3d/mesh-export", json={
            "result_data_id": source["data_id"], "workspace_id": "engineering-3d",
            "density_threshold": 0.5,
            "approval_id": body["approval"]["approval_id"],
        })
        assert executed.status_code == 200, executed.text
        assert executed.json()["result"]["approval_token_verified"] is True


def test_mesh_export_api_rejects_missing_authentication():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.engineering.topology_routes import router

    app = FastAPI()
    app.include_router(router, prefix="/engineering")
    with TestClient(app) as client:
        response = client.post("/engineering/topology/3d/mesh-export/approve", json={
            "result_data_id": "not-used", "workspace_id": "engineering-3d",
            "density_threshold": 0.5, "approved": True,
        })
    assert response.status_code == 401

def test_mesh_export_fails_closed_when_grant_audit_fails_and_recovery_revokes(
    tmp_path, monkeypatch
):
    from src import data_governance
    from src.engineering import topology_optimization_3d as topology3d
    from src.engineering import execution_policy

    _isolate(tmp_path, monkeypatch)
    _, source = _source_result(tmp_path)
    original_record_event = data_governance.record_governance_event
    def fail_grant_audit(*args, **kwargs):
        raise RuntimeError("simulated governance audit outage")

    monkeypatch.setattr(data_governance, "record_governance_event", fail_grant_audit)
    with pytest.raises(RuntimeError, match="audit outage"):
        _approve(source)
    approval_id = None
    with execution_policy._connect() as conn:
        rows = conn.execute(
            "SELECT approval_id FROM topology_3d_mesh_export_approvals"
        ).fetchall()
        assert len(rows) == 1
        approval_id = rows[0]["approval_id"]

    with pytest.raises(PermissionError, match="audit is not recorded"):
        run_governed_topology_optimization_3d_mesh_export(
            source["data_id"], approval_id, density_threshold=0.5,
            owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        )

    monkeypatch.setattr(data_governance, "record_governance_event", original_record_event)
    recovered = topology3d.recover_topology_optimization_3d_mesh_export_approval_audit(
        approval_id, owner_id="owner-3d", workspace_id="engineering-3d",
        actor_id="owner-3d",
    )
    assert recovered["status"] == "revoked_after_audit_recovery"
    with execution_policy._connect() as conn:
        row = conn.execute(
            "SELECT governance_audit_status, revoked_at FROM topology_3d_mesh_export_approvals WHERE approval_id=?",
            (approval_id,),
        ).fetchone()
    assert row["governance_audit_status"] == "recorded"
    assert row["revoked_at"] is not None
    with pytest.raises(PermissionError, match="revoked"):
        run_governed_topology_optimization_3d_mesh_export(
            source["data_id"], approval_id, density_threshold=0.5,
            owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        )


def test_mesh_export_grant_audit_uses_stable_idempotency_key(tmp_path, monkeypatch):
    from src import data_governance
    from src.engineering import execution_policy

    _isolate(tmp_path, monkeypatch)
    _, source = _source_result(tmp_path)
    original_record_event = data_governance.record_governance_event
    calls = []

    def capture_event(*args, **kwargs):
        calls.append(kwargs.get("idempotency_key"))
        return original_record_event(*args, **kwargs)

    monkeypatch.setattr(data_governance, "record_governance_event", capture_event)
    approval = _approve(source)
    assert calls == [f"{approval['approval_id']}:grant"]
    with execution_policy._connect() as conn:
        row = conn.execute(
            "SELECT governance_audit_status FROM topology_3d_mesh_export_approvals WHERE approval_id=?",
            (approval["approval_id"],),
        ).fetchone()
    assert row["governance_audit_status"] == "recorded"
