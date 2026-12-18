from pathlib import Path

import pytest

from src.engineering import calculix_buckling_adapter, materials


def _approved_material(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    item = materials.register_material(
        name="Buckling Steel", family="metal", grade="S355-BUCKLE",
        source_reference="local://test-fixture/buckling-steel",
        properties={
            "elastic_modulus": {"value": 210, "unit": "GPa"},
            "poisson_ratio": {"value": 0.3, "unit": "-"},
        },
        owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", reviewer_id="reviewer-1",
    )
    return materials.approve_material(
        item["material_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="reviewer-1", approved=True,
    )


def _model(material_id):
    return {
        "model_name": "Bracket_Buckle",
        "nodes": [
            {"id": 1, "x": 0, "y": 0, "z": 0},
            {"id": 2, "x": 10, "y": 0, "z": 0},
            {"id": 3, "x": 0, "y": 10, "z": 0},
            {"id": 4, "x": 0, "y": 0, "z": 10},
        ],
        "elements": [{"id": 1, "nodes": [1, 2, 3, 4]}],
        "element_type": "C3D4",
        "material_id": material_id,
        "owner_id": "owner-1",
        "workspace_id": "cad",
        "actor_id": "owner-1",
        "boundary_conditions": [
            {"node_id": 1, "dof_start": 1, "dof_end": 3, "value": 0},
            {"node_id": 3, "dof_start": 1, "dof_end": 3, "value": 0},
            {"node_id": 4, "dof_start": 1, "dof_end": 3, "value": 0},
        ],
        "concentrated_loads": [{"node_id": 2, "dof": 1, "value": -100}],
        "requested_factors": 5,
        "approved": True,
    }


def test_buckling_deck_contains_preload_then_buckle_step(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    manifest = calculix_buckling_adapter.build_calculix_buckling_deck(
        **_model(material["material_id"])
    )
    deck = Path(manifest["deck_path"]).read_text(encoding="utf-8")
    assert manifest["status"] == "prepared_for_review"
    assert manifest["analysis_type"] == "linear_buckling"
    assert manifest["solver_execution_performed"] is False
    assert manifest["engineering_approval"] == "not_granted"
    assert manifest["requested_factor_count"] == 5
    assert manifest["preload_count"] == 1
    assert deck.index("*STATIC") < deck.index("*CLOAD") < deck.index("*END STEP")
    assert "*BUCKLE\n5, 0.01, 10, 1000" in deck
    assert manifest["lanczos_vectors"] == 10
    assert "*NODE FILE\nU" in deck
    assert manifest["validation"]["ok"] is True


def test_buckling_deck_requires_explicit_approval_and_owner(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    model = _model(material["material_id"])
    with pytest.raises(PermissionError, match="Explicit approval"):
        calculix_buckling_adapter.build_calculix_buckling_deck(
            **dict(model, approved=False)
        )
    with pytest.raises(PermissionError, match="authenticated data owner"):
        calculix_buckling_adapter.build_calculix_buckling_deck(
            **dict(model, actor_id="other-user")
        )


def test_buckling_deck_rejects_invalid_material_properties(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    model = _model(material["material_id"])
    model["element_type"] = "C3D10"
    with pytest.raises(ValueError, match="C3D4 and C3D8"):
        calculix_buckling_adapter.build_calculix_buckling_deck(**model)


def test_buckling_deck_rejects_missing_preload_and_bad_mesh(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    model = _model(material["material_id"])
    model["concentrated_loads"] = []
    with pytest.raises(ValueError, match="preload"):
        calculix_buckling_adapter.build_calculix_buckling_deck(**model)

    model = _model(material["material_id"])
    model["elements"][0]["nodes"] = [1, 2, 3, 99]
    with pytest.raises(ValueError, match="missing nodes"):
        calculix_buckling_adapter.build_calculix_buckling_deck(**model)


def test_buckling_deck_rejects_nonzero_and_invalid_preload(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    model = _model(material["material_id"])
    model["concentrated_loads"][0]["value"] = 0
    with pytest.raises(ValueError, match="non-zero"):
        calculix_buckling_adapter.build_calculix_buckling_deck(**model)
