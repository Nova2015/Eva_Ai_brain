"""Authenticated API for EVA engineering tools and governed local CAD execution.

Machine start is prohibited. CAD and FEA solver execution is separately approval-gated. FreeCAD execution is restricted to approved local CLI macros.
"""
from typing import Any, Optional, Union
import subprocess

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt

StrictNumber = Union[StrictFloat, StrictInt]

from ..auth_dependency import get_user_id
from . import execution_adapters, report, blender_adapter, calculix_adapter, calculix_execution, calculix_mesh_converter, blow_molding_dfm, cnc_machining_dfm, compression_molding_dfm, rim_rtm_dfm, thermoforming_dfm, dfm, execution_policy, freecad_adapter, gmsh_adapter, job_manager, manufacturing, materials, manufacturing_problem_diagnosis, mcp_gateway, runner_leases, tolerance_analysis, tool_registry, validation_service, workflow_engine


router = APIRouter(prefix="/engineering", tags=["Engineering Suite"])

from .topology_routes import router as topology_router
from .material_process_tool_routes import router as material_process_tool_router
router.include_router(material_process_tool_router)


def _authenticated(user_id: str) -> str:
    if not user_id or user_id == "anonymous":
        raise HTTPException(status_code=401, detail="Authentication required")
    return user_id


def _model_payload(model: BaseModel) -> dict[str, Any]:
    model_dump = getattr(model, "model_dump", None)
    return model_dump() if callable(model_dump) else model.dict()


class ToolValidationRequest(BaseModel):
    executable_path: str
    version: Optional[str] = None


class ToolEnableRequest(BaseModel):
    enabled: StrictBool
    approved: StrictBool
    license_confirmed: StrictBool = False


class ToolRegistrationRequest(BaseModel):
    tool_id: str
    name: str
    category: str
    integration_type: str
    license_type: str
    capabilities: list[str]
    notes: str = ""
    executable_candidates: list[str] = Field(default_factory=list)


class EngineeringJobRequest(BaseModel):
    job_type: str
    tool_id: str
    workspace_id: str
    machine_id: str
    input_manifest: dict[str, Any] = Field(default_factory=dict)
    data_id: Optional[str] = None
    classification: str = "private"
    workflow_id: Optional[str] = None
    step_id: Optional[str] = None
    requires_approval: StrictBool = True


class JobApprovalRequest(BaseModel):
    approved: StrictBool


class ExecutionApprovalRevokeRequest(BaseModel):
    workspace_id: str


class ExecutionApprovalAuditRecoveryRequest(BaseModel):
    workspace_id: str



class JobClaimRequest(BaseModel):
    machine_id: str
    runner_id: str
    lease_seconds: StrictInt = 60


class JobHeartbeatRequest(BaseModel):
    machine_id: str
    runner_id: str
    lease_token: str
    lease_seconds: StrictInt = 60


class JobRecoveryRequest(BaseModel):
    machine_id: str


class JobCompletionRequest(BaseModel):
    machine_id: str
    runner_id: str
    lease_token: str
    output_manifest: dict[str, Any] = Field(default_factory=dict)


class JobFailureRequest(BaseModel):
    error: str


class WorkflowInstantiateRequest(BaseModel):
    workspace_id: str
    machine_id: str
    data_id: Optional[str] = None
    input_manifest: dict[str, Any] = Field(default_factory=dict)


class MCPToolRegistrationRequest(BaseModel):
    tool_name: str
    description: str = ""
    source_reviewed: StrictBool
    approved: StrictBool


class MCPToolEnableRequest(BaseModel):
    enabled: StrictBool
    approved: StrictBool


class MCPAuthorizationRequest(BaseModel):
    server_id: str
    tool_name: str
    workspace_id: str
    data_id: str
    action: str


class ManufacturingValidationRequest(BaseModel):
    input_manifest: dict[str, Any] = Field(default_factory=dict)
    machine_start_requested: StrictBool = False
    preflight_tools: StrictBool = False


class ToleranceStackRequest(BaseModel):
    dimensions: list[dict[str, Any]]
    unit: str = "mm"


class ClearanceFitRequest(BaseModel):
    hole_nominal: StrictNumber
    hole_plus_tolerance: StrictNumber
    hole_minus_tolerance: StrictNumber
    shaft_nominal: StrictNumber
    shaft_plus_tolerance: StrictNumber
    shaft_minus_tolerance: StrictNumber
    unit: str = "mm"


class FreeCADMacroRequest(BaseModel):
    operations: list[dict[str, Any]]
    workspace_id: str
    document_name: str = "EVA_Engineering_Model"
    input_unit: str = "mm"
    display_unit: str = "mm"
    approved: StrictBool


class FreeCADExecutionApprovalRequest(BaseModel):
    macro_data_id: str
    workspace_id: str
    approved: StrictBool


class FreeCADExecuteRequest(BaseModel):
    macro_data_id: str
    workspace_id: str
    approval_id: str
    timeout_seconds: StrictInt = 300


class BlenderScriptRequest(BaseModel):
    operations: list[dict[str, Any]]
    workspace_id: str
    scene_name: str = "EVA_Engineering_Scene"
    approved: StrictBool


class MaterialRegistrationRequest(BaseModel):
    name: str
    family: str
    grade: str
    source_reference: str
    properties: dict[str, Any]
    reviewer_id: str
    manufacturer: str = ""


class GovernedDataValidationRequest(BaseModel):
    workspace_id: str


class InjectionMoldingDFMRequest(BaseModel):
    material_id: str
    workspace_id: str
    analysis: dict[str, Any]
    rules: Optional[dict[str, Any]] = None


class BlowMoldingDFMRequest(BaseModel):
    material_id: str
    workspace_id: str
    analysis: dict[str, Any]
    rules: Optional[dict[str, Any]] = None


class ThermoformingDFMRequest(BaseModel):
    material_id: str
    workspace_id: str
    analysis: dict[str, Any]
    rules: Optional[dict[str, Any]] = None


class CompressionMoldingDFMRequest(BaseModel):
    material_id: str
    workspace_id: str
    analysis: dict[str, Any]
    rules: Optional[dict[str, Any]] = None


class RIMRTMDFMRequest(BaseModel):
    material_id: str
    workspace_id: str
    analysis: dict[str, Any]
    rules: Optional[dict[str, Any]] = None


class CNCMachiningDFMRequest(BaseModel):
    material_id: str
    workspace_id: str
    analysis: dict[str, Any]
    rules: Optional[dict[str, Any]] = None

class ManufacturingProblemDiagnosisRequest(BaseModel):
    process_id: str
    defect_code: str
    workspace_id: str
    observed_evidence: list[str]
    refuted_evidence: list[str] = Field(default_factory=list)


class GmshMeshScriptRequest(BaseModel):
    data_id: str
    workspace_id: str
    mesh_size_min_mm: StrictNumber
    mesh_size_max_mm: StrictNumber
    algorithm_3d: StrictInt = 10
    element_order: StrictInt = 1
    approved: StrictBool


class CalculixStaticDeckRequest(BaseModel):
    model_name: str
    nodes: list[dict[str, Any]]
    elements: list[dict[str, Any]]
    element_type: str
    material_id: str
    workspace_id: str
    boundary_conditions: list[dict[str, Any]]
    concentrated_loads: list[dict[str, Any]]
    approved: StrictBool


class CalculixMeshConversionRequest(BaseModel):
    mesh_data_id: str
    model_name: str
    material_id: str
    workspace_id: str
    boundary_conditions: list[dict[str, Any]]
    concentrated_loads: list[dict[str, Any]]
    unit_system: str
    approved: StrictBool


class CalculixDeckPreparationApprovalRequest(BaseModel):
    mesh_data_id: str
    model_name: str
    material_id: str
    workspace_id: str
    boundary_conditions: list[dict[str, Any]]
    concentrated_loads: list[dict[str, Any]]
    unit_system: str
    approved: StrictBool


class CalculixDeckPreparationRequest(BaseModel):
    mesh_data_id: str
    model_name: str
    material_id: str
    workspace_id: str
    boundary_conditions: list[dict[str, Any]]
    concentrated_loads: list[dict[str, Any]]
    unit_system: str
    approval_id: str


class GmshStageRequest(BaseModel):
    script_data_id: str
    source_data_id: str
    workspace_id: str

class CalculixStageRequest(BaseModel):
    deck_data_id: str
    workspace_id: str


class CalculixExecutionPermissionApprovalRequest(BaseModel):
    deck_data_id: str
    workspace_id: str
    approved: StrictBool


class CalculixExecutionPermissionGrantRequest(BaseModel):
    deck_data_id: str
    workspace_id: str
    approval_id: str


class CalculixExecutionApprovalRequest(BaseModel):
    job_id: str
    deck_data_id: str
    workspace_id: str
    image_digest: str
    approved: StrictBool


class CalculixExecuteRequest(BaseModel):
    job_id: str
    deck_data_id: str
    workspace_id: str
    image_digest: str
    approval_id: str
    timeout_seconds: StrictInt = 1800



class GmshExecutionApprovalRequest(BaseModel):
    job_id: str
    script_data_id: str
    source_data_id: str
    workspace_id: str
    image_digest: str
    approved: StrictBool


class GmshExecuteRequest(BaseModel):
    job_id: str
    script_data_id: str
    source_data_id: str
    workspace_id: str
    image_digest: str
    approval_id: str
    timeout_seconds: StrictInt = 900


class TopologyOptimizationApprovalRequest(BaseModel):
    request_data_id: str
    workspace_id: str
    approved: StrictBool


class TopologyOptimizationExecuteRequest(BaseModel):
    request_data_id: str
    workspace_id: str
    approval_id: str


class MaterialApprovalRequest(BaseModel):
    approved: StrictBool


class MaterialRejectionRequest(BaseModel):
    reason: str


@router.post("/execution-approvals/{approval_id}/revoke")
def engineering_revoke_execution_approval(
    approval_id: str,
    req: ExecutionApprovalRevokeRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = execution_policy.revoke_execution_approval(
            approval_id, owner_id=actor_id, workspace_id=req.workspace_id,
            actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Execution approval not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "approval": result}


@router.get("/tools")
def engineering_tools(
    category: Optional[str] = None,
    enabled_only: StrictBool = False,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    return {"ok": True, "tools": tool_registry.list_tools(
        category=category, enabled_only=enabled_only
    )}


@router.get("/tools/{tool_id}")
def engineering_tool_detail(
    tool_id: str,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    tool = tool_registry.get_tool(tool_id)
    if tool is None:
        raise HTTPException(status_code=404, detail="Engineering tool not found")
    return {"ok": True, "tool": tool}


@router.post("/tools")
def engineering_register_tool(
    req: ToolRegistrationRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        tool = tool_registry.register_tool(
            **_model_payload(req), actor_id=actor_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=409, detail=f"Tool registration failed: {type(exc).__name__}")
    return {"ok": True, "tool": tool}


@router.post("/tools/{tool_id}/validate")
def engineering_validate_tool(
    tool_id: str,
    req: ToolValidationRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        tool = tool_registry.validate_tool_installation(
            tool_id,
            executable_path=req.executable_path,
            actor_id=actor_id,
            version=req.version,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering tool not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "tool": tool, "execution_performed": False}


@router.post("/tools/{tool_id}/enable")
def engineering_enable_tool(
    tool_id: str,
    req: ToolEnableRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        tool = tool_registry.set_tool_enabled(
            tool_id,
            enabled=req.enabled,
            actor_id=actor_id,
            approved=req.approved,
            license_confirmed=req.license_confirmed,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering tool not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {
        "ok": True,
        "tool": tool,
        "execution_performed": False,
        "machine_started": False,
    }


@router.post("/jobs")
def engineering_create_job(
    req: EngineeringJobRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        job = job_manager.create_job(
            **_model_payload(req), owner_id=actor_id, actor_id=actor_id
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "job": job, "execution_performed": False}


@router.get("/jobs")
def engineering_list_jobs(
    workspace_id: str,
    status: Optional[str] = None,
    user_id: str = Depends(get_user_id),
):
    owner_id = _authenticated(user_id)
    return {
        "ok": True,
        "jobs": job_manager.list_jobs(
            owner_id=owner_id, workspace_id=workspace_id, status=status
        ),
    }


@router.get("/jobs/{job_id}")
def engineering_get_job(
    job_id: str,
    workspace_id: str,
    user_id: str = Depends(get_user_id),
):
    owner_id = _authenticated(user_id)
    job = job_manager.get_job(job_id, owner_id=owner_id, workspace_id=workspace_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Engineering job not found")
    return {"ok": True, "job": job}


@router.post("/jobs/{job_id}/approve")
def engineering_approve_job(
    job_id: str,
    workspace_id: str,
    req: JobApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        job = job_manager.approve_job(
            job_id, owner_id=actor_id, workspace_id=workspace_id,
            actor_id=actor_id, approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering job not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "job": job, "execution_performed": False}


@router.post("/jobs/{job_id}/claim")
def engineering_claim_job(
    job_id: str,
    workspace_id: str,
    req: JobClaimRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        claim = runner_leases.claim_runner_job(
            job_id, owner_id=actor_id, workspace_id=workspace_id,
            machine_id=req.machine_id, runner_id=req.runner_id,
            actor_id=actor_id, lease_seconds=req.lease_seconds,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering job not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {
        "ok": True, **claim, "execution_performed": False,
        "machine_started": False, "machine_failover": False,
    }


@router.post("/jobs/{job_id}/heartbeat")
def engineering_heartbeat_job(
    job_id: str,
    workspace_id: str,
    req: JobHeartbeatRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = runner_leases.heartbeat_runner_job(
            job_id, owner_id=actor_id, workspace_id=workspace_id,
            machine_id=req.machine_id, runner_id=req.runner_id,
            lease_token=req.lease_token, actor_id=actor_id,
            lease_seconds=req.lease_seconds,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering job not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, **result, "execution_performed": False}


@router.post("/jobs/{job_id}/recover")
def engineering_recover_job(
    job_id: str,
    workspace_id: str,
    req: JobRecoveryRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        job = runner_leases.recover_expired_runner_job(
            job_id, owner_id=actor_id, workspace_id=workspace_id,
            machine_id=req.machine_id, actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering job not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "job": job, "execution_performed": False}


@router.post("/jobs/{job_id}/complete")
def engineering_complete_job(
    job_id: str,
    workspace_id: str,
    req: JobCompletionRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        verify_dir = job_manager.resolve_job_artifact_dir(
            job_id, owner_id=actor_id, workspace_id=workspace_id
        )
        job = runner_leases.complete_runner_job(
            job_id, owner_id=actor_id, workspace_id=workspace_id,
            machine_id=req.machine_id, runner_id=req.runner_id,
            lease_token=req.lease_token, actor_id=actor_id,
            output_manifest=req.output_manifest, verify_dir=verify_dir,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering job not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "job": job, "execution_performed": False}


@router.post("/jobs/{job_id}/fail")
def engineering_fail_job(
    job_id: str,
    workspace_id: str,
    req: JobFailureRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        job = job_manager.fail_job(
            job_id, owner_id=actor_id, workspace_id=workspace_id,
            actor_id=actor_id, error=req.error,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering job not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "job": job, "execution_performed": False}


@router.get("/execution-adapters")
def engineering_execution_adapters(user_id: str = Depends(get_user_id)):
    _authenticated(user_id)
    return {
        "adapters": execution_adapters.list_execution_adapters(),
        "execution_enabled": False,
        "machine_start_allowed": False,
    }


@router.get("/workflows")
def engineering_workflows(user_id: str = Depends(get_user_id)):
    _authenticated(user_id)
    return {"ok": True, "workflows": workflow_engine.list_workflows()}


@router.get("/workflows/{workflow_id}")
def engineering_workflow_detail(
    workflow_id: str,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    try:
        return {"ok": True, "workflow": workflow_engine.get_workflow(workflow_id)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering workflow not found")


@router.post("/workflows/{workflow_id}/validate")
def engineering_validate_workflow(
    workflow_id: str,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    try:
        result = workflow_engine.validate_workflow(workflow_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering workflow not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "validation": result, "execution_performed": False}


@router.get("/workflows/{workflow_id}/readiness")
def engineering_workflow_readiness(
    workflow_id: str,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    try:
        result = workflow_engine.assess_workflow_readiness(workflow_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering workflow not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "readiness": result}


@router.get("/workflows/runs/{workflow_run_id}")
def engineering_workflow_run_status(
    workflow_run_id: str,
    workflow_id: str,
    workspace_id: str,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = workflow_engine.get_workflow_run_status(
            workflow_id, workflow_run_id,
            owner_id=actor_id, workspace_id=workspace_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering workflow run not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "workflow_run": result}


@router.post("/workflows/{workflow_id}/instantiate")
def engineering_instantiate_workflow(
    workflow_id: str,
    req: WorkflowInstantiateRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = workflow_engine.instantiate_workflow(
            workflow_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            machine_id=req.machine_id,
            actor_id=actor_id,
            data_id=req.data_id,
            input_manifest=req.input_manifest,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Engineering workflow or tool not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "workflow": result, "execution_performed": False}


@router.get("/mcp/tools")
def engineering_mcp_tools(
    server_id: Optional[str] = None,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    return {"ok": True, "tools": mcp_gateway.list_mcp_tools(server_id)}


@router.post("/mcp/servers/{server_id}/tools")
def engineering_register_mcp_tool(
    server_id: str,
    req: MCPToolRegistrationRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        item = mcp_gateway.register_mcp_tool(
            server_id, req.tool_name, actor_id=actor_id,
            description=req.description,
            source_reviewed=req.source_reviewed,
            approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP server not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "tool": item, "execution_performed": False}


@router.post("/mcp/servers/{server_id}/tools/{tool_name}/enable")
def engineering_enable_mcp_tool(
    server_id: str,
    tool_name: str,
    req: MCPToolEnableRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        item = mcp_gateway.set_mcp_tool_enabled(
            server_id, tool_name, enabled=req.enabled,
            actor_id=actor_id, approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP tool not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "tool": item, "execution_performed": False}


@router.post("/mcp/authorize")
def engineering_authorize_mcp_call(
    req: MCPAuthorizationRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = mcp_gateway.authorize_mcp_call(
            req.server_id, req.tool_name, actor_id=actor_id,
            workspace_id=req.workspace_id, data_id=req.data_id, action=req.action,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP tool or governed data not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "authorization": result, "execution_performed": False}


@router.get("/mcp/audit")
def engineering_mcp_audit(
    workspace_id: str,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    return {
        "ok": True,
        "events": mcp_gateway.list_mcp_audit(
            actor_id=actor_id, workspace_id=workspace_id
        ),
    }


@router.get("/manufacturing/processes")
def engineering_manufacturing_processes(
    category: Optional[str] = None,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    return {"ok": True, "processes": manufacturing.list_processes(category)}


@router.get("/manufacturing/processes/{process_id}")
def engineering_manufacturing_process_detail(
    process_id: str,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    try:
        return {"ok": True, "process": manufacturing.get_process(process_id)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Manufacturing process not found")


@router.post("/manufacturing/processes/{process_id}/validate")
def engineering_validate_manufacturing_process(
    process_id: str,
    req: ManufacturingValidationRequest,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    try:
        result = manufacturing.validate_process_request(
            process_id,
            input_manifest=req.input_manifest,
            machine_start_requested=req.machine_start_requested,
            preflight_tools=req.preflight_tools,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Manufacturing process not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "validation": result, "physical_execution_performed": False}


@router.post("/tolerance/stack")
def engineering_tolerance_stack(
    req: ToleranceStackRequest,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    try:
        result = tolerance_analysis.calculate_tolerance_stack(
            req.dimensions, unit=req.unit
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "analysis": result, "engineering_approval": "not_granted"}


@router.post("/tolerance/fit")
def engineering_clearance_fit(
    req: ClearanceFitRequest,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    try:
        result = tolerance_analysis.evaluate_clearance_fit(
            hole_nominal=req.hole_nominal,
            hole_plus_tolerance=req.hole_plus_tolerance,
            hole_minus_tolerance=req.hole_minus_tolerance,
            shaft_nominal=req.shaft_nominal,
            shaft_plus_tolerance=req.shaft_plus_tolerance,
            shaft_minus_tolerance=req.shaft_minus_tolerance,
            unit=req.unit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "analysis": result, "engineering_approval": "not_granted"}


@router.post("/cad/freecad/macro")
def engineering_build_freecad_macro(
    req: FreeCADMacroRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        manifest = freecad_adapter.build_freecad_macro(
            req.operations,
            document_name=req.document_name,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            approved=req.approved,
            input_unit=req.input_unit,
            display_unit=req.display_unit,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True,
        "macro": manifest,
        "execution_performed": False,
        "machine_started": False,
    }


@router.post("/cad/freecad/approve")
def engineering_approve_freecad_execution(
    req: FreeCADExecutionApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        identity = execution_policy.build_freecad_execution_identity(
            req.macro_data_id, owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
        )
        approval = execution_policy.approve_execution(
            req.macro_data_id, tool_id="freecad", owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
            approved=req.approved, execution_identity=identity,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed FreeCAD macro not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True, "approval": approval, "execution_identity": identity,
        "execution_performed": False, "machine_started": False,
    }


@router.post("/cad/freecad/execute")
def engineering_execute_freecad_macro(
    req: FreeCADExecuteRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = execution_policy.run_freecad_macro(
            req.macro_data_id, approval_id=req.approval_id,
            owner_id=actor_id, workspace_id=req.workspace_id,
            actor_id=actor_id, timeout_seconds=req.timeout_seconds,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed FreeCAD macro not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except execution_policy.subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="FreeCAD CLI execution timed out; process was stopped")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"FreeCAD CLI launch failed: {type(exc).__name__}")
    return {"ok": True, "result": result}


@router.post("/3d/blender/script")
def engineering_build_blender_script(
    req: BlenderScriptRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        manifest = blender_adapter.build_blender_script(
            req.operations,
            scene_name=req.scene_name,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            approved=req.approved,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True,
        "script": manifest,
        "execution_performed": False,
        "machine_started": False,
    }


@router.get("/materials")
def engineering_materials(
    workspace_id: str,
    status: Optional[str] = None,
    user_id: str = Depends(get_user_id),
):
    owner_id = _authenticated(user_id)
    return {
        "ok": True,
        "materials": materials.list_materials(
            owner_id=owner_id, workspace_id=workspace_id, status=status
        ),
    }


@router.post("/materials")
def engineering_register_material(
    workspace_id: str,
    req: MaterialRegistrationRequest,
    user_id: str = Depends(get_user_id),
):
    owner_id = _authenticated(user_id)
    try:
        item = materials.register_material(
            **_model_payload(req),
            owner_id=owner_id,
            workspace_id=workspace_id,
            actor_id=owner_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "material": item, "status": "pending_review"}


@router.get("/materials/{material_id}")
def engineering_material_detail(
    material_id: str,
    workspace_id: str,
    user_id: str = Depends(get_user_id),
):
    owner_id = _authenticated(user_id)
    item = materials.get_material(
        material_id, owner_id=owner_id, workspace_id=workspace_id
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Material not found")
    return {"ok": True, "material": item}


@router.get("/materials/{material_id}/audit")
def engineering_material_audit(
    material_id: str,
    workspace_id: str,
    user_id: str = Depends(get_user_id),
):
    owner_id = _authenticated(user_id)
    try:
        events = materials.list_material_audit(
            material_id, owner_id=owner_id, workspace_id=workspace_id
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Material not found")
    return {"ok": True, "material_id": material_id, "events": events}


@router.get("/materials/review-queue")
def engineering_material_review_queue(
    workspace_id: str,
    user_id: str = Depends(get_user_id),
):
    reviewer_id = _authenticated(user_id)
    return {
        "ok": True,
        "materials": materials.list_materials_for_reviewer(
            reviewer_id=reviewer_id, workspace_id=workspace_id
        ),
    }


@router.post("/materials/{material_id}/approve")
def engineering_approve_material(
    material_id: str,
    workspace_id: str,
    req: MaterialApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    reviewer_id = _authenticated(user_id)
    assigned = materials.list_materials_for_reviewer(
        reviewer_id=reviewer_id, workspace_id=workspace_id
    )
    material = next((item for item in assigned if item["material_id"] == material_id), None)
    if material is None:
        raise HTTPException(status_code=404, detail="Assigned material review item not found")
    try:
        result = materials.approve_material(
            material_id, owner_id=material["owner_id"], workspace_id=workspace_id,
            actor_id=reviewer_id, approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Material review item no longer exists")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return {"ok": True, "material": result, "status": result["status"]}


@router.post("/materials/{material_id}/reject")
def engineering_reject_material(
    material_id: str,
    workspace_id: str,
    req: MaterialRejectionRequest,
    user_id: str = Depends(get_user_id),
):
    reviewer_id = _authenticated(user_id)
    assigned = materials.list_materials_for_reviewer(
        reviewer_id=reviewer_id, workspace_id=workspace_id
    )
    material = next((item for item in assigned if item["material_id"] == material_id), None)
    if material is None:
        raise HTTPException(status_code=404, detail="Assigned material review item not found")
    try:
        result = materials.reject_material(
            material_id, owner_id=material["owner_id"], workspace_id=workspace_id,
            actor_id=reviewer_id, reason=req.reason,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Material review item no longer exists")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return {"ok": True, "material": result, "status": result["status"]}


@router.post("/data/{data_id}/validate")
def engineering_validate_governed_data(
    data_id: str,
    req: GovernedDataValidationRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = validation_service.validate_governed_data(
            data_id, owner_id=actor_id, workspace_id=req.workspace_id, actor_id=actor_id
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed Data ID not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "result": result}


@router.post("/dfm/injection-molding/analyze")
def engineering_analyze_injection_molding_dfm(
    req: InjectionMoldingDFMRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = dfm.analyze_injection_molding_dfm(
            req.analysis,
            material_id=req.material_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            rules=req.rules,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Approved material record not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "dfm": result}


@router.post("/dfm/blow-molding/analyze")
def engineering_analyze_blow_molding_dfm(
    req: BlowMoldingDFMRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = blow_molding_dfm.analyze_blow_molding_dfm(
            req.analysis,
            material_id=req.material_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            rules=req.rules,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Approved material record not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "dfm": result}


@router.post("/dfm/thermoforming/analyze")
def engineering_analyze_thermoforming_dfm(
    req: ThermoformingDFMRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = thermoforming_dfm.analyze_thermoforming_dfm(
            req.analysis,
            material_id=req.material_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            rules=req.rules,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Approved material record not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "dfm": result}


@router.post("/dfm/compression-molding/analyze")
def engineering_analyze_compression_molding_dfm(
    req: CompressionMoldingDFMRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = compression_molding_dfm.analyze_compression_molding_dfm(
            req.analysis,
            material_id=req.material_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            rules=req.rules,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Approved material record not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "dfm": result}


@router.post("/dfm/rim-rtm/analyze")
def engineering_analyze_rim_rtm_dfm(
    req: RIMRTMDFMRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = rim_rtm_dfm.analyze_rim_rtm_dfm(
            req.analysis,
            material_id=req.material_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            rules=req.rules,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Approved material record not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "dfm": result}

@router.post("/dfm/cnc-machining/analyze")
def engineering_analyze_cnc_machining_dfm(
    req: CNCMachiningDFMRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = cnc_machining_dfm.analyze_cnc_machining_dfm(
            req.analysis,
            material_id=req.material_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            rules=req.rules,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Approved material record not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "dfm": result}


@router.get("/manufacturing/diagnosis/catalog")
def engineering_manufacturing_diagnosis_catalog(
    process_id: Optional[str] = None,
    user_id: str = Depends(get_user_id),
):
    _authenticated(user_id)
    try:
        return {
            "ok": True,
            "catalog": manufacturing_problem_diagnosis.list_diagnosis_catalog(process_id),
        }
    except KeyError:
        raise HTTPException(status_code=404, detail="Manufacturing process not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/manufacturing/diagnosis/analyze")
def engineering_diagnose_manufacturing_problem(
    req: ManufacturingProblemDiagnosisRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = manufacturing_problem_diagnosis.diagnose_manufacturing_problem(
            process_id=req.process_id,
            defect_code=req.defect_code,
            observed_evidence=req.observed_evidence,
            refuted_evidence=req.refuted_evidence,
            workspace_id=req.workspace_id,
            owner_id=actor_id,
            actor_id=actor_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "diagnosis": result}


@router.post("/mesh/gmsh/script")
def engineering_build_gmsh_mesh_script(
    req: GmshMeshScriptRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        manifest = gmsh_adapter.build_gmsh_mesh_script(
            data_id=req.data_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            mesh_size_min_mm=req.mesh_size_min_mm,
            mesh_size_max_mm=req.mesh_size_max_mm,
            algorithm_3d=req.algorithm_3d,
            element_order=req.element_order,
            approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed STEP Data ID not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True,
        "mesh_script": manifest,
        "mesh_generation_performed": False,
        "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }


@router.post("/mesh/gmsh/stage")
def engineering_stage_gmsh_job(
    req: GmshStageRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        staged = execution_policy.stage_gmsh_job(
            req.script_data_id, req.source_data_id,
            owner_id=actor_id, workspace_id=req.workspace_id, actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed Gmsh script or STEP Data ID not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {
        "ok": True,
        "staged_job": staged,
        "execution_performed": False,
        "engineering_approval": "not_granted",
    }


@router.post("/mesh/gmsh/approve")
def engineering_approve_gmsh_execution(
    req: GmshExecutionApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        staged = execution_policy.load_staged_gmsh_job(
            req.job_id, owner_id=actor_id, workspace_id=req.workspace_id,
            script_data_id=req.script_data_id, source_data_id=req.source_data_id,
        )
        identity = execution_policy.build_gmsh_execution_identity(
            staged, req.image_digest
        )
        approval = execution_policy.approve_execution(
            req.script_data_id, tool_id="gmsh", owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
            approved=req.approved, execution_identity=identity,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Staged Gmsh job or governed script not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True,
        "approval": approval,
        "execution_identity": identity,
        "execution_performed": False,
    }


@router.post("/mesh/gmsh/execute")
def engineering_execute_gmsh_job(
    req: GmshExecuteRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        staged = execution_policy.load_staged_gmsh_job(
            req.job_id, owner_id=actor_id, workspace_id=req.workspace_id,
            script_data_id=req.script_data_id, source_data_id=req.source_data_id,
        )
        result = execution_policy.run_gmsh_job(
            staged, image_digest=req.image_digest, approval_id=req.approval_id,
            script_data_id=req.script_data_id, owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
            timeout_seconds=req.timeout_seconds,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Staged Gmsh job or governed input not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc))
    except (RuntimeError, OSError) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True, "result": result, "machine_started": False}


@router.post("/fea/calculix/input-deck")
def engineering_build_calculix_deck(
    req: CalculixStaticDeckRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        payload = _model_payload(req)
        payload["owner_id"] = actor_id
        payload["actor_id"] = actor_id
        manifest = calculix_adapter.build_calculix_static_deck(**payload)
    except KeyError:
        raise HTTPException(status_code=404, detail="Approved material record not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True,
        "input_deck": manifest,
        "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }


@router.post("/fea/calculix/mesh-to-deck")
def engineering_convert_gmsh_mesh_to_calculix_deck(
    req: CalculixMeshConversionRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        manifest = calculix_mesh_converter.build_calculix_deck_from_gmsh_mesh(
            mesh_data_id=req.mesh_data_id,
            model_name=req.model_name,
            material_id=req.material_id,
            owner_id=actor_id,
            workspace_id=req.workspace_id,
            actor_id=actor_id,
            boundary_conditions=req.boundary_conditions,
            concentrated_loads=req.concentrated_loads,
            unit_system=req.unit_system,
            approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed Gmsh mesh or approved material not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True,
        "input_deck": manifest,
        "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }




@router.post("/fea/calculix/mesh-to-deck/approve")
def engineering_approve_calculix_deck_preparation(
    req: CalculixDeckPreparationApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        approval = calculix_mesh_converter.approve_calculix_deck_preparation(
            mesh_data_id=req.mesh_data_id, model_name=req.model_name,
            material_id=req.material_id, owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
            boundary_conditions=req.boundary_conditions,
            concentrated_loads=req.concentrated_loads,
            unit_system=req.unit_system, approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed Gmsh mesh or approved material not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True, "approval": approval,
        "deck_generated": False, "solver_execution_performed": False,
    }


@router.post("/fea/calculix/mesh-to-deck/prepare")
def engineering_run_approved_calculix_deck_preparation(
    req: CalculixDeckPreparationRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        manifest = calculix_mesh_converter.run_approved_calculix_deck_preparation(
            approval_id=req.approval_id, mesh_data_id=req.mesh_data_id,
            model_name=req.model_name, material_id=req.material_id,
            owner_id=actor_id, workspace_id=req.workspace_id, actor_id=actor_id,
            boundary_conditions=req.boundary_conditions,
            concentrated_loads=req.concentrated_loads,
            unit_system=req.unit_system,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed Gmsh mesh or approved material not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {
        "ok": True, "input_deck": manifest,
        "deck_generated": True, "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }


@router.post("/fea/calculix/stage")
def engineering_stage_calculix_job(
    req: CalculixStageRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        staged = calculix_execution.stage_calculix_job(
            req.deck_data_id, owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed CalculiX deck not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "staged_job": staged, "solver_execution_performed": False}


@router.post("/fea/calculix/execute-permission/approve")
def engineering_approve_calculix_execute_permission(
    req: CalculixExecutionPermissionApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        approval = calculix_execution.approve_calculix_execution_permission(
            req.deck_data_id, owner_id=actor_id, workspace_id=req.workspace_id,
            actor_id=actor_id, approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed CalculiX deck not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "approval": approval, "solver_execution_performed": False}


@router.post("/fea/calculix/execute-permission/grant")
def engineering_grant_calculix_execute_permission(
    req: CalculixExecutionPermissionGrantRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = calculix_execution.grant_approved_calculix_execution_permission(
            req.approval_id, req.deck_data_id, owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed CalculiX deck not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "result": result}


@router.post("/fea/calculix/approve")
def engineering_approve_calculix_execution(
    req: CalculixExecutionApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        staged = calculix_execution.load_staged_calculix_job(
            req.job_id, deck_data_id=req.deck_data_id,
            owner_id=actor_id, workspace_id=req.workspace_id,
        )
        identity = calculix_execution.build_calculix_execution_identity(
            staged, req.image_digest
        )
        approval = execution_policy.approve_execution(
            req.deck_data_id, tool_id="calculix", owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
            approved=req.approved, execution_identity=identity,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Staged CalculiX job or governed deck not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "approval": approval, "execution_identity": identity,
            "solver_execution_performed": False}


@router.post("/fea/calculix/execute")
def engineering_execute_calculix_job(
    req: CalculixExecuteRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        staged = calculix_execution.load_staged_calculix_job(
            req.job_id, deck_data_id=req.deck_data_id,
            owner_id=actor_id, workspace_id=req.workspace_id,
        )
        result = calculix_execution.run_calculix_job(
            staged, image_digest=req.image_digest, approval_id=req.approval_id,
            deck_data_id=req.deck_data_id, owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
            timeout_seconds=req.timeout_seconds,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Staged CalculiX job or governed deck not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True, "result": result, "machine_started": False}


# Material registration requires an assigned independent reviewer before approval.

@router.get("/workflows/{workflow_id}/report", response_class=HTMLResponse)
def engineering_workflow_report(
    workflow_id: str,
    workspace_id: str,
    user_id: str = Depends(get_user_id),
):
    owner_id = _authenticated(user_id)
    jobs = [
        job for job in job_manager.list_jobs(owner_id=owner_id, workspace_id=workspace_id)
        if job.get("workflow_id") == workflow_id
    ]
    if not jobs:
        raise HTTPException(status_code=404, detail="No jobs found for this workflow")
    return HTMLResponse(report.build_workflow_report(jobs, title=f"Workflow {workflow_id}"))


router.include_router(topology_router)


@router.get("/execution-approvals/audit/pending")
def engineering_pending_execution_approval_audits(
    workspace_id: str,
    user_id: str = Depends(get_user_id),
):
    """Expose unresolved local approval-audit states to their authenticated owner."""
    actor_id = _authenticated(user_id)
    try:
        audits = execution_policy.list_pending_execution_approval_audits(
            owner_id=actor_id, workspace_id=workspace_id, actor_id=actor_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "pending_audits": audits}

@router.post("/execution-approvals/{approval_id}/audit/recover")
def engineering_recover_execution_approval_audit(
    approval_id: str,
    req: ExecutionApprovalAuditRecoveryRequest,
    user_id: str = Depends(get_user_id),
):
    """Retry an idempotent governance audit write for one unresolved approval."""
    actor_id = _authenticated(user_id)
    try:
        result = execution_policy.recover_execution_approval_audit(
            approval_id, owner_id=actor_id, workspace_id=req.workspace_id,
            actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Execution approval audit not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "audit": result}

