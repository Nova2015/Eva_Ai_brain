import pytest

from src.engineering import engineering_selection, materials, tool_registry


def _register_material(*, owner_id, workspace_id, reviewer_id, name, grade, properties):
    return materials.register_material(
        name=name,
        family="metal",
        grade=grade,
        source_reference=f"local://test-fixture/{grade.lower()}",
        properties=properties,
        owner_id=owner_id,
        workspace_id=workspace_id,
        actor_id=owner_id,
        reviewer_id=reviewer_id,
    )


def _approve(item, *, owner_id, workspace_id, reviewer_id):
    return materials.approve_material(
        item["material_id"],
        owner_id=owner_id,
        workspace_id=workspace_id,
        actor_id=reviewer_id,
        approved=True,
    )


def test_material_ranking_uses_only_approved_scoped_records_and_explicit_units(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    approved = _register_material(
        owner_id="owner-1", workspace_id="cad", reviewer_id="reviewer-1",
        name="Example Steel A", grade="STEEL-A",
        properties={
            "yield_strength": {"value": 355, "unit": "MPa"},
            "density": {"value": 7.85, "unit": "g/cm3"},
        },
    )
    _approve(approved, owner_id="owner-1", workspace_id="cad", reviewer_id="reviewer-1")
    pending = _register_material(
        owner_id="owner-1", workspace_id="cad", reviewer_id="reviewer-1",
        name="Pending Steel", grade="STEEL-P",
        properties={"yield_strength": {"value": 500, "unit": "MPa"}},
    )
    other_owner = _register_material(
        owner_id="owner-2", workspace_id="cad", reviewer_id="reviewer-2",
        name="Other Owner Steel", grade="STEEL-X",
        properties={"yield_strength": {"value": 700, "unit": "MPa"}},
    )
    _approve(other_owner, owner_id="owner-2", workspace_id="cad", reviewer_id="reviewer-2")

    result = engineering_selection.rank_materials(
        owner_id="owner-1",
        workspace_id="cad",
        property_requirements={
            "yield_strength": {"min": 300, "unit": "MPa"},
            "density": {"max": 8.0, "unit": "g/cm3"},
        },
    )
    assert result["materials_considered"] == 1
    assert result["recommendations"][0]["material_id"] == approved["material_id"]
    assert result["recommendations"][0]["eligible"] is True
    assert pending["material_id"] not in str(result)
    assert other_owner["material_id"] not in str(result)
    assert result["unit_conversion_performed"] is False


def test_material_ranking_explains_missing_mismatched_and_out_of_range_properties(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    item = _register_material(
        owner_id="owner-1", workspace_id="cad", reviewer_id="reviewer-1",
        name="Example Aluminum", grade="AL-A",
        properties={
            "yield_strength": {"value": 250, "unit": "MPa"},
            "density": {"value": 2.7, "unit": "g/cm3"},
        },
    )
    _approve(item, owner_id="owner-1", workspace_id="cad", reviewer_id="reviewer-1")
    result = engineering_selection.rank_materials(
        owner_id="owner-1", workspace_id="cad",
        property_requirements={
            "yield_strength": {"min": 300, "unit": "MPa"},
            "density": {"max": 3.0, "unit": "kg/m3"},
            "elastic_modulus": {"min": 1, "unit": "GPa"},
        },
    )
    candidate = result["recommendations"][0]
    assert candidate["eligible"] is False
    assert candidate["out_of_range_properties"] == ["yield_strength"]
    assert candidate["unit_mismatches"] == ["density"]
    assert candidate["missing_properties"] == ["elastic_modulus"]


@pytest.mark.parametrize(
    "requirements",
    [
        {},
        {"yield_strength": {"min": 1}},
        {"yield_strength": {"min": True, "unit": "MPa"}},
        {"yield_strength": {"min": 10, "max": 1, "unit": "MPa"}},
        {"yield_strength": {"min": float("inf"), "unit": "MPa"}},
    ],
)
def test_material_ranking_rejects_invalid_requirements(requirements):
    with pytest.raises(ValueError):
        engineering_selection.rank_materials(
            owner_id="owner-1", workspace_id="cad",
            property_requirements=requirements,
        )


def test_process_ranking_reports_required_input_coverage_without_execution():
    result = engineering_selection.rank_processes(
        input_manifest={
            "part_geometry": "bracket.step",
            "stock_geometry": "stock.step",
            "material": "Al 6061",
            "machine_profile": "3_axis",
            "tooling": ["endmill"],
        },
        process_ids=["cnc_machining", "injection_molding"],
    )
    assert result["recommendations"][0]["process_id"] == "cnc_machining"
    cnc = result["recommendations"][0]
    assert cnc["eligible"] is True
    injection = result["recommendations"][1]
    assert injection["eligible"] is False
    assert "mold_concept" in injection["missing_inputs"]
    assert result["physical_execution_performed"] is False


def test_process_ranking_rejects_unknown_or_duplicate_process_ids():
    with pytest.raises(ValueError, match="Unknown process_ids"):
        engineering_selection.rank_processes(input_manifest={}, process_ids=["not-a-process"])
    with pytest.raises(ValueError, match="unique"):
        engineering_selection.rank_processes(
            input_manifest={}, process_ids=["cnc_machining", "cnc_machining"]
        )


def test_tool_ranking_only_marks_enabled_validated_registered_tool_as_ready(monkeypatch):
    def fake_get_tool(tool_id):
        if tool_id != "freecad":
            return None
        return {
            "tool_id": "freecad",
            "name": "FreeCAD",
            "enabled": True,
            "validation_status": "path_verified",
            "license_type": "open_source",
            "capabilities": ["cad", "geometry"],
        }

    monkeypatch.setattr(tool_registry, "get_tool", fake_get_tool)
    result = engineering_selection.rank_tools(
        process_id="injection_molding",
        required_capabilities=["cad", "geometry"],
    )
    candidate = next(item for item in result["recommendations"] if item["tool_id"] == "freecad")
    assert candidate["eligible"] is True
    assert candidate["status"] == "ready"
    assert result["tool_execution_performed"] is False
    assert result["machine_start_allowed"] is False


def test_tool_ranking_never_treats_unvalidated_tool_as_eligible(monkeypatch):
    monkeypatch.setattr(
        tool_registry,
        "get_tool",
        lambda tool_id: {
            "tool_id": tool_id, "name": tool_id, "enabled": False,
            "validation_status": "unverified", "license_type": "unknown",
            "capabilities": ["cad"],
        } if tool_id == "freecad" else None,
    )
    result = engineering_selection.rank_tools(process_id="injection_molding")
    candidate = next(item for item in result["recommendations"] if item["tool_id"] == "freecad")
    assert candidate["eligible"] is False
    assert candidate["status"] == "not_enabled_and_validated"
