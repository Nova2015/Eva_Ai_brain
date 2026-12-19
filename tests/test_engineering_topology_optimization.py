import json

import numpy as np
import pytest

from src.data_governance import register_import
from src.engineering import execution_policy

from src.engineering.topology_optimization import _optimize_topology_2d


def _case(**overrides):
    nx, ny = 8, 3
    nodes_per_row = nx + 1
    fixed = [
        {"node_id": j * nodes_per_row + 1, "dof": dof}
        for j in range(ny + 1)
        for dof in ("x", "y")
    ]
    args = {
        "nx": nx,
        "ny": ny,
        "length_mm": 80.0,
        "height_mm": 30.0,
        "thickness_mm": 2.0,
        "young_modulus_mpa": 210000.0,
        "poisson_ratio": 0.3,
        "volume_fraction": 0.4,
        "loads": [{"node_id": (ny + 1) * nodes_per_row, "dof": "y", "value": -100.0}],
        "fixed_dofs": fixed,
        "owner_id": "owner-1",
        "actor_id": "owner-1",
        "approved": True,
        "max_iterations": 60,
        "filter_radius_elements": 1.5,
    }
    args.update(overrides)
    return args


def test_optimizer_returns_converged_q4_plane_stress_result():
    result = _optimize_topology_2d(**_case())
    assert result["status"] == "converged"
    assert result["method"] == "SIMP"
    assert result["element_type"] == "Q4"
    assert result["analysis_type"] == "2D_plane_stress"
    assert result["objective"] == "minimize_compliance"
    assert result["mesh"]["element_count"] == 24
    assert result["mesh"]["node_count"] == 36
    assert result["compliance"] > 0
    assert result["volume_fraction_achieved"] == pytest.approx(0.4, abs=1e-8)
    assert result["volume_constraint_satisfied"] is True


def test_density_grid_shape_and_bounds():
    result = _optimize_topology_2d(**_case())
    density = np.asarray(result["density_grid_bottom_to_top"])
    assert density.shape == (3, 8)
    assert np.all(density >= 0.001)
    assert np.all(density <= 1.0)


def test_result_reports_no_external_execution_or_export():
    result = _optimize_topology_2d(**_case())
    assert result["approval"]["approval_token_verified"] is False
    assert result["external_solver_invoked"] is False
    assert result["solver_execution_performed"] is False
    assert result["geometry_export_performed"] is False
    assert result["machine_or_controller_started"] is False


def test_result_reports_caller_approval_and_owner():
    result = _optimize_topology_2d(**_case())
    assert result["approval"] == {
        "approved": True,
        "owner_id": "owner-1",
        "actor_id": "owner-1",
        "approval_token_verified": False,
    }


def test_rejects_missing_explicit_approval():
    with pytest.raises(PermissionError, match="Explicit caller approval"):
        _optimize_topology_2d(**_case(approved=False))


def test_rejects_actor_different_from_owner():
    with pytest.raises(PermissionError, match="data owner"):
        _optimize_topology_2d(**_case(actor_id="other-user"))


@pytest.mark.parametrize("field,value", [
    ("nx", 0),
    ("ny", -1),
    ("nx", True),
    ("ny", 2.5),
])
def test_rejects_invalid_mesh_dimensions(field, value):
    with pytest.raises((TypeError, ValueError)):
        _optimize_topology_2d(**_case(**{field: value}))


@pytest.mark.parametrize("field,value", [
    ("length_mm", 0),
    ("height_mm", float("inf")),
    ("thickness_mm", -1),
    ("young_modulus_mpa", float("nan")),
])
def test_rejects_invalid_geometry_or_material(field, value):
    with pytest.raises((TypeError, ValueError)):
        _optimize_topology_2d(**_case(**{field: value}))


@pytest.mark.parametrize("value", [-0.1, 0.0, 1.0, 1.1])
def test_rejects_invalid_volume_fraction(value):
    with pytest.raises(ValueError, match="volume_fraction"):
        _optimize_topology_2d(**_case(volume_fraction=value))


def test_accepts_valid_volume_fraction_of_half():
    result = _optimize_topology_2d(**_case(volume_fraction=0.5))
    assert result["volume_fraction_target"] == pytest.approx(0.5)
    assert result["volume_fraction_achieved"] == pytest.approx(0.5, abs=1e-8)


def test_rejects_empty_loads():
    with pytest.raises(ValueError, match="concentrated load"):
        _optimize_topology_2d(**_case(loads=[]))


def test_rejects_out_of_range_load_node():
    with pytest.raises(ValueError, match="Load node_id"):
        _optimize_topology_2d(**_case(loads=[{"node_id": 999, "dof": "y", "value": -1}]))


def test_rejects_invalid_load_dof():
    with pytest.raises(ValueError, match="dof"):
        _optimize_topology_2d(**_case(loads=[{"node_id": 36, "dof": "z", "value": -1}]))


def test_rejects_empty_fixed_dofs():
    with pytest.raises(ValueError, match="fixed degree"):
        _optimize_topology_2d(**_case(fixed_dofs=[]))


def test_rejects_mesh_over_element_safety_limit():
    with pytest.raises(ValueError, match="safety limit"):
        _optimize_topology_2d(**_case(nx=101, ny=100))


def test_rejects_iteration_limit_over_safety_cap():
    with pytest.raises(ValueError, match="max_iterations"):
        _optimize_topology_2d(**_case(max_iterations=501))


def test_rejects_invalid_poisson_ratio():
    with pytest.raises(ValueError, match="poisson_ratio"):
        _optimize_topology_2d(**_case(poisson_ratio=0.5))


def test_rejects_invalid_filter_radius():
    with pytest.raises(ValueError, match="filter_radius_elements"):
        _optimize_topology_2d(**_case(filter_radius_elements=0))


def test_rejects_invalid_owner_identity():
    with pytest.raises(ValueError, match="owner_id"):
        _optimize_topology_2d(**_case(owner_id=" "))


def test_rejects_zero_load_vector():
    with pytest.raises(ValueError, match="non-zero"):
        _optimize_topology_2d(**_case(loads=[{"node_id": 36, "dof": "y", "value": 0.0}]))


def test_volume_fraction_is_preserved_after_optimization():
    result = _optimize_topology_2d(**_case())
    assert result["volume_fraction_achieved"] <= 0.40000001
    assert result["volume_constraint_satisfied"] is True


def test_final_compliance_is_finite_and_positive():
    result = _optimize_topology_2d(**_case())
    assert np.isfinite(result["compliance"])
    assert result["compliance"] > 0


def test_optimized_compliance_improves_over_uniform_volume_baseline():
    from src.engineering.topology_optimization import (
        _assemble_and_solve, _element_stiffness, _mesh,
        _parse_fixed_dofs, _parse_loads,
    )

    args = _case(nx=12, ny=4, max_iterations=80)
    optimized = _optimize_topology_2d(**args)

    coordinates, connectivity, _, dx, dy = _mesh(
        args["nx"], args["ny"], args["length_mm"], args["height_mm"]
    )
    force = np.zeros(2 * len(coordinates), dtype=float)
    for index, value in _parse_loads(args["loads"], len(coordinates)).items():
        force[index] = value
    fixed = _parse_fixed_dofs(args["fixed_dofs"], len(coordinates))
    ke = _element_stiffness(
        dx, dy, args["thickness_mm"],
        args["young_modulus_mpa"], args["poisson_ratio"],
    )
    uniform_density = np.full(args["nx"] * args["ny"], args["volume_fraction"])
    uniform_compliance, _ = _assemble_and_solve(
        uniform_density, connectivity, ke, force, fixed,
        args.get("penalization", 3.0), args.get("minimum_density", 0.001),
    )

    assert optimized["status"] == "converged"
    assert optimized["volume_constraint_satisfied"] is True
    assert optimized["compliance"] < uniform_compliance
    assert optimized["compliance"] <= uniform_compliance * 0.99


def test_12_by_4_cantilever_numerical_benchmark():
    nx, ny = 12, 4
    nodes_per_row = nx + 1
    fixed = [
        {"node_id": j * nodes_per_row + 1, "dof": dof}
        for j in range(ny + 1)
        for dof in ("x", "y")
    ]
    result = _optimize_topology_2d(
        nx=nx,
        ny=ny,
        length_mm=120.0,
        height_mm=40.0,
        thickness_mm=2.0,
        young_modulus_mpa=210000.0,
        poisson_ratio=0.3,
        volume_fraction=0.4,
        loads=[{"node_id": 65, "dof": "y", "value": -100.0}],
        fixed_dofs=fixed,
        owner_id="benchmark-owner",
        actor_id="benchmark-owner",
        approved=True,
        max_iterations=80,
        filter_radius_elements=1.5,
    )
    assert result["status"] == "converged"
    assert result["mesh"]["element_count"] == 48
    assert result["mesh"]["node_count"] == 65
    assert result["compliance"] > 0
    assert result["volume_fraction_achieved"] <= 0.40000001
    assert result["volume_constraint_satisfied"] is True
    assert result["approval"]["approval_token_verified"] is False
    assert result["external_solver_invoked"] is False
    assert result["geometry_export_performed"] is False
    assert result["machine_or_controller_started"] is False



def _governed_request_file(tmp_path, *, project_id=None, component_id=None):
    nx, ny = 8, 3
    nodes_per_row = nx + 1
    payload = {
        "nx": nx,
        "ny": ny,
        "length_mm": 80.0,
        "height_mm": 30.0,
        "thickness_mm": 2.0,
        "young_modulus_mpa": 210000.0,
        "poisson_ratio": 0.3,
        "volume_fraction": 0.4,
        "loads": [{"node_id": (ny + 1) * nodes_per_row, "dof": "y", "value": -100.0}],
        "fixed_dofs": [
            {"node_id": j * nodes_per_row + 1, "dof": dof}
            for j in range(ny + 1) for dof in ("x", "y")
        ],
        "max_iterations": 60,
        "filter_radius_elements": 1.5,
    }
    path = tmp_path / "topology-request.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    record = register_import(
        path, source="test:topology_request", owner_id="owner-1",
        workspace_id="engineering", actor_id="owner-1",
        classification="confidential",
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": ["owner-1"]},
        project_id=project_id, component_id=component_id,
    )
    return path, record


def test_governed_topology_requires_and_consumes_one_use_approval(tmp_path, monkeypatch):
    from src.engineering.topology_optimization import (
        build_topology_optimization_identity, run_governed_topology_optimization,
    )

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX_DIR", str(tmp_path / "sandbox"))
    path, record = _governed_request_file(
        tmp_path, project_id="project-1", component_id="component-1",
    )
    identity = build_topology_optimization_identity(
        record["data_id"], owner_id="owner-1",
        workspace_id="engineering", actor_id="owner-1",
    )
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="topology_optimization_2d",
        owner_id="owner-1", workspace_id="engineering",
        actor_id="owner-1", approved=True, execution_identity=identity,
    )
    result = run_governed_topology_optimization(
        record["data_id"], approval["approval_id"],
        owner_id="owner-1", workspace_id="engineering", actor_id="owner-1",
    )
    assert result["approval"]["approval_token_verified"] is True
    assert result["approval"]["approval_id"] == approval["approval_id"]
    artifact = result["result_artifact"]
    from src.data_governance import get_record, sha256_file
    artifact_record = get_record(artifact["data_id"])
    assert artifact_record is not None
    assert artifact_record["owner_id"] == "owner-1"
    assert artifact_record["workspace_id"] == "engineering"
    assert artifact_record["classification"] == record["classification"] == "confidential"
    assert artifact_record["project_id"] == "project-1"
    assert artifact_record["component_id"] == "component-1"
    assert artifact_record["permissions"] == {
        "read": ["owner-1"], "write": ["owner-1"],
    }
    assert artifact_record["source"] == "engineering_generated:topology_optimization_result"
    assert sha256_file(artifact_record["file_path"]) == artifact["sha256"]
    assert artifact_record["sha256"] == artifact["sha256"]
    with open(artifact_record["file_path"], encoding="utf-8") as handle:
        saved_result = json.load(handle)
    assert saved_result["method"] == "SIMP"
    assert saved_result["analysis_type"] == "2D_plane_stress"
    assert saved_result["approval"]["approval_id"] == approval["approval_id"]
    assert result["external_solver_invoked"] is False
    assert result["geometry_export_performed"] is False
    assert result["machine_or_controller_started"] is False
    with pytest.raises(PermissionError, match="already consumed"):
        run_governed_topology_optimization(
            record["data_id"], approval["approval_id"],
            owner_id="owner-1", workspace_id="engineering", actor_id="owner-1",
        )


def test_governed_topology_rejects_request_tampering_after_approval(tmp_path, monkeypatch):
    from src.engineering.topology_optimization import (
        build_topology_optimization_identity, run_governed_topology_optimization,
    )

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    path, record = _governed_request_file(tmp_path)
    identity = build_topology_optimization_identity(
        record["data_id"], owner_id="owner-1",
        workspace_id="engineering", actor_id="owner-1",
    )
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="topology_optimization_2d",
        owner_id="owner-1", workspace_id="engineering",
        actor_id="owner-1", approved=True, execution_identity=identity,
    )
    path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        run_governed_topology_optimization(
            record["data_id"], approval["approval_id"],
            owner_id="owner-1", workspace_id="engineering", actor_id="owner-1",
        )


def test_governed_topology_rejects_caller_identity_fields_in_request(tmp_path, monkeypatch):
    from src.engineering.topology_optimization import (
        build_topology_optimization_identity, run_governed_topology_optimization,
    )

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    path, record = _governed_request_file(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["approved"] = True
    path.write_text(json.dumps(payload), encoding="utf-8")
    # Register the exact modified artifact as the governed request.
    record = register_import(
        path, source="test:topology_request", owner_id="owner-1",
        workspace_id="engineering", actor_id="owner-1",
        classification="confidential",
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": ["owner-1"], "delete": []},
    )
    identity = build_topology_optimization_identity(
        record["data_id"], owner_id="owner-1",
        workspace_id="engineering", actor_id="owner-1",
    )
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="topology_optimization_2d",
        owner_id="owner-1", workspace_id="engineering",
        actor_id="owner-1", approved=True, execution_identity=identity,
    )
    with pytest.raises(ValueError, match="identity or approval"):
        run_governed_topology_optimization(
            record["data_id"], approval["approval_id"],
            owner_id="owner-1", workspace_id="engineering", actor_id="owner-1",
        )



def test_topology_api_approval_and_execution_endpoints(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering.topology_routes import (
        TopologyOptimizationApprovalRequest, TopologyOptimizationExecuteRequest,
        engineering_approve_topology_optimization, engineering_run_topology_optimization,
    )

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    _, record = _governed_request_file(tmp_path)
    approval_response = engineering_approve_topology_optimization(
        TopologyOptimizationApprovalRequest(
            request_data_id=record["data_id"], workspace_id="engineering", approved=True,
        ),
        user_id="owner-1",
    )
    assert approval_response["ok"] is True
    assert approval_response["execution_performed"] is False
    assert approval_response["machine_started"] is False
    execution_response = engineering_run_topology_optimization(
        TopologyOptimizationExecuteRequest(
            request_data_id=record["data_id"], workspace_id="engineering",
            approval_id=approval_response["approval"]["approval_id"],
        ),
        user_id="owner-1",
    )
    assert execution_response["ok"] is True
    assert execution_response["result"]["approval"]["approval_token_verified"] is True
    assert execution_response["machine_started"] is False


def test_topology_api_rejects_unauthenticated_approval(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering.topology_routes import (
        TopologyOptimizationApprovalRequest, engineering_approve_topology_optimization,
    )

    with pytest.raises(HTTPException) as exc:
        engineering_approve_topology_optimization(
            TopologyOptimizationApprovalRequest(
                request_data_id="unknown", workspace_id="engineering", approved=True,
            ),
            user_id="anonymous",
        )
    assert exc.value.status_code == 401


def test_topology_api_requires_explicit_approval(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering.topology_routes import (
        TopologyOptimizationApprovalRequest, engineering_approve_topology_optimization,
    )

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    _, record = _governed_request_file(tmp_path)
    with pytest.raises(HTTPException) as exc:
        engineering_approve_topology_optimization(
            TopologyOptimizationApprovalRequest(
                request_data_id=record["data_id"], workspace_id="engineering", approved=False,
            ),
            user_id="owner-1",
        )
    assert exc.value.status_code == 403



def test_topology_router_exposes_expected_paths():
    from src.engineering.topology_routes import router

    paths = {route.path for route in router.routes}
    assert "/topology/approve" in paths
    assert "/topology/optimize" in paths


def test_topology_http_api_approval_and_execution_lifecycle(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.auth_dependency import get_user_id
    from src.engineering.topology_routes import router as topology_router

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX_DIR", str(tmp_path / "sandbox"))
    _, record = _governed_request_file(tmp_path)

    app = FastAPI()
    app.include_router(topology_router, prefix="/engineering")
    app.dependency_overrides[get_user_id] = lambda: "owner-1"

    with TestClient(app) as client:
        approval_response = client.post(
            "/engineering/topology/approve",
            json={
                "request_data_id": record["data_id"],
                "workspace_id": "engineering",
                "approved": True,
            },
        )
        assert approval_response.status_code == 200, approval_response.text
        approval_body = approval_response.json()
        assert approval_body["ok"] is True
        assert approval_body["execution_performed"] is False
        assert approval_body["machine_started"] is False

        execution_response = client.post(
            "/engineering/topology/optimize",
            json={
                "request_data_id": record["data_id"],
                "workspace_id": "engineering",
                "approval_id": approval_body["approval"]["approval_id"],
            },
        )
        assert execution_response.status_code == 200, execution_response.text
        execution_body = execution_response.json()
        assert execution_body["ok"] is True
        assert execution_body["result"]["approval"]["approval_token_verified"] is True
        assert execution_body["execution_performed"] is True
        assert execution_body["external_solver_invoked"] is False
        assert execution_body["geometry_export_performed"] is False
        assert execution_body["machine_started"] is False


def test_topology_http_api_rejects_missing_bearer_authentication():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.engineering.topology_routes import router as topology_router

    app = FastAPI()
    app.include_router(topology_router, prefix="/engineering")

    with TestClient(app) as client:
        response = client.post(
            "/engineering/topology/approve",
            json={
                "request_data_id": "not-used",
                "workspace_id": "engineering",
                "approved": True,
            },
        )
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"

def test_spatial_sensitivity_filter_matches_dense_reference():
    from src.engineering.topology_optimization import _build_filter

    centroids = np.asarray([
        [0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [2.0, 2.0],
    ])
    radius = 1.5
    actual = _build_filter(centroids, radius).toarray()
    delta = centroids[:, None, :] - centroids[None, :, :]
    distances = np.linalg.norm(delta, axis=2)
    expected = np.maximum(radius - distances, 0.0)
    np.testing.assert_allclose(actual, expected, rtol=0.0, atol=1e-12)
    np.testing.assert_allclose(actual, actual.T, rtol=0.0, atol=1e-12)
    assert np.all(np.diag(actual) > 0.0)


def test_spatial_sensitivity_filter_enforces_neighbor_entry_limit(monkeypatch):
    import src.engineering.topology_optimization as topology

    monkeypatch.setattr(topology, "_MAX_FILTER_NEIGHBORS", 4)
    centroids = np.asarray([[0.0, 0.0], [0.1, 0.0], [0.2, 0.0]])
    with pytest.raises(ValueError, match="neighbor-entry safety limit"):
        topology._build_filter(centroids, radius=1.0)


def test_spatial_sensitivity_filter_rejects_non_finite_centroids():
    from src.engineering.topology_optimization import _build_filter

    with pytest.raises(ValueError, match="centroids must be finite"):
        _build_filter(np.asarray([[0.0, 0.0], [float("nan"), 1.0]]), radius=1.0)

