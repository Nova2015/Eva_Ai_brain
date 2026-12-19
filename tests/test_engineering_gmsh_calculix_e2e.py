"""Real Docker E2E: governed STEP -> Gmsh -> governed mesh -> CalculiX -> results."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from src.data_governance import get_record, register_import, set_permissions
from src.engineering import (
    calculix_execution,
    calculix_mesh_converter,
    execution_policy,
    gmsh_adapter,
    materials,
    tool_registry,
)


@pytest.mark.skipif(
    not os.getenv("EVA_GMSH_E2E_IMAGE") or not os.getenv("EVA_CALCULIX_E2E_IMAGE"),
    reason="Real Gmsh and CalculiX images are built only by the dedicated GitHub Actions job",
)
def test_real_governed_step_to_gmsh_to_calculix_end_to_end(tmp_path, monkeypatch):
    gmsh_image = os.environ["EVA_GMSH_E2E_IMAGE"]
    calculix_image = os.environ["EVA_CALCULIX_E2E_IMAGE"]
    assert execution_policy._IMAGE_ID.fullmatch(gmsh_image)
    assert execution_policy._IMAGE_ID.fullmatch(calculix_image)

    docker_path = shutil.which("docker")
    assert docker_path, "Docker CLI must be available for the real engineering E2E test"
    docker_path = os.path.realpath(docker_path)

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX_DIR", str(tmp_path / "gmsh-sandbox"))
    monkeypatch.setenv("EVA_CALCULIX_SANDBOX_DIR", str(tmp_path / "calculix-sandbox"))

    tool_registry.list_tools()
    tool_registry.validate_tool_installation(
        "docker", executable_path=docker_path, actor_id="owner-e2e",
        version="GitHub Actions Docker Engine",
    )
    tool_registry.set_tool_enabled(
        "docker", enabled=True, actor_id="owner-e2e", approved=True,
    )

    step_path = (
        Path(__file__).resolve().parents[1]
        / "software_automation_tests" / "EVA_Block_100x60x10.step"
    )
    assert step_path.is_file(), "Governed STEP E2E fixture is missing"
    source = register_import(
        step_path, source="e2e:step-to-calculix",
        owner_id="owner-e2e", workspace_id="cad-e2e", actor_id="owner-e2e",
        classification="restricted", project_id="e2e-project",
        component_id="e2e-block",
    )
    # Imported governed files default to read/write only. This isolated E2E
    # fixture explicitly grants its owner execute permission for Gmsh input.
    set_permissions(
        source["data_id"],
        {
            "read": ["owner-e2e"],
            "write": ["owner-e2e"],
            "execute": ["owner-e2e"],
            "delete": [],
        },
        actor_id="owner-e2e",
    )

    script = gmsh_adapter.build_gmsh_mesh_script(
        data_id=source["data_id"], owner_id="owner-e2e",
        workspace_id="cad-e2e", actor_id="owner-e2e",
        mesh_size_min_mm=5.0, mesh_size_max_mm=10.0,
        algorithm_3d=10, element_order=1, approved=True,
    )
    gmsh_staged = execution_policy.stage_gmsh_job(
        script["script_data_id"], source["data_id"],
        owner_id="owner-e2e", workspace_id="cad-e2e",
        actor_id="owner-e2e",
    )
    gmsh_identity = execution_policy.build_gmsh_execution_identity(
        gmsh_staged, gmsh_image,
    )
    gmsh_approval = execution_policy.approve_execution(
        script["script_data_id"], tool_id="gmsh",
        owner_id="owner-e2e", workspace_id="cad-e2e",
        actor_id="owner-e2e", approved=True,
        execution_identity=gmsh_identity,
    )
    gmsh_result = execution_policy.run_gmsh_job(
        gmsh_staged, image_digest=gmsh_image,
        approval_id=gmsh_approval["approval_id"],
        script_data_id=script["script_data_id"],
        owner_id="owner-e2e", workspace_id="cad-e2e",
        actor_id="owner-e2e", timeout_seconds=240,
    )

    assert gmsh_result["status"] == "completed"
    assert gmsh_result["mesh_generation_performed"] is True
    mesh = gmsh_result["mesh"]
    mesh_record = get_record(mesh["data_id"])
    assert mesh_record["sha256"] == mesh["sha256"]
    assert mesh_record["classification"] == "restricted"
    assert mesh_record["project_id"] == "e2e-project"
    assert mesh_record["component_id"] == "e2e-block"
    assert Path(mesh["path"]).is_file()
    assert (Path(gmsh_staged["output_directory"]).stat().st_mode & 0o777) == 0o700

    parsed = calculix_mesh_converter.parse_gmsh_msh22_ascii(mesh["path"])
    assert parsed["element_type"] == "C3D4"
    assert parsed["elements"]
    min_x = min(node["x"] for node in parsed["nodes"])
    max_x = max(node["x"] for node in parsed["nodes"])
    tolerance = max(1e-7, abs(max_x - min_x) * 1e-8)
    fixed_nodes = [
        node for node in parsed["nodes"]
        if abs(node["x"] - min_x) <= tolerance
    ]
    loaded_node = max(parsed["nodes"], key=lambda node: node["x"])
    assert len(fixed_nodes) >= 3, "STEP fixture must produce a constrained support face"

    material = materials.register_material(
        name="EVA E2E Structural Steel", family="metal",
        grade="E2E-S355", source_reference="local://e2e-fixture/material",
        properties={
            "elastic_modulus": {"value": 210, "unit": "GPa"},
            "poisson_ratio": {"value": 0.3, "unit": "-"},
        },
        owner_id="owner-e2e", workspace_id="cad-e2e",
        actor_id="owner-e2e", reviewer_id="reviewer-e2e",
    )
    approved_material = materials.approve_material(
        material["material_id"], owner_id="owner-e2e",
        workspace_id="cad-e2e", actor_id="reviewer-e2e", approved=True,
    )
    deck = calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(
        mesh_data_id=mesh["data_id"], model_name="EVA_GMSH_E2E",
        material_id=approved_material["material_id"],
        owner_id="owner-e2e", workspace_id="cad-e2e", actor_id="owner-e2e",
        boundary_conditions=[
            {"node_id": node["id"], "dof_start": 1, "dof_end": 3, "value": 0}
            for node in fixed_nodes
        ],
        concentrated_loads=[
            {"node_id": loaded_node["id"], "dof": 2, "value": -100}
        ],
        unit_system="mm", approved=True,
    )
    deck_record = get_record(deck["deck_data_id"])
    assert deck_record["classification"] == "restricted"
    assert deck_record["project_id"] == "e2e-project"
    assert deck_record["component_id"] == "e2e-block"
    assert deck["solver_execution_performed"] is False

    # Deck preparation grants read/write only. Execute permission requires
    # its own owner-approved, one-use grant before solver staging is allowed.
    with pytest.raises(PermissionError, match="Execute permission"):
        calculix_execution.stage_calculix_job(
            deck["deck_data_id"], owner_id="owner-e2e",
            workspace_id="cad-e2e", actor_id="owner-e2e",
        )
    permission_approval = calculix_execution.approve_calculix_execution_permission(
        deck["deck_data_id"], owner_id="owner-e2e", workspace_id="cad-e2e",
        actor_id="owner-e2e", approved=True,
    )
    permission_grant = calculix_execution.grant_approved_calculix_execution_permission(
        permission_approval["approval_id"], deck["deck_data_id"],
        owner_id="owner-e2e", workspace_id="cad-e2e", actor_id="owner-e2e",
    )
    assert permission_grant["solver_execution_performed"] is False

    calculix_staged = calculix_execution.stage_calculix_job(
        deck["deck_data_id"], owner_id="owner-e2e",
        workspace_id="cad-e2e", actor_id="owner-e2e",
    )
    calculix_identity = calculix_execution.build_calculix_execution_identity(
        calculix_staged, calculix_image,
    )
    calculix_approval = execution_policy.approve_execution(
        deck["deck_data_id"], tool_id="calculix",
        owner_id="owner-e2e", workspace_id="cad-e2e",
        actor_id="owner-e2e", approved=True,
        execution_identity=calculix_identity,
    )
    solver_result = calculix_execution.run_calculix_job(
        calculix_staged, image_digest=calculix_image,
        approval_id=calculix_approval["approval_id"],
        deck_data_id=deck["deck_data_id"],
        owner_id="owner-e2e", workspace_id="cad-e2e",
        actor_id="owner-e2e", timeout_seconds=240,
    )

    assert solver_result["status"] == "completed"
    assert solver_result["solver_execution_performed"] is True
    assert solver_result["machine_started"] is False
    assert solver_result["outputs"]["completion_marker"] == "Job finished"

    # Verify real solver result summaries, not only artifact presence.
    result_summary = solver_result["outputs"]["result_summary"]
    displacement = result_summary["displacement"]
    assert displacement["status"] == "parsed"
    assert displacement["node_count"] > 0
    assert displacement["maximum_displacement_magnitude"] > 0
    assert displacement["unit"] == "consistent_with_input_deck"

    stress = result_summary["stress"]
    assert stress["status"] == "parsed"
    assert stress["node_count"] > 0
    assert stress["maximum_von_mises_stress"] > 0
    assert stress["stress_basis"] == "averaged_nodal"
    assert stress["unit"] == "consistent_with_input_deck"

    force_balance = result_summary["force_balance"]
    assert force_balance["status"] == "balanced"
    assert force_balance["node_count"] > 0
    assert force_balance["relative_residual"] <= force_balance["relative_tolerance"]
    assert force_balance["force_semantics"] == (
        "RF_external_forces_reactions_plus_applied_nodal_loads"
    )
    assert result_summary["engineering_result_validation"] == "screening_not_certified"
    assert {Path(item["name"]).suffix for item in solver_result["outputs"]["artifacts"]} >= {
        ".dat", ".frd", ".sta", ".log",
    }
    assert all(item["classification"] == "restricted"
               for item in solver_result["outputs"]["artifacts"])
    assert all(get_record(item["data_id"])["sha256"] == item["sha256"]
               for item in solver_result["outputs"]["artifacts"])
    assert (Path(calculix_staged["output_directory"]).stat().st_mode & 0o777) == 0o700

    for staged in (gmsh_staged, calculix_staged):
        cid_file = Path(staged["job_directory"]) / "container.cid"
        assert cid_file.is_file()
        container_id = cid_file.read_text(encoding="ascii").strip()
        inspect = subprocess.run(
            [docker_path, "inspect", container_id],
            shell=False, check=False, capture_output=True, text=True, timeout=15,
        )
        assert inspect.returncode != 0, "E2E containers must be removed after execution"
