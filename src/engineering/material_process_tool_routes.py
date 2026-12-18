"""Authenticated API routes for material, process, and tooling decision support."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth_dependency import get_user_id
from . import material_process_tool_selection as selection
from .cnc_cutting_calculator import (\n    calculate_cnc_cutting_parameters,\n    calculate_cnc_tool_life_and_cutting_force,\n)


router = APIRouter(prefix="/material-process-tool", tags=["Engineering Selection"])


class MaterialSelectionRequest(BaseModel):
    workspace_id: str
    criteria: dict[str, Any]


class ProcessSelectionRequest(BaseModel):
    part_requirements: dict[str, Any] = Field(default_factory=dict)
    candidate_process_ids: list[str] | None = None


class ToolSelectionRequest(BaseModel):
    process_id: str
    required_capabilities: list[str] = Field(default_factory=list)


class ToolDesignScreenRequest(BaseModel):
    tool_family: str
    design_inputs: dict[str, Any] = Field(default_factory=dict)


class CNCCuttingCalculationRequest(BaseModel):
    inputs: dict[str, Any]


def _owner(user_id: str) -> str:
    if not user_id or user_id == "anonymous":
        raise HTTPException(status_code=401, detail="Authentication required")
    return user_id


@router.get("/catalog")
def get_selection_catalog(user_id: str = Depends(get_user_id)):
    _owner(user_id)
    return {"ok": True, "catalog": selection.list_selection_catalog()}


@router.post("/materials/select")
def select_material_candidates(
    req: MaterialSelectionRequest,
    user_id: str = Depends(get_user_id),
):
    owner_id = _owner(user_id)
    try:
        result = selection.select_materials(
            req.criteria,
            owner_id=owner_id,
            workspace_id=req.workspace_id,
            actor_id=owner_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "selection": result}


@router.post("/processes/select")
def select_process_candidates(
    req: ProcessSelectionRequest,
    user_id: str = Depends(get_user_id),
):
    _owner(user_id)
    try:
        result = selection.select_processes(
            req.part_requirements,
            candidate_process_ids=req.candidate_process_ids,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "selection": result}


@router.post("/tools/select")
def select_tool_candidates(
    req: ToolSelectionRequest,
    user_id: str = Depends(get_user_id),
):
    _owner(user_id)
    try:
        result = selection.select_tools(
            req.process_id,
            required_capabilities=req.required_capabilities,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "selection": result}


@router.post("/tool-design/screen")
def screen_tool_design_inputs(
    req: ToolDesignScreenRequest,
    user_id: str = Depends(get_user_id),
):
    _owner(user_id)
    try:
        result = selection.screen_tool_design(req.tool_family, req.design_inputs)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "screening": result}


@router.post("/cnc/cutting/calculate")
def calculate_cnc_cutting(
    req: CNCCuttingCalculationRequest,
    user_id: str = Depends(get_user_id),
):
    _owner(user_id)
    try:
        result = calculate_cnc_cutting_parameters(req.inputs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "calculation": result}



class CNCToolLifeForceRequest(BaseModel):
    inputs: dict[str, Any]


@router.post("/cnc/tool-life-force/calculate")
def calculate_cnc_tool_life_force(
    req: CNCToolLifeForceRequest,
    user_id: str = Depends(get_user_id),
):
    _owner(user_id)
    try:
        result = calculate_cnc_tool_life_and_cutting_force(req.inputs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "assessment": result}
