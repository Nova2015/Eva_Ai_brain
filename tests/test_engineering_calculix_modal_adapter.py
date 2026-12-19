from pathlib import Path

import pytest

from src.engineering import calculix_modal_adapter, materials
from src.engineering.domain_validation import validate_calculix_input


def _approved_material(tmp_path, monkeypatch, *, include_density=True):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    properties = {
        "elastic_modulus": {"value": 210, "unit": "GPa"},
        "poisson_ratio": {"value": 0.3, "unit": "-"},
    }
    if include_density:
        properties["density"] = {"value": 7850, "unit": "kg/m3"}
    item = materials.register_material(
        name="Modal Steel", family="metal", grade="S355-MODAL",
        source_reference="local://test-fixture/modal-steel",
        properties=properties, owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", reviewer_id="reviewer-1",
    )
    return materials.approve_material(
        item["material_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="reviewer-1", approved=True,
    )


def _model(material_id):
    return {
        "model_name": "Bracket_Modal",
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
            {"node_id": node_id, "dof_start": 1, "dof_end": 3, "value": 0}
            for node_id in (1, 2, 3, 4)
        ],
        "requested_modes": 6,
        "approved": True,
    }


def test_modal_deck_uses_approved_density_and_frequency_step(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    manifest = calculix_modal_adapter.build_calculix_modal_deck(**_model(material["material_id"]))
    deck = Path(manifest["deck_path"]).read_text(encoding="utf-8")

    assert manifest["status"] == "prepared_for_review"
    assert manifest["analysis_type"] == "modal_frequency"
    assert manifest["solver_execution_performed"] is False
    assert manifest["engineering_approval"] == "not_granted"
    assert manifest["density_tonne_per_mm3"] == pytest.approx(7.85e-9)
    assert "*DENSITY\n7.85e-09" in deck
    assert "*FREQUENCY, STORAGE=YES\n6" in deck
    assert "*BOUNDARY" in deck
    assert "*NODE FILE\nU" in deck
    assert "*STATIC" not in deck
    assert "*CLOAD" not in deck
    assert manifest["validation"]["ok"] is True


def test_modal_deck_requires_explicit_approval_and_owner(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    model = _model(material["material_id"])
    with pytest.raises(PermissionError, match="Explicit approval"):
        calculix_modal_adapter.build_calculix_modal_deck(**dict(model, approved=False))
    with pytest.raises(PermissionError, match="authenticated data owner"):
        calculix_modal_adapter.build_calculix_modal_deck(**dict(model, actor_id="other-user"))


def test_modal_deck_rejects_approved_material_without_density(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch, include_density=False)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    with pytest.raises(ValueError, match="density"):
        calculix_modal_adapter.build_calculix_modal_deck(**_model(material["material_id"]))


def test_modal_deck_rejects_nonzero_support_displacement(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    model = _model(material["material_id"])
    model["boundary_conditions"][0]["value"] = 0.1
    with pytest.raises(ValueError, match="homogeneous zero"):
        calculix_modal_adapter.build_calculix_modal_deck(**model)


def test_modal_domain_validator_accepts_frequency_without_external_load(tmp_path):
    deck = tmp_path / "modal.inp"
    deck.write_text(
        "*HEADING\nModal\n"
        "*NODE\n1,0,0,0\n2,1,0,0\n3,0,1,0\n4,0,0,1\n"
        "*ELEMENT, TYPE=C3D4\n1,1,2,3,4\n"
        "*BOUNDARY\n1,1,3,0\n"
        "*STEP\n*FREQUENCY\n6\n*END STEP\n",
        encoding="utf-8",
    )
    result = validate_calculix_input(deck)
    assert result["ok"] is True
    assert result["solver_execution_performed"] is False


def test_domain_validator_rejects_frequency_keyword_outside_step(tmp_path):
    deck = tmp_path / "invalid-modal.inp"
    deck.write_text(
        "*NODE\n1,0,0,0\n2,1,0,0\n3,0,1,0\n4,0,0,1\n"
        "*ELEMENT, TYPE=C3D4\n1,1,2,3,4\n"
        "*BOUNDARY\n1,1,3,0\n*FREQUENCY\n6\n",
        encoding="utf-8",
    )
    result = validate_calculix_input(deck)
    assert result["ok"] is False
    assert any("*FREQUENCY must be inside a *STEP" in issue for issue in result["issues"])
