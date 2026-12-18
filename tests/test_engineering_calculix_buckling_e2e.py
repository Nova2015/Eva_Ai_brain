"""Opt-in governed Docker E2E for a column buckling analytical benchmark.

The model is a fixed-free square steel column under a centered compressive
preload. The first positive eigenvalue scales that preload to the predicted
Euler critical load. This is a broad verification comparison, not certification.
"""
from __future__ import annotations

import math
import os
import shutil
from pathlib import Path

import pytest

from src.engineering import (
    calculix_buckling_adapter,
    calculix_execution,
    execution_policy,
    materials,
    tool_registry,
)


def _structured_hex_column(*, length: float, side: float, nz: int, nx: int = 2, ny: int = 2):
    """Return a positive-orientation structured C3D8 column mesh and end sets."""
    nodes = []
    node_ids = {}
    next_id = 1
    for k in range(nz + 1):
        for j in range(ny + 1):
            for i in range(nx + 1):
                node_ids[(i, j, k)] = next_id
                nodes.append({
                    "id": next_id,
                    "x": side * i / nx,
                    "y": side * j / ny,
                    "z": length * k / nz,
                })
                next_id += 1

    elements = []
    element_id = 1
    for k in range(nz):
        for j in range(ny):
            for i in range(nx):
                corners = (
                    (i, j, k), (i + 1, j, k),
                    (i + 1, j + 1, k), (i, j + 1, k),
                    (i, j, k + 1), (i + 1, j, k + 1),
                    (i + 1, j + 1, k + 1), (i, j + 1, k + 1),
                )
                elements.append({
                    "id": element_id,
                    "nodes": [node_ids[key] for key in corners],
                })
                element_id += 1

    fixed = [
        nid for (i, j, k), nid in node_ids.items() if k == 0
    ]
    loaded = [
        nid for (i, j, k), nid in node_ids.items() if k == nz
    ]
    return nodes, elements, fixed, loaded


@pytest.mark.skipif(
    not os.getenv("EVA_CALCULIX_E2E_IMAGE"),
    reason="Pinned CalculiX image is required for the real buckling Docker E2E",
)
def test_real_governed_calculix_column_buckling_matches_euler_reference(
    tmp_path, monkeypatch,
):
    image = os.environ["EVA_CALCULIX_E2E_IMAGE"]
    assert execution_policy._IMAGE_ID.fullmatch(image)
    docker_path = shutil.which("docker")
    assert docker_path, "Docker CLI must be available for the real buckling E2E"
    docker_path = os.path.realpath(docker_path)

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    monkeypatch.setenv("EVA_CALCULIX_SANDBOX_DIR", str(tmp_path / "calculix-sandbox"))

    owner, workspace = "buckling-e2e-owner", "buckling-e2e-workspace"
    tool_registry.list_tools()
    tool_registry.validate_tool_installation(
        "docker", executable_path=docker_path, actor_id=owner,
        version="Docker Engine for governed CalculiX buckling E2E",
    )
    tool_registry.set_tool_enabled("docker", enabled=True, actor_id=owner, approved=True)

    length_mm = 100.0
    side_mm = 10.0
    elastic_modulus_mpa = 210000.0
    preload_n = 1000.0
    material = materials.register_material(
        name="EVA Buckling E2E Steel", family="metal",
        grade="E2E-EULER-COLUMN-STEEL",
        source_reference="local://e2e-fixture/euler-column-steel",
        properties={
            "elastic_modulus": {"value": elastic_modulus_mpa, "unit": "MPa"},
            "poisson_ratio": {"value": 0.3, "unit": "-"},
        },
        owner_id=owner, workspace_id=workspace, actor_id=owner,
        reviewer_id="buckling-e2e-reviewer",
    )
    approved_material = materials.approve_material(
        material["material_id"], owner_id=owner, workspace_id=workspace,
        actor_id="buckling-e2e-reviewer", approved=True,
    )

    nodes, elements, fixed_nodes, loaded_nodes = _structured_hex_column(
        length=length_mm, side=side_mm, nz=20,
    )
    deck = calculix_buckling_adapter.build_calculix_buckling_deck(
        model_name="EVA_EULER_FIXED_FREE_COLUMN_E2E",
        nodes=nodes,
        elements=elements,
        element_type="C3D8",
        material_id=approved_material["material_id"],
        owner_id=owner, workspace_id=workspace, actor_id=owner,
        boundary_conditions=[
            {"node_id": nid, "dof_start": 1, "dof_end": 3, "value": 0}
            for nid in fixed_nodes
        ],
        concentrated_loads=[
            {"node_id": nid, "dof": 3, "value": -preload_n / len(loaded_nodes)}
            for nid in loaded_nodes
        ],
        requested_factors=6,
        approved=True,
        accuracy=0.001,
        max_iterations=2000,
        project_id="buckling-e2e-project",
        component_id="fixed-free-column",
    )
    permission = calculix_execution.approve_calculix_execution_permission(
        deck["deck_data_id"], owner_id=owner, workspace_id=workspace,
        actor_id=owner, approved=True,
    )
    calculix_execution.grant_approved_calculix_execution_permission(
        permission["approval_id"], deck["deck_data_id"],
        owner_id=owner, workspace_id=workspace, actor_id=owner,
    )
    staged = calculix_execution.stage_calculix_job(
        deck["deck_data_id"], owner_id=owner, workspace_id=workspace, actor_id=owner,
    )
    assert staged["analysis_type"] == "linear_buckling"
    assert staged["requested_factors"] == 6
    identity = calculix_execution.build_calculix_execution_identity(staged, image)
    approval = execution_policy.approve_execution(
        deck["deck_data_id"], tool_id="calculix", owner_id=owner,
        workspace_id=workspace, actor_id=owner, approved=True,
        execution_identity=identity,
    )
    result = calculix_execution.run_calculix_job(
        staged, image_digest=image, approval_id=approval["approval_id"],
        deck_data_id=deck["deck_data_id"], owner_id=owner,
        workspace_id=workspace, actor_id=owner, timeout_seconds=300,
    )

    assert result["status"] == "completed"
    assert result["solver_execution_performed"] is True
    factors = result["outputs"]["result_summary"]["buckling_factors"]
    assert factors["status"] == "parsed"
    assert factors["requested_factor_count_satisfied"] is True
    assert factors["mode_count"] == 6
    positive = [
        mode["buckling_factor"] for mode in factors["modes"]
        if mode["buckling_factor"] > 0
    ]
    assert positive, f"No positive buckling factor returned: {factors['modes']}"
    first_positive_factor = min(positive)
    fea_critical_load_n = first_positive_factor * preload_n

    # Fixed-free Euler column: effective-length factor K=2.
    area_moment_mm4 = side_mm * side_mm**3 / 12.0
    euler_critical_load_n = (
        math.pi**2 * elastic_modulus_mpa * area_moment_mm4
        / (4.0 * length_mm**2)
    )
    relative_error = abs(fea_critical_load_n - euler_critical_load_n) / euler_critical_load_n
    assert math.isfinite(relative_error)
    assert relative_error <= 0.40, (
        f"CalculiX critical load {fea_critical_load_n:.6g} N differs from "
        f"fixed-free Euler reference {euler_critical_load_n:.6g} N "
        f"by {relative_error:.1%} (limit 40%)"
    )
    assert result["outputs"]["result_summary"]["engineering_result_validation"] == "screening_not_certified"

    validation = result["outputs"]["result_summary"]["buckling_validation"]
    assert validation["status"] == "validated_screening"
    assert validation["lowest_positive_factor"] > 0
    assert validation["engineering_result_validation"] == "screening_not_certified"
    assert ".frd" in {
        Path(item["name"]).suffix
        for item in result["outputs"]["artifacts"]
    }
