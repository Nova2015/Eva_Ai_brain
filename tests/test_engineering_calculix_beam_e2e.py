"""Real Docker E2E comparing a governed CalculiX cantilever with beam theory."""
from __future__ import annotations

import math
import os
import shutil
from pathlib import Path

import pytest

from src.data_governance import register_import, set_permissions
from src.engineering import (
    calculix_beam_benchmark,
    calculix_execution,
    calculix_mesh_converter,
    execution_policy,
    materials,
    tool_registry,
)


def _structured_cantilever_hex_msh(
    path: Path, *, length: float, depth: float, width: float,
    nx: int = 30, ny: int = 4, nz: int = 2,
) -> dict[str, object]:
    """Write a structured first-order hexahedral cantilever mesh in MSH 2.2."""
    nodes: list[tuple[int, float, float, float]] = []
    node_ids: dict[tuple[int, int, int], int] = {}
    next_id = 1
    for i in range(nx + 1):
        for j in range(ny + 1):
            for k in range(nz + 1):
                node_ids[(i, j, k)] = next_id
                nodes.append((
                    next_id,
                    length * i / nx,
                    -depth / 2.0 + depth * j / ny,
                    -width / 2.0 + width * k / nz,
                ))
                next_id += 1

    elements: list[tuple[int, tuple[int, ...]]] = []
    element_id = 1
    for i in range(nx):
        for j in range(ny):
            for k in range(nz):
                # Gmsh HEX8 order: four lower-z corners, then upper-z corners.
                corners = (
                    (i, j, k), (i + 1, j, k),
                    (i + 1, j + 1, k), (i, j + 1, k),
                    (i, j, k + 1), (i + 1, j, k + 1),
                    (i + 1, j + 1, k + 1), (i, j + 1, k + 1),
                )
                elements.append((element_id, tuple(node_ids[key] for key in corners)))
                element_id += 1

    lines = [
        "$MeshFormat", "2.2 0 8", "$EndMeshFormat",
        "$Nodes", str(len(nodes)),
    ]
    lines.extend(f"{nid} {x:.12g} {y:.12g} {z:.12g}" for nid, x, y, z in nodes)
    lines.extend(["$EndNodes", "$Elements", str(len(elements))])
    lines.extend(
        f"{eid} 5 2 0 0 " + " ".join(str(nid) for nid in conn)
        for eid, conn in elements
    )
    lines.extend(["$EndElements", ""])
    path.write_text("\n".join(lines), encoding="ascii")

    fixed = [nid for (i, _j, _k), nid in node_ids.items() if i == 0]
    loaded = []
    for (i, j, k), nid in node_ids.items():
        if i != nx:
            continue
        wy = 0.5 if j in {0, ny} else 1.0
        wz = 0.5 if k in {0, nz} else 1.0
        loaded.append((nid, wy * wz))
    total_weight = sum(weight for _nid, weight in loaded)
    return {
        "fixed_node_ids": fixed,
        "loaded_nodes": [(nid, weight / total_weight) for nid, weight in loaded],
        "node_count": len(nodes),
        "element_count": len(elements),
    }


@pytest.mark.skipif(
    not os.getenv("EVA_CALCULIX_E2E_IMAGE"),
    reason="Pinned CalculiX image is supplied by the dedicated Docker E2E job",
)
def test_real_calculix_cantilever_tip_deflection_matches_beam_theory(
    tmp_path, monkeypatch,
):
    image = os.environ["EVA_CALCULIX_E2E_IMAGE"]
    assert execution_policy._IMAGE_ID.fullmatch(image)
    docker_path = shutil.which("docker")
    assert docker_path, "Docker CLI must be available for the real engineering E2E test"
    docker_path = os.path.realpath(docker_path)

    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    monkeypatch.setenv("EVA_CALCULIX_SANDBOX_DIR", str(tmp_path / "calculix-sandbox"))

    tool_registry.list_tools()
    tool_registry.validate_tool_installation(
        "docker", executable_path=docker_path, actor_id="beam-owner",
        version="Docker Engine for analytical beam E2E",
    )
    tool_registry.set_tool_enabled(
        "docker", enabled=True, actor_id="beam-owner", approved=True,
    )

    # A slender 300 x 10 x 20 mm steel cantilever; load is distributed over
    # the complete free-end face to avoid a single-node load singularity.
    length_mm, width_mm, depth_mm = 300.0, 10.0, 20.0
    load_n, elastic_modulus_mpa = 100.0, 210000.0
    mesh_path = tmp_path / "cantilever.msh"
    mesh_info = _structured_cantilever_hex_msh(
        mesh_path, length=length_mm, depth=depth_mm, width=width_mm,
    )
    mesh_record = register_import(
        mesh_path, source="e2e:structured-cantilever-mesh",
        owner_id="beam-owner", workspace_id="beam-e2e", actor_id="beam-owner",
        classification="restricted", project_id="beam-project",
        component_id="cantilever-beam",
    )
    set_permissions(
        mesh_record["data_id"],
        permissions={
            "read": ["beam-owner"], "write": ["beam-owner"],
            "execute": ["beam-owner"], "delete": [],
        },
        actor_id="beam-owner",
    )

    material = materials.register_material(
        name="EVA Cantilever Benchmark Steel", family="metal",
        grade="E2E-ANALYTICAL-BENCHMARK",
        source_reference="local://e2e-fixture/cantilever-steel",
        properties={
            "elastic_modulus": {"value": elastic_modulus_mpa, "unit": "MPa"},
            "poisson_ratio": {"value": 0.3, "unit": "-"},
        },
        owner_id="beam-owner", workspace_id="beam-e2e",
        actor_id="beam-owner", reviewer_id="beam-reviewer",
    )
    approved_material = materials.approve_material(
        material["material_id"], owner_id="beam-owner",
        workspace_id="beam-e2e", actor_id="beam-reviewer", approved=True,
    )

    parsed_mesh = calculix_mesh_converter.parse_gmsh_msh22_ascii(mesh_path)
    assert parsed_mesh["element_type"] == "C3D8"
    assert parsed_mesh["node_count"] == mesh_info["node_count"]
    assert parsed_mesh["element_count"] == mesh_info["element_count"]

    deck = calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(
        mesh_data_id=mesh_record["data_id"], model_name="EVA_CANTILEVER_BEAM",
        material_id=approved_material["material_id"],
        owner_id="beam-owner", workspace_id="beam-e2e", actor_id="beam-owner",
        boundary_conditions=[
            {"node_id": node_id, "dof_start": 1, "dof_end": 3, "value": 0}
            for node_id in mesh_info["fixed_node_ids"]
        ],
        concentrated_loads=[
            {"node_id": node_id, "dof": 2, "value": -load_n * weight}
            for node_id, weight in mesh_info["loaded_nodes"]
        ],
        unit_system="mm", approved=True,
    )

    permission_approval = calculix_execution.approve_calculix_execution_permission(
        deck["deck_data_id"], owner_id="beam-owner", workspace_id="beam-e2e",
        actor_id="beam-owner", approved=True,
    )
    calculix_execution.grant_approved_calculix_execution_permission(
        permission_approval["approval_id"], deck["deck_data_id"],
        owner_id="beam-owner", workspace_id="beam-e2e", actor_id="beam-owner",
    )
    staged = calculix_execution.stage_calculix_job(
        deck["deck_data_id"], owner_id="beam-owner",
        workspace_id="beam-e2e", actor_id="beam-owner",
    )
    identity = calculix_execution.build_calculix_execution_identity(staged, image)
    approval = execution_policy.approve_execution(
        deck["deck_data_id"], tool_id="calculix",
        owner_id="beam-owner", workspace_id="beam-e2e",
        actor_id="beam-owner", approved=True, execution_identity=identity,
    )
    solver = calculix_execution.run_calculix_job(
        staged, image_digest=image, approval_id=approval["approval_id"],
        deck_data_id=deck["deck_data_id"], owner_id="beam-owner",
        workspace_id="beam-e2e", actor_id="beam-owner", timeout_seconds=240,
    )

    assert solver["status"] == "completed"
    assert solver["solver_execution_performed"] is True
    summary = solver["outputs"]["result_summary"]
    displacement = summary["displacement"]
    assert displacement["status"] == "parsed"
    assert displacement["maximum_displacement_magnitude"] > 0
    assert summary["force_balance"]["status"] == "balanced"

    reference = calculix_beam_benchmark.calculate_cantilever_beam_reference(
        length_mm=length_mm, width_mm=width_mm, depth_mm=depth_mm,
        end_load_n=load_n, elastic_modulus_mpa=elastic_modulus_mpa,
    )
    fea_tip_displacement = displacement["maximum_displacement_magnitude"]
    analytical_tip_displacement = reference["maximum_tip_deflection_mm"]
    relative_error = abs(fea_tip_displacement - analytical_tip_displacement) / analytical_tip_displacement

    # First-order C3D8 and finite shear deformation introduce discretization
    # differences. This is a deliberately broad verification tolerance, not
    # a design acceptance limit.
    assert math.isfinite(relative_error)
    assert relative_error <= 0.25, (
        f"FEA tip displacement {fea_tip_displacement:.6g} mm differs from "
        f"Euler-Bernoulli reference {analytical_tip_displacement:.6g} mm "
        f"by {relative_error:.1%} (limit 25%)"
    )
    assert reference["reference_status"] == "analytical_reference_not_certification"
    assert summary["engineering_result_validation"] == "parsed_not_certified"
