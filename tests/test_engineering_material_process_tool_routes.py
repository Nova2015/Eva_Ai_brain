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
