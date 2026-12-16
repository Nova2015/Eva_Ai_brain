import json

import pytest

from src.data_governance import get_record, register_import, sha256_file
from src.engineering import execution_policy
from src.engineering.topology_optimization_3d import (
    build_topology_optimization_3d_identity,
    run_governed_topology_optimization_3d,
)


def _request(tmp_path, *, extra=None, project_id="project-3d", component_id="bracket"):
    payload = {
        "nx": 2, "ny": 1, "nz": 1,
        "length_mm": 20.0, "width_mm": 10.0, "height_mm": 10.0,
        "young_modulus_mpa": 70000.0, "poisson_ratio": 0.3,
        "volume_fraction": 0.5,
        "loads": [{"node_id": 12, "dof": "z", "value": -10.0}],
        "fixed_dofs": [
            {"node_id": node, "dof": dof}
            for node in (1, 4, 7, 10) for dof in ("x", "y", "z")
        ],
        "max_iterations": 4, "filter_radius_elements": 1.6,
    }
    if extra:
        payload.update(extra)
    path = tmp_path / "topology-3d-request.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    record = register_import(
        path, source="test:topology_optimization_3d_request",
        owner_id="owner-3d", workspace_id="engineering-3d",
        actor_id="owner-3d", classification="confidential",
        permissions={
            "read": ["owner-3d"], "write": ["owner-3d"],
            "execute": ["owner-3d"],
        },
        project_id=project_id, component_id=component_id,
    )
    return path, record


def _approve(record):
    identity = build_topology_optimization_3d_identity(
        record["data_id"], owner_id="owner-3d",
        workspace_id="engineering-3d", actor_id="owner-3d",
    )
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="topology_optimization_3d_hex8",
        owner_id="owner-3d", workspace_id="engineering-3d",
        actor_id="owner-3d", approved=True, execution_identity=identity,
    )
    return identity, approval


def _isolate_databases(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX_DIR", str(tmp_path / "sandbox"))


def test_governed_3d_hex8_consumes_approval_and_registers_inherited_result(tmp_path, monkeypatch):
    _isolate_databases(tmp_path, monkeypatch)
    _, record = _request(tmp_path)
    _, approval = _approve(record)

    result = run_governed_topology_optimization_3d(
        record["data_id"], approval["approval_id"],
        owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
    )

    assert result["analysis_type"] == "3D_solid"
    assert result["element_type"] == "HEX8"
    assert result["approval"]["approval_token_verified"] is True
    assert result["approval"]["approval_id"] == approval["approval_id"]
    assert result["external_solver_invoked"] is False
    assert result["geometry_export_performed"] is False
    artifact = result["result_artifact"]
    artifact_record = get_record(artifact["data_id"])
    assert artifact_record is not None
    assert artifact_record["owner_id"] == "owner-3d"
    assert artifact_record["workspace_id"] == "engineering-3d"
    assert artifact_record["classification"] == "confidential"
    assert artifact_record["project_id"] == "project-3d"
    assert artifact_record["component_id"] == "bracket"
    assert artifact_record["permissions"] == {
        "read": ["owner-3d"], "write": ["owner-3d"],
    }
    assert artifact_record["source"] == "engineering_generated:topology_optimization_3d_hex8_result"
    assert sha256_file(artifact_record["file_path"]) == artifact["sha256"]
    assert artifact_record["sha256"] == artifact["sha256"]
    saved = json.loads(open(artifact_record["file_path"], encoding="utf-8").read())
    assert saved["analysis_type"] == "3D_solid"
    assert saved["approval"]["approval_token_verified"] is True
    with pytest.raises(PermissionError, match="already consumed"):
        run_governed_topology_optimization_3d(
            record["data_id"], approval["approval_id"],
            owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        )


def test_governed_3d_hex8_rejects_request_tampering_after_approval(tmp_path, monkeypatch):
    _isolate_databases(tmp_path, monkeypatch)
    path, record = _request(tmp_path)
    _, approval = _approve(record)
    path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        run_governed_topology_optimization_3d(
            record["data_id"], approval["approval_id"],
            owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        )


def test_governed_3d_hex8_rejects_request_identity_and_approval_fields(tmp_path, monkeypatch):
    _isolate_databases(tmp_path, monkeypatch)
    path, _ = _request(tmp_path, extra={"approved": True})
    record = register_import(
        path, source="test:topology_optimization_3d_request",
        owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        classification="confidential",
        permissions={"read": ["owner-3d"], "write": ["owner-3d"], "execute": ["owner-3d"]},
    )
    _, approval = _approve(record)
    with pytest.raises(ValueError, match="identity or approval"):
        run_governed_topology_optimization_3d(
            record["data_id"], approval["approval_id"],
            owner_id="owner-3d", workspace_id="engineering-3d", actor_id="owner-3d",
        )


def test_3d_topology_api_approval_and_http_execution_lifecycle(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.auth_dependency import get_user_id
    from src.engineering.topology_routes import router

    _isolate_databases(tmp_path, monkeypatch)
    _, record = _request(tmp_path)
    app = FastAPI()
    app.include_router(router, prefix="/engineering")
    app.dependency_overrides[get_user_id] = lambda: "owner-3d"

    with TestClient(app) as client:
        approved = client.post("/engineering/topology/3d/approve", json={
            "request_data_id": record["data_id"],
            "workspace_id": "engineering-3d",
            "approved": True,
        })
        assert approved.status_code == 200, approved.text
        body = approved.json()
        assert body["approval"]["tool_id"] == "topology_optimization_3d_hex8"
        assert body["execution_performed"] is False
        executed = client.post("/engineering/topology/3d/optimize", json={
            "request_data_id": record["data_id"],
            "workspace_id": "engineering-3d",
            "approval_id": body["approval"]["approval_id"],
        })
        assert executed.status_code == 200, executed.text
        result = executed.json()
        assert result["result"]["analysis_type"] == "3D_solid"
        assert result["result"]["approval"]["approval_token_verified"] is True
        assert result["geometry_export_performed"] is False


def test_3d_topology_api_rejects_missing_authentication():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.engineering.topology_routes import router

    app = FastAPI()
    app.include_router(router, prefix="/engineering")
    with TestClient(app) as client:
        response = client.post("/engineering/topology/3d/approve", json={
            "request_data_id": "not-used",
            "workspace_id": "engineering-3d",
            "approved": True,
        })
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"


def test_3d_topology_api_requires_explicit_approval(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering.topology_routes import (
        TopologyOptimization3DApprovalRequest,
        engineering_approve_topology_optimization_3d,
    )

    _isolate_databases(tmp_path, monkeypatch)
    _, record = _request(tmp_path)
    with pytest.raises(HTTPException) as exc:
        engineering_approve_topology_optimization_3d(
            TopologyOptimization3DApprovalRequest(
                request_data_id=record["data_id"],
                workspace_id="engineering-3d",
                approved=False,
            ),
            user_id="owner-3d",
        )
    assert exc.value.status_code == 403


def test_3d_topology_router_exposes_separate_governed_paths():
    from src.engineering.topology_routes import router

    paths = {route.path for route in router.routes}
    assert "/topology/3d/approve" in paths
    assert "/topology/3d/optimize" in paths
