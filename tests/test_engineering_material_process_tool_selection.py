import pytest

from src.engineering import material_process_tool_selection as selection
from src.engineering import materials


def _approved_material(monkeypatch, tmp_path, *, name="Example Aluminum", grade="6061-T6"):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    item = materials.register_material(
        name=name,
        family="metal",
        grade=grade,
        source_reference="local://test-fixture/material-datasheet",
        properties={
            "density": {"value": 2.7, "unit": "g/cm3"},
            "yield_strength": {"value": 240, "unit": "MPa"},
            "elastic_modulus": {"value": 69, "unit": "GPa"},
        },
        owner_id="owner-1",
        workspace_id="plant-a",
        actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    return materials.approve_material(
        item["material_id"],
        owner_id="owner-1",
        workspace_id="plant-a",
        actor_id="reviewer-1",
        approved=True,
    )


def test_material_selection_uses_only_approved_owner_scoped_records(monkeypatch, tmp_path):
    approved = _approved_material(monkeypatch, tmp_path)
    result = selection.select_materials(
        {
            "density": {"max": 3.0, "unit": "g/cm3", "weight": 1},
            "yield_strength": {"min": 200, "unit": "MPa", "weight": 2},
        },
        owner_id="owner-1",
        workspace_id="plant-a",
        actor_id="owner-1",
    )
    assert result["status"] == "ranked_candidates"
    assert result["candidates"][0]["material_id"] == approved["material_id"]
    assert result["candidates"][0]["status"] == "criteria_matched"
    assert result["engineering_approval_granted"] is False


def test_material_selection_rejects_non_owner_and_invalid_criteria(monkeypatch, tmp_path):
    _approved_material(monkeypatch, tmp_path)
    with pytest.raises(PermissionError, match="authenticated data owner"):
        selection.select_materials(
            {"density": {"max": 3, "unit": "g/cm3"}},
            owner_id="owner-1", workspace_id="plant-a", actor_id="other",
        )
    with pytest.raises(ValueError, match="cannot exceed"):
        selection.select_materials(
            {"density": {"min": 4, "max": 2, "unit": "g/cm3"}},
            owner_id="owner-1", workspace_id="plant-a", actor_id="owner-1",
        )


def test_material_selection_does_not_compare_incompatible_units(monkeypatch, tmp_path):
    _approved_material(monkeypatch, tmp_path)
    result = selection.select_materials(
        {"yield_strength": {"min": 200, "unit": "GPa"}},
        owner_id="owner-1", workspace_id="plant-a", actor_id="owner-1",
    )
    assert result["candidates"][0]["status"] == "no_comparable_data"
    assert result["candidates"][0]["unavailable_criteria"] == ["yield_strength"]


def test_process_selection_ranks_only_by_required_input_completeness():
    result = selection.select_processes(
        {"part_geometry": "data-1", "material": "mat-1", "wall_thickness": 2.0}
    )
    injection = next(
        item for item in result["candidates"]
        if item["process_id"] == "injection_molding"
    )
    assert injection["input_completeness"] > 0
    assert "mold_concept" in injection["missing_inputs"]
    assert result["selection_basis"] == "required_input_completeness_only"
    assert result["engineering_approval_granted"] is False


def test_process_selection_rejects_duplicate_or_unknown_process_ids():
    with pytest.raises(ValueError, match="duplicates"):
        selection.select_processes({}, candidate_process_ids=["cnc_machining", "cnc_machining"])
    with pytest.raises(KeyError, match="Unknown manufacturing process"):
        selection.select_processes({}, candidate_process_ids=["not_a_process"])


def test_tool_selection_uses_registered_process_candidates():
    result = selection.select_tools("cnc_machining", required_capabilities=["3_axis_cam"])
    assert result["status"] == "candidates_found"
    assert result["process_id"] == "cnc_machining"
    assert all("machine_start_allowed" in item for item in result["candidates"])
    assert result["execution_performed"] is False


def test_tool_design_screen_reports_missing_inputs_without_generating_design():
    result = selection.screen_tool_design(
        "injection_mould",
        {
            "part_geometry_data_id": "EVA-DATA-1",
            "part_material_id": "EVA-MAT-1",
            "cavity_count": 2,
        },
    )
    assert result["status"] == "incomplete"
    assert "gating_concept" in result["missing_inputs"]
    assert result["design_generated"] is False


def test_tool_design_screen_rejects_unknown_family_and_invalid_dimensions():
    with pytest.raises(KeyError, match="Unknown tool design family"):
        selection.screen_tool_design("unknown_tool", {})
    result = selection.screen_tool_design(
        "thermoforming_tool",
        {
            "part_geometry_data_id": "EVA-DATA-1",
            "sheet_material": "PETG",
            "sheet_thickness_mm": -1,
            "draw_ratio_assessment": "reviewed",
            "draft_assessment": "reviewed",
            "vacuum_vent_layout": "layout-1",
            "trim_strategy": "trim-1",
            "tool_material": "aluminum",
            "thermal_control_concept": "ambient",
        },
    )
    assert result["status"] == "invalid_inputs"
    assert result["invalid_positive_numeric_inputs"] == ["sheet_thickness_mm"]


def test_selection_catalog_is_read_only_and_covers_tooling_families():
    catalog = selection.list_selection_catalog()
    families = {item["tool_family"] for item in catalog["tool_design_families"]}
    assert {
        "cnc_cutting_tool", "injection_mould", "blow_mould",
        "thermoforming_tool", "compression_mould", "rim_rtm_mould",
        "sheet_metal_die", "casting_die", "fixture", "edm_electrode",
        "additive_build_support",
    } <= families
    catalog["tool_design_families"].clear()
    assert selection.list_selection_catalog()["tool_design_families"]


def test_material_selection_does_not_give_full_score_when_required_property_is_unavailable(monkeypatch, tmp_path):
    _approved_material(monkeypatch, tmp_path)
    result = selection.select_materials(
        {
            "density": {"max": 3.0, "unit": "g/cm3"},
            "yield_strength": {"min": 200, "unit": "MPa"},
            "fatigue_strength": {"min": 50, "unit": "MPa"},
        },
        owner_id="owner-1", workspace_id="plant-a", actor_id="owner-1",
    )
    candidate = result["candidates"][0]
    assert candidate["status"] == "partial_match"
    assert candidate["score"] == pytest.approx(2 / 3)
    assert candidate["unavailable_criteria"] == ["fatigue_strength"]


def test_process_selection_treats_false_and_whitespace_inputs_as_missing():
    result = selection.select_processes(
        {
            "part_geometry": "part.step",
            "material": "PP",
            "wall_thickness": "   ",
            "mold_concept": False,
        },
        candidate_process_ids=["injection_molding"],
    )
    candidate = result["candidates"][0]
    assert candidate["missing_inputs"] == ["wall_thickness", "mold_concept"]
    assert candidate["input_completeness"] == pytest.approx(0.5)


def test_tool_selection_does_not_mark_unvalidated_tool_ready(monkeypatch):
    from src.engineering import material_process_tool_selection as selection
    from src.engineering import tool_registry

    monkeypatch.setattr(
        tool_registry,
        "get_tool",
        lambda tool_id: {
            "tool_id": tool_id,
            "name": tool_id,
            "category": "cad",
            "license_type": "open_source",
            "enabled": True,
            "validation_status": "path_unverified",
            "capabilities": ["3_axis_cam"],
        } if tool_id == "freecad_path" else None,
    )
    result = selection.select_tools("cnc_machining", required_capabilities=["3_axis_cam"])
    candidate = next(item for item in result["candidates"] if item["tool_id"] == "freecad_path")
    assert candidate["capability_match"] is True
    assert candidate["ready_for_use"] is False
    assert candidate["eligible_for_requested_capabilities"] is False
