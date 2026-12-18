"""Real Docker E2E comparing a governed CalculiX cantilever with beam theory."""
from __future__ import annotations

import hashlib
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
    calculix_mesh_convergence,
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
    analysis_signature = hashlib.sha256(
        (
            "cantilever-v1|L=300|W=10|D=20|P=100|E=210000|nu=0.3|"
            "fixed-x0-uvw|distributed-free-end-y|static|mm-N-MPa"
        ).encode("ascii")
    ).hexdigest()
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

    mesh_runs = []

    # Uniformly refine all three mesh directions while preserving the
    # physical model, material, load distribution, supports and solver.
    for nx, ny, nz in ((10, 2, 1), (20, 4, 2), (40, 8, 4), (80, 16, 8)):
        mesh_path = tmp_path / f"cantilever-nx{nx}.msh"
        mesh_info = _structured_cantilever_hex_msh(
            mesh_path, length=length_mm, depth=depth_mm, width=width_mm,
            nx=nx, ny=ny, nz=nz,
        )
        mesh_record = register_import(
            mesh_path, source=f"e2e:structured-cantilever-mesh:nx{nx}",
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

        parsed_mesh = calculix_mesh_converter.parse_gmsh_msh22_ascii(mesh_path)
        assert parsed_mesh["element_type"] == "C3D8"
        assert parsed_mesh["node_count"] == mesh_info["node_count"]
        assert parsed_mesh["element_count"] == mesh_info["element_count"]

        deck = calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(
            mesh_data_id=mesh_record["data_id"],
            model_name=f"EVA_CANTILEVER_BEAM_NX{nx}",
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

        assert solver["status"] == "completed", f"CalculiX failed for nx={nx}"
        assert solver["solver_execution_performed"] is True
        summary = solver["outputs"]["result_summary"]
        assert summary["displacement"]["status"] == "parsed"
        assert summary["stress"]["status"] == "parsed"
        assert summary["force_balance"]["status"] == "balanced"

        reference = calculix_beam_benchmark.calculate_cantilever_beam_reference(
            length_mm=length_mm, width_mm=width_mm, depth_mm=depth_mm,
            end_load_n=load_n, elastic_modulus_mpa=elastic_modulus_mpa,
        )
        fea_tip_displacement = summary["displacement"]["maximum_displacement_magnitude"]
        analytical_tip_displacement = reference["maximum_tip_deflection_mm"]
        relative_error = (
            abs(fea_tip_displacement - analytical_tip_displacement)
            / analytical_tip_displacement
        )
        assert math.isfinite(relative_error)
        # Coarse meshes are expected to differ more from beam theory; defer
        # the analytical comparison until the finest mesh has been solved.
        assert summary["engineering_result_validation"] == "parsed_not_certified"

        mesh_runs.append({
            "analysis_signature": analysis_signature,
            "characteristic_element_size_mm": max(
                length_mm / nx, depth_mm / ny, width_mm / nz,
            ),
            "node_count": mesh_info["node_count"],
            "element_count": mesh_info["element_count"],
            "result_summary": summary,
        })

    finest_displacement = mesh_runs[-1]["result_summary"]["displacement"][
        "maximum_displacement_magnitude"
    ]
    finest_relative_error = abs(
        finest_displacement - analytical_tip_displacement
    ) / analytical_tip_displacement
    assert finest_relative_error <= 0.25, (
        f"Finest mesh FEA displacement {finest_displacement:.6g} mm differs "
        f"from Euler-Bernoulli {analytical_tip_displacement:.6g} mm "
        f"by {finest_relative_error:.1%} (limit 25%)"
    )

    convergence = calculix_mesh_convergence.assess_calculix_mesh_convergence(
        mesh_runs, relative_tolerance=0.10,
    )
    assert convergence["mesh_run_count"] == 3
    assert convergence["engineering_convergence"] == "screening_only_not_certified"
    assert convergence["status"] == "converged_screening", (
        "Cantilever mesh refinement did not converge within 10%: "
        f"{convergence['last_refinement']}"
    )
