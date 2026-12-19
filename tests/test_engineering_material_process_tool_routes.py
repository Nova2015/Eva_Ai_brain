import pytest
from fastapi import HTTPException

from src.engineering import material_process_tool_routes as api


def test_selection_catalog_requires_authentication():
    with pytest.raises(HTTPException) as error:
        api.get_selection_catalog(user_id="anonymous")
    assert error.value.status_code == 401


def test_process_and_tool_selection_routes_are_advisory():
    process = api.select_process_candidates(
        api.ProcessSelectionRequest(
            part_requirements={"part_geometry": "EVA-DATA-1", "material": "EVA-MAT-1"},
            candidate_process_ids=["cnc_machining", "sheet_metal_stamping"],
        ),
        user_id="owner-1",
    )
    assert process["ok"] is True
    assert process["selection"]["engineering_approval_granted"] is False

    tools = api.select_tool_candidates(
        api.ToolSelectionRequest(
            process_id="cnc_machining",
            required_capabilities=["3_axis_cam"],
        ),
        user_id="owner-1",
    )
    assert tools["ok"] is True
    assert tools["selection"]["execution_performed"] is False


def test_tool_design_route_does_not_generate_geometry():
    result = api.screen_tool_design_inputs(
        api.ToolDesignScreenRequest(
            tool_family="fixture",
            design_inputs={"part_geometry_data_id": "EVA-DATA-1"},
        ),
        user_id="owner-1",
    )
    assert result["ok"] is True
    assert result["screening"]["status"] == "incomplete"
    assert result["screening"]["design_generated"] is False


def test_selection_routes_reject_unknown_process_and_tool_family():
    with pytest.raises(HTTPException) as process_error:
        api.select_tool_candidates(
            api.ToolSelectionRequest(process_id="unknown_process"),
            user_id="owner-1",
        )
    assert process_error.value.status_code == 404

    with pytest.raises(HTTPException) as tool_error:
        api.screen_tool_design_inputs(
            api.ToolDesignScreenRequest(tool_family="unknown_tool", design_inputs={}),
            user_id="owner-1",
        )
    assert tool_error.value.status_code == 404


def test_cnc_cutting_calculation_route_is_authenticated_and_advisory():
    with pytest.raises(HTTPException) as error:
        api.calculate_cnc_cutting(
            api.CNCCuttingCalculationRequest(inputs={}),
            user_id="anonymous",
        )
    assert error.value.status_code == 401

    result = api.calculate_cnc_cutting(
        api.CNCCuttingCalculationRequest(inputs={
            "operation": "milling",
            "cutting_speed_m_min": 100,
            "cutter_diameter_mm": 10,
            "flute_count": 4,
            "feed_per_tooth_mm": 0.05,
            "axial_depth_mm": 2,
            "radial_width_mm": 5,
            "specific_cutting_force_n_mm2": 1800,
            "cutting_data_source": "supplier-datasheet:example",
            "machine_efficiency": 0.8,
        }),
        user_id="owner-1",
    )
    assert result["ok"] is True
    assert result["calculation"]["results"]["spindle_speed_rpm"] > 0
    assert result["calculation"]["machine_execution_performed"] is False


def test_cnc_cutting_calculation_route_rejects_invalid_inputs():
    with pytest.raises(HTTPException) as error:
        api.calculate_cnc_cutting(
            api.CNCCuttingCalculationRequest(inputs={"operation": "milling"}),
            user_id="owner-1",
        )
    assert error.value.status_code == 400



def test_cnc_tool_life_force_route_is_authenticated_and_advisory():
    request = api.CNCToolLifeForceRequest(inputs={
        "operation": "turning",
        "cutting_speed_m_min": 100,
        "workpiece_diameter_mm": 40,
        "feed_per_rev_mm_rev": 0.2,
        "depth_of_cut_mm": 1,
        "specific_cutting_force_n_mm2": 1800,
        "cutting_data_source": "supplier-cutting-data:grade-x",
        "machine_efficiency": 0.8,
        "taylor_tool_life_constant_m_min": 300,
        "taylor_exponent": 0.25,
        "tool_life_data_source": "tool-maker-test-report:grade-x",
    })
    with pytest.raises(HTTPException) as error:
        api.calculate_cnc_tool_life_force(request, user_id="anonymous")
    assert error.value.status_code == 401

    result = api.calculate_cnc_tool_life_force(request, user_id="owner-1")
    assert result["ok"] is True
    assert result["assessment"]["tool_life"]["estimated_minutes"] == pytest.approx(81.0)
    assert result["assessment"]["machine_execution_performed"] is False


def test_cnc_tool_life_force_route_rejects_invalid_data():
    with pytest.raises(HTTPException) as error:
        api.calculate_cnc_tool_life_force(
            api.CNCToolLifeForceRequest(inputs={"operation": "turning"}),
            user_id="owner-1",
        )
    assert error.value.status_code == 400
