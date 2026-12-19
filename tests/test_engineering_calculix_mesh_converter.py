from pathlib import Path
import hashlib

import pytest

from src.data_governance import get_record, register_import
from src.engineering import calculix_mesh_converter, materials


def _approved_material(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    item = materials.register_material(
        name="Converter Test Steel", family="metal", grade="S355-CONVERTER",
        source_reference="local://test-fixture/s355-converter",
        properties={
            "elastic_modulus": {"value": 210, "unit": "GPa"},
            "poisson_ratio": {"value": 0.3, "unit": "-"},
        },
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    return materials.approve_material(
        item["material_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="reviewer-1", approved=True,
    )


def _msh(nodes=None, elements=None):
    nodes = nodes or [
        "1 0 0 0", "2 10 0 0", "3 0 10 0", "4 0 0 10",
    ]
    elements = elements or ["1 4 2 1 1 1 2 3 4"]
    return (
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n" + str(len(nodes)) + "\n" + "\n".join(nodes) + "\n$EndNodes\n"
        "$Elements\n" + str(len(elements)) + "\n" + "\n".join(elements) + "\n$EndElements\n"
    )


def _governed_mesh(tmp_path, monkeypatch, *, classification="confidential"):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    mesh = tmp_path / "part.msh"
    mesh.write_text(_msh(), encoding="ascii")
    record = register_import(
        mesh, source="engineering_generated:gmsh_mesh:test",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        classification=classification, project_id="project-7", component_id="bracket-2",
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": ["owner-1"], "delete": []},
    )
    return mesh, record


def _convert_args(record, material_id):
    return {
        "mesh_data_id": record["data_id"],
        "model_name": "Bracket_From_Mesh",
        "material_id": material_id,
        "owner_id": "owner-1",
        "workspace_id": "cad",
        "actor_id": "owner-1",
        "boundary_conditions": [{"node_id": 1, "dof_start": 1, "dof_end": 3, "value": 0}],
        "concentrated_loads": [{"node_id": 2, "dof": 1, "value": 100}],
        "unit_system": "mm",
        "approved": True,
    }


def test_msh22_tetra_mesh_converts_to_governed_calculix_deck(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    _, mesh_record = _governed_mesh(tmp_path, monkeypatch, classification="restricted")
    manifest = calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(
        **_convert_args(mesh_record, material["material_id"])
    )
    deck_record = get_record(manifest["deck_data_id"])
    assert manifest["element_type"] == "C3D4"
    assert manifest["source_mesh_data_id"] == mesh_record["data_id"]
    assert manifest["source_mesh_sha256"] == mesh_record["sha256"]
    assert manifest["source_mesh_format"] == "gmsh-msh-2.2-ascii"
    assert manifest["source_mesh_node_count"] == 4
    assert manifest["source_mesh_element_count"] == 1
    assert manifest["unit_system"] == "mm-N-MPa"
    assert deck_record["classification"] == "restricted"
    assert deck_record["project_id"] == "project-7"
    assert deck_record["component_id"] == "bracket-2"
    assert manifest["solver_execution_performed"] is False


def test_msh22_hex_mesh_maps_to_c3d8(tmp_path):
    mesh = tmp_path / "hex.msh"
    mesh.write_text(_msh(
        nodes=[
            "1 0 0 0", "2 1 0 0", "3 1 1 0", "4 0 1 0",
            "5 0 0 1", "6 1 0 1", "7 1 1 1", "8 0 1 1",
        ],
        elements=["1 5 2 1 1 1 2 3 4 5 6 7 8"],
    ), encoding="ascii")
    parsed = calculix_mesh_converter.parse_gmsh_msh22_ascii(mesh)
    assert parsed["element_type"] == "C3D8"
    assert parsed["elements"] == [{"id": 1, "nodes": [1, 2, 3, 4, 5, 6, 7, 8]}]


@pytest.mark.parametrize("element_line,match", [
    ("1 11 2 1 1 1 2 3 4 5 6 7 8 9 10", "Unsupported 3D"),
    ("1 4 2 1 1 1 2 3 99", "references a missing node"),
])
def test_msh22_rejects_unsupported_or_invalid_volume_elements(
    tmp_path, element_line, match
):
    mesh = tmp_path / "invalid.msh"
    mesh.write_text(_msh(elements=[element_line]), encoding="ascii")
    with pytest.raises(ValueError, match=match):
        calculix_mesh_converter.parse_gmsh_msh22_ascii(mesh)


@pytest.mark.parametrize("element_line,match", [
    ("1 2 2 1 1 1 2", "invalid connectivity"),
    ("1 2 2 1 1 1 2 99", "references a missing node"),
    ("1 2 1 not-an-integer 1 2 3", "Invalid MSH element tags"),
])
def test_msh22_validates_ignored_lower_dimensional_elements(
    tmp_path, element_line, match
):
    mesh = tmp_path / "malformed-boundary.msh"
    mesh.write_text(_msh(
        elements=[element_line, "2 4 2 1 1 1 2 3 4"],
    ), encoding="ascii")
    with pytest.raises(ValueError, match=match):
        calculix_mesh_converter.parse_gmsh_msh22_ascii(mesh)


def test_msh22_accepts_valid_lower_dimensional_elements_alongside_volume_mesh(tmp_path):
    mesh = tmp_path / "with-boundaries.msh"
    mesh.write_text(_msh(
        elements=[
            "1 2 2 1 1 1 2 3",
            "2 4 2 1 1 1 2 3 4",
        ],
    ), encoding="ascii")
    parsed = calculix_mesh_converter.parse_gmsh_msh22_ascii(mesh)
    assert parsed["element_type"] == "C3D4"
    assert parsed["elements"] == [{"id": 2, "nodes": [1, 2, 3, 4]}]


def test_msh22_rejects_mixed_tetra_and_hexa_volume_elements(tmp_path):
    nodes = [
        "1 0 0 0", "2 1 0 0", "3 1 1 0", "4 0 1 0",
        "5 0 0 1", "6 1 0 1", "7 1 1 1", "8 0 1 1",
    ]
    mesh = tmp_path / "mixed.msh"
    mesh.write_text(_msh(
        nodes=nodes,
        elements=[
            "1 4 2 1 1 1 2 3 5",
            "2 5 2 1 1 1 2 3 4 5 6 7 8",
        ],
    ), encoding="ascii")
    with pytest.raises(ValueError, match="Mixed tetrahedral and hexahedral"):
        calculix_mesh_converter.parse_gmsh_msh22_ascii(mesh)


def test_converter_rejects_non_mm_units_and_wrong_owner(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    _, record = _governed_mesh(tmp_path, monkeypatch)
    args = _convert_args(record, material["material_id"])
    with pytest.raises(ValueError, match="explicitly confirmed as 'mm'"):
        calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(
            **dict(args, unit_system="m")
        )
    with pytest.raises(PermissionError, match="owner/workspace scope"):
        calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(
            **dict(args, owner_id="another-owner", actor_id="another-owner")
        )


def test_converter_rejects_mesh_hash_tampering_and_missing_execute_permission(
    tmp_path, monkeypatch
):
    material = _approved_material(tmp_path, monkeypatch)
    mesh, record = _governed_mesh(tmp_path, monkeypatch)
    args = _convert_args(record, material["material_id"])
    mesh.write_text(mesh.read_text(encoding="ascii") + "\n", encoding="ascii")
    with pytest.raises(PermissionError, match="SHA-256 changed"):
        calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(**args)

    mesh.write_text(_msh(), encoding="ascii")
    record = register_import(
        mesh, source="test:mesh-no-execute", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", classification="confidential",
        permissions={"read": ["owner-1"], "write": [], "execute": [], "delete": []},
    )
    monkeypatch.setattr(
        calculix_mesh_converter, "authorize_data_action", lambda *a, **k: False
    )
    with pytest.raises(PermissionError, match="Execute permission"):
        calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(
            **_convert_args(record, material["material_id"])
        )


def test_converter_api_requires_authentication_and_never_runs_solver(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    _, record = _governed_mesh(tmp_path, monkeypatch)
    args = _convert_args(record, material["material_id"])
    request = routes.CalculixMeshConversionRequest(
        mesh_data_id=args["mesh_data_id"], model_name=args["model_name"],
        material_id=args["material_id"], workspace_id=args["workspace_id"],
        boundary_conditions=args["boundary_conditions"],
        concentrated_loads=args["concentrated_loads"],
        unit_system=args["unit_system"], approved=True,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_convert_gmsh_mesh_to_calculix_deck(request, user_id="anonymous")
    assert error.value.status_code == 401
    result = routes.engineering_convert_gmsh_mesh_to_calculix_deck(
        request, user_id="owner-1"
    )
    assert result["input_deck"]["validation"]["ok"] is True
    assert result["solver_execution_performed"] is False
    assert result["engineering_approval"] == "not_granted"


def test_approved_deck_preparation_uses_read_only_mesh_and_one_use_token(
    tmp_path, monkeypatch
):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    mesh, mesh_record = _governed_mesh(tmp_path, monkeypatch)
    # Optimized HEX8 mesh export intentionally carries no execute permission.
    from src.data_governance import set_permissions
    set_permissions(
        mesh_record["data_id"], actor_id="owner-1",
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": [], "delete": []},
    )
    args = _convert_args(mesh_record, material["material_id"])
    approval = calculix_mesh_converter.approve_calculix_deck_preparation(
        **{k: v for k, v in args.items() if k != "approved"}, approved=True,
    )
    manifest = calculix_mesh_converter.run_approved_calculix_deck_preparation(
        approval_id=approval["approval_id"],
        **{k: v for k, v in args.items() if k != "approved"},
    )
    deck = get_record(manifest["deck_data_id"])
    assert manifest["element_type"] == "C3D4"
    assert manifest["deck_preparation_approval_verified"] is True
    assert manifest["solver_execution_performed"] is False
    assert manifest["engineering_approval"] == "not_granted"
    assert deck["source"] == "engineering_generated:calculix_deck"
    assert deck["classification"] == mesh_record["classification"]
    assert deck["project_id"] == mesh_record["project_id"]
    assert deck["component_id"] == mesh_record["component_id"]
    assert not deck.get("permissions", {}).get("execute")
    with pytest.raises(PermissionError, match="already consumed"):
        calculix_mesh_converter.run_approved_calculix_deck_preparation(
            approval_id=approval["approval_id"],
            **{k: v for k, v in args.items() if k != "approved"},
        )


def test_deck_preparation_approval_binds_loads_and_rejects_mesh_tampering(
    tmp_path, monkeypatch
):
    material = _approved_material(tmp_path, monkeypatch)
    _, mesh_record = _governed_mesh(tmp_path, monkeypatch)
    args = _convert_args(mesh_record, material["material_id"])
    approval = calculix_mesh_converter.approve_calculix_deck_preparation(
        **{k: v for k, v in args.items() if k != "approved"}, approved=True,
    )
    changed = dict(args)
    changed["concentrated_loads"] = [{"node_id": 2, "dof": 1, "value": 250}]
    with pytest.raises(PermissionError, match="identity differs"):
        calculix_mesh_converter.run_approved_calculix_deck_preparation(
            approval_id=approval["approval_id"],
            **{k: v for k, v in changed.items() if k != "approved"},
        )


def test_deck_preparation_requires_explicit_approval_and_read_permission(
    tmp_path, monkeypatch
):
    material = _approved_material(tmp_path, monkeypatch)
    _, mesh_record = _governed_mesh(tmp_path, monkeypatch)
    args = _convert_args(mesh_record, material["material_id"])
    with pytest.raises(PermissionError, match="Separate explicit approval"):
        calculix_mesh_converter.approve_calculix_deck_preparation(
            **{k: v for k, v in args.items() if k != "approved"}, approved=False,
        )
    monkeypatch.setattr(
        calculix_mesh_converter, "authorize_data_action", lambda *a, **k: False
    )
    with pytest.raises(PermissionError, match="Read permission"):
        calculix_mesh_converter.approve_calculix_deck_preparation(
            **{k: v for k, v in args.items() if k != "approved"}, approved=True,
        )


def test_deck_preparation_api_requires_auth_and_keeps_solver_unapproved(
    tmp_path, monkeypatch
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.auth_dependency import get_user_id
    from src.engineering.routes import router

    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    _, mesh_record = _governed_mesh(tmp_path, monkeypatch)
    args = _convert_args(mesh_record, material["material_id"])
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user_id] = lambda: "owner-1"
    with TestClient(app) as client:
        approved = client.post("/engineering/fea/calculix/mesh-to-deck/approve", json={
            **{k: v for k, v in args.items() if k not in {"approved", "owner_id", "actor_id"}},
            "approved": True,
        })
        assert approved.status_code == 200, approved.text
        response = client.post("/engineering/fea/calculix/mesh-to-deck/prepare", json={
            **{k: v for k, v in args.items() if k not in {"approved", "owner_id", "actor_id"}},
            "approval_id": approved.json()["approval"]["approval_id"],
        })
        assert response.status_code == 200, response.text
        assert response.json()["solver_execution_performed"] is False
        assert response.json()["engineering_approval"] == "not_granted"


def test_deck_preparation_api_rejects_missing_authentication():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.engineering.routes import router

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.post("/engineering/fea/calculix/mesh-to-deck/approve", json={
            "mesh_data_id": "missing", "model_name": "Model",
            "material_id": "missing", "workspace_id": "cad",
            "boundary_conditions": [{"node_id": 1, "dof_start": 1, "dof_end": 3, "value": 0}],
            "concentrated_loads": [{"node_id": 2, "dof": 1, "value": 100}],
            "unit_system": "mm", "approved": True,
        })
    assert response.status_code == 401
