import pytest

from src.engineering import cnc_machining_dfm as dfm
from src.engineering import materials


def _approved_material(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    item = materials.register_material(
        name="DFM CNC Aluminum",
        family="metal",
        grade="Aluminum alloy",
        source_reference="test-cnc-material",
        properties={"density": {"value": 2.7, "unit": "g/cm3"}},
        owner_id="owner-1",
        workspace_id="cad",
        actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    materials.approve_material(
        item["material_id"],
        owner_id="owner-1",
        workspace_id="cad",
        actor_id="reviewer-1",
        approved=True,
    )
    return item


def _analysis():
    return {
        "wall_thickness_samples_mm": [2.0, 2.5, 3.0],
        "hole_features": [
            {"diameter_mm": 5.0, "depth_mm": 10.0},
            {"diameter_mm": 8.0, "depth_mm": 20.0},
        ],
        "internal_corner_radii_mm": [1.5, 2.0],
        "slot_features": [
            {"width_mm": 6.0, "tool_diameter_mm": 4.0},
        ],
        "tool_access_review": True,
        "setup_count": 2,
        "required_tolerance_mm": 0.05,
        "process_capability_tolerance_mm": 0.03,
        "target_surface_roughness_ra_um": 3.2,
        "process_surface_roughness_capability_ra_um": 3.2,
        "machining_allowance_mm": 0.5,
        "deburring_review": True,
    }


def _run(material, analysis=None, **kwargs):
    return dfm.analyze_cnc_machining_dfm(
        analysis if analysis is not None else _analysis(),
        material_id=material["material_id"],
        owner_id="owner-1",
        workspace_id="cad",
        actor_id=kwargs.pop("actor_id", "owner-1"),
        **kwargs,
    )


def test_cnc_machining_dfm_preliminary_pass_is_advisory_not_approval(
    tmp_path, monkeypatch
):
    material = _approved_material(tmp_path, monkeypatch)
    result = _run(material)
    assert result["status"] == "preliminary_pass"
    assert result["findings"] == []
    assert result["ruleset_version"] == "eva-cnc-machining-dfm-0.1"
    assert result["toolpath_generation_performed"] is False
    assert result["machine_execution_performed"] is False
    assert result["engineering_approval"] == "not_granted"
    assert result["advisory_only"] is True
    assert result["requires_engineer_review"] is True


def test_cnc_machining_dfm_reports_geometry_and_process_findings(
    tmp_path, monkeypatch
):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis.update({
        "wall_thickness_samples_mm": [0.8, 1.0],
        "hole_features": [{"diameter_mm": 4.0, "depth_mm": 24.0}],
        "internal_corner_radii_mm": [0.4],
        "slot_features": [{"width_mm": 3.0, "tool_diameter_mm": 4.0}],
        "tool_access_review": False,
        "setup_count": 5,
        "required_tolerance_mm": 0.01,
        "process_capability_tolerance_mm": 0.05,
        "target_surface_roughness_ra_um": 0.4,
        "process_surface_roughness_capability_ra_um": 1.6,
        "machining_allowance_mm": 0.05,
        "deburring_review": False,
    })
    result = _run(material, analysis)
    codes = {item["code"] for item in result["findings"]}
    assert {
        "THIN_WALL_RISK",
        "DEEP_HOLE_RISK",
        "SMALL_INTERNAL_CORNER_RADIUS",
        "NARROW_SLOT_RISK",
        "TOOL_ACCESS_REVIEW",
        "MULTIPLE_SETUP_RISK",
        "TOLERANCE_CAPABILITY_RISK",
        "SURFACE_FINISH_CAPABILITY_RISK",
        "LOW_MACHINING_ALLOWANCE",
        "BURR_AND_EDGE_BREAK_REVIEW",
    }.issubset(codes)
    assert result["status"] == "review_required"
    events = materials.list_material_audit(
        material["material_id"], owner_id="owner-1", workspace_id="cad"
    )
    assert events[-1]["action"] == "dfm_analysis_completed"


def test_cnc_machining_dfm_requires_approved_material_and_owner(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    pending = materials.register_material(
        name="Pending CNC Alloy",
        family="metal",
        grade="Aluminum",
        source_reference="test",
        properties={"density": {"value": 2.7, "unit": "g/cm3"}},
        owner_id="owner-1",
        workspace_id="cad",
        actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    with pytest.raises(PermissionError, match="approved"):
        _run(pending)
    with pytest.raises(PermissionError, match="data owner"):
        _run(pending, actor_id="attacker")


@pytest.mark.parametrize("field,value", [
    ("wall_thickness_samples_mm", []),
    ("wall_thickness_samples_mm", [1.0, float("inf")]),
    ("hole_features", []),
    ("hole_features", [{"diameter_mm": 0, "depth_mm": 10}]),
    ("hole_features", [{"diameter_mm": 2, "depth_mm": float("nan")}]),
    ("internal_corner_radii_mm", [True]),
    ("slot_features", [{"width_mm": 2, "tool_diameter_mm": 0}]),
    ("tool_access_review", "yes"),
    ("setup_count", True),
    ("setup_count", 0),
    ("required_tolerance_mm", float("inf")),
    ("process_capability_tolerance_mm", 0),
    ("target_surface_roughness_ra_um", True),
    ("process_surface_roughness_capability_ra_um", float("nan")),
    ("machining_allowance_mm", -0.1),
    ("deburring_review", 1),
])
def test_cnc_machining_dfm_rejects_invalid_inputs(
    tmp_path, monkeypatch, field, value
):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis[field] = value
    with pytest.raises(ValueError):
        _run(material, analysis)


def test_cnc_machining_dfm_rejects_invalid_rules(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Unsupported DFM rule"):
        _run(material, rules={"unknown_rule": 1})
    with pytest.raises(ValueError, match="numeric"):
        _run(material, rules={"min_wall_thickness_mm": True})
    with pytest.raises(ValueError, match="must be an integer"):
        _run(material, rules={"max_setup_count": 2.5})


def test_cnc_machining_dfm_api_is_authenticated_and_material_scoped(
    tmp_path, monkeypatch
):
    from fastapi import HTTPException
    from src.engineering import routes

    material = _approved_material(tmp_path, monkeypatch)
    request = routes.CNCMachiningDFMRequest(
        material_id=material["material_id"],
        workspace_id="cad",
        analysis=_analysis(),
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_analyze_cnc_machining_dfm(
            request, user_id="anonymous"
        )
    assert error.value.status_code == 401

    result = routes.engineering_analyze_cnc_machining_dfm(
        request, user_id="owner-1"
    )
    assert result["ok"] is True
    assert result["dfm"]["status"] == "preliminary_pass"
    assert result["dfm"]["engineering_approval"] == "not_granted"
