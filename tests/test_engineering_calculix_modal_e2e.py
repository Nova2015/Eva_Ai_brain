"""Real, opt-in Docker E2E for governed CalculiX modal frequency and mode shapes."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from src.engineering import (
    calculix_execution, calculix_modal_adapter, calculix_modal_analysis, execution_policy,
    materials, tool_registry,
)


@pytest.mark.skipif(
    not os.getenv("EVA_CALCULIX_E2E_IMAGE"),
    reason="Pinned CalculiX image is required for the real modal Docker E2E",
)
def test_real_governed_calculix_modal_frequency_and_mode_shapes(tmp_path, monkeypatch):
    image = os.environ["EVA_CALCULIX_E2E_IMAGE"]
    assert execution_policy._IMAGE_ID.fullmatch(image)
    docker_path = shutil.which("docker")
    assert docker_path, "Docker CLI must be available for the real modal E2E"
    docker_path = os.path.realpath(docker_path)

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    monkeypatch.setenv("EVA_CALCULIX_SANDBOX_DIR", str(tmp_path / "calculix-sandbox"))

    owner, workspace = "modal-e2e-owner", "modal-e2e-workspace"
    tool_registry.list_tools()
    tool_registry.validate_tool_installation(
        "docker", executable_path=docker_path, actor_id=owner,
        version="Docker Engine for governed CalculiX modal E2E",
    )
    tool_registry.set_tool_enabled("docker", enabled=True, actor_id=owner, approved=True)

    material = materials.register_material(
        name="EVA Modal E2E Steel", family="metal", grade="MODAL-E2E-STEEL",
        source_reference="local://e2e-fixture/modal-steel",
        properties={
            "elastic_modulus": {"value": 210000, "unit": "MPa"},
            "poisson_ratio": {"value": 0.3, "unit": "-"},
            "density": {"value": 7850, "unit": "kg/m3"},
        },
        owner_id=owner, workspace_id=workspace, actor_id=owner,
        reviewer_id="modal-e2e-reviewer",
    )
    approved_material = materials.approve_material(
        material["material_id"], owner_id=owner, workspace_id=workspace,
        actor_id="modal-e2e-reviewer", approved=True,
    )

    # One HEX8 cantilever block: four nodes on x=0 are fully constrained;
    # the free face retains twelve translational degrees of freedom.
    nodes = [
        {"id": 1, "x": 0, "y": 0, "z": 0},
        {"id": 2, "x": 10, "y": 0, "z": 0},
        {"id": 3, "x": 10, "y": 10, "z": 0},
        {"id": 4, "x": 0, "y": 10, "z": 0},
        {"id": 5, "x": 0, "y": 0, "z": 10},
        {"id": 6, "x": 10, "y": 0, "z": 10},
        {"id": 7, "x": 10, "y": 10, "z": 10},
        {"id": 8, "x": 0, "y": 10, "z": 10},
    ]
    deck = calculix_modal_adapter.build_calculix_modal_deck(
        model_name="EVA_MODAL_CANTILEVER_E2E",
        nodes=nodes,
        elements=[{"id": 1, "nodes": [1, 2, 3, 4, 5, 6, 7, 8]}],
        element_type="C3D8",
        material_id=approved_material["material_id"],
        owner_id=owner, workspace_id=workspace, actor_id=owner,
        boundary_conditions=[
            {"node_id": node_id, "dof_start": 1, "dof_end": 3, "value": 0}
            for node_id in (1, 4, 5, 8)
        ],
        requested_modes=6, approved=True,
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
    assert staged["analysis_type"] == "modal_frequency"
    identity = calculix_execution.build_calculix_execution_identity(staged, image)
    approval = execution_policy.approve_execution(
        deck["deck_data_id"], tool_id="calculix", owner_id=owner,
        workspace_id=workspace, actor_id=owner, approved=True,
        execution_identity=identity,
    )
    result = calculix_execution.run_calculix_job(
        staged, image_digest=image, approval_id=approval["approval_id"],
        deck_data_id=deck["deck_data_id"], owner_id=owner,
        workspace_id=workspace, actor_id=owner, timeout_seconds=240,
    )

    assert result["status"] == "completed"
    assert result["solver_execution_performed"] is True
    summary = result["outputs"]["result_summary"]
    frequencies = summary["frequencies"]
    shapes = summary["mode_shapes"]
    assert frequencies["status"] == "parsed"
    assert frequencies["mode_count"] >= 1
    assert frequencies["requested_mode_count"] == 6
    assert frequencies["requested_mode_count_satisfied"] is True
    assert all(mode["frequency_cycles_per_time"] > 0 for mode in frequencies["modes"])
    assert all(mode["mode_stability"] == "real_positive_or_zero" for mode in frequencies["modes"])
    assert shapes["status"] == "parsed"
    assert shapes["mode_count"] == frequencies["mode_count"]
    assert all(mode["node_count"] == len(nodes) for mode in shapes["modes"])
    assert summary["engineering_result_validation"] == "parsed_not_certified"\n    validation = calculix_modal_analysis.validate_calculix_modal_results(\n        frequencies, shapes, expected_rigid_body_modes=0, expected_node_count=len(nodes),\n    )\n    assert validation["status"] == "validated_screening", validation["issues"]\n    assert validation["rigid_body_mode_count"] == 0
    assert ".eig" in {Path(item["name"]).suffix for item in result["outputs"]["artifacts"]}
