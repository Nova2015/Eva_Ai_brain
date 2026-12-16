"""Authenticated API routes for governed local 2D topology optimization."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool

from ..auth_dependency import get_user_id
from . import execution_policy, topology_optimization, topology_optimization_3d


router = APIRouter(prefix="/topology", tags=["Engineering Suite"])


def _authenticated(user_id: str) -> str:
    if not user_id or user_id == "anonymous":
        raise HTTPException(status_code=401, detail="Authentication required")
    return user_id


class TopologyOptimizationApprovalRequest(BaseModel):
    request_data_id: str
    workspace_id: str
    approved: StrictBool


class TopologyOptimizationExecuteRequest(BaseModel):
    request_data_id: str
    workspace_id: str
    approval_id: str


@router.post("/approve")
def engineering_approve_topology_optimization(
    req: TopologyOptimizationApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        identity = topology_optimization.build_topology_optimization_identity(
            req.request_data_id, owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
        )
        approval = execution_policy.approve_execution(
            req.request_data_id, tool_id="topology_optimization_2d",
            owner_id=actor_id, workspace_id=req.workspace_id,
            actor_id=actor_id, approved=req.approved,
            execution_identity=identity,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed topology request not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True, "approval": approval, "execution_identity": identity,
        "execution_performed": False, "machine_started": False,
    }


@router.post("/optimize")
def engineering_run_topology_optimization(
    req: TopologyOptimizationExecuteRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = topology_optimization.run_governed_topology_optimization(
            req.request_data_id, req.approval_id,
            owner_id=actor_id, workspace_id=req.workspace_id, actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed topology request not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (RuntimeError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=f"Topology optimization failed: {type(exc).__name__}")
    return {
        "ok": True, "result": result,
        "execution_performed": True, "external_solver_invoked": False,
        "geometry_export_performed": False, "machine_started": False,
    }


class TopologyOptimization3DApprovalRequest(BaseModel):
    request_data_id: str
    workspace_id: str
    approved: StrictBool


class TopologyOptimization3DExecuteRequest(BaseModel):
    request_data_id: str
    workspace_id: str
    approval_id: str


@router.post("/3d/approve")
def engineering_approve_topology_optimization_3d(
    req: TopologyOptimization3DApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        identity = topology_optimization_3d.build_topology_optimization_3d_identity(
            req.request_data_id, owner_id=actor_id,
            workspace_id=req.workspace_id, actor_id=actor_id,
        )
        approval = execution_policy.approve_execution(
            req.request_data_id, tool_id="topology_optimization_3d_hex8",
            owner_id=actor_id, workspace_id=req.workspace_id,
            actor_id=actor_id, approved=req.approved,
            execution_identity=identity,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed 3D topology request not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True, "approval": approval, "execution_identity": identity,
        "execution_performed": False, "machine_started": False,
        "geometry_export_performed": False,
    }


@router.post("/3d/optimize")
def engineering_run_topology_optimization_3d(
    req: TopologyOptimization3DExecuteRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = topology_optimization_3d.run_governed_topology_optimization_3d(
            req.request_data_id, req.approval_id,
            owner_id=actor_id, workspace_id=req.workspace_id, actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed 3D topology request not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (RuntimeError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=f"3D topology optimization failed: {type(exc).__name__}")
    return {
        "ok": True, "result": result,
        "execution_performed": True, "external_solver_invoked": False,
        "geometry_export_performed": False, "machine_started": False,
    }


class TopologyOptimization3DMeshExportApprovalRequest(BaseModel):
    result_data_id: str
    workspace_id: str
    density_threshold: float
    approved: StrictBool


class TopologyOptimization3DMeshExportRequest(BaseModel):
    result_data_id: str
    workspace_id: str
    density_threshold: float
    approval_id: str


class TopologyOptimization3DMeshExportApprovalRecoveryRequest(BaseModel):
    workspace_id: str


@router.post("/3d/mesh-export/approve")
def engineering_approve_topology_optimization_3d_mesh_export(
    req: TopologyOptimization3DMeshExportApprovalRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        approval = topology_optimization_3d.approve_topology_optimization_3d_mesh_export(
            req.result_data_id, density_threshold=req.density_threshold,
            owner_id=actor_id, workspace_id=req.workspace_id,
            actor_id=actor_id, approved=req.approved,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed 3D topology result not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True, "approval": approval,
        "mesh_export_performed": False, "execution_performed": False,
        "solver_execution_performed": False, "machine_started": False,
    }


@router.post("/3d/mesh-export/approvals/{approval_id}/recover")
def engineering_recover_topology_optimization_3d_mesh_export_approval_audit(
    approval_id: str,
    req: TopologyOptimization3DMeshExportApprovalRecoveryRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        recovery = topology_optimization_3d.recover_topology_optimization_3d_mesh_export_approval_audit(
            approval_id, owner_id=actor_id, workspace_id=req.workspace_id,
            actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Mesh export approval not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "recovery": recovery, "mesh_export_performed": False}


@router.post("/3d/mesh-export")
def engineering_run_topology_optimization_3d_mesh_export(
    req: TopologyOptimization3DMeshExportRequest,
    user_id: str = Depends(get_user_id),
):
    actor_id = _authenticated(user_id)
    try:
        result = topology_optimization_3d.run_governed_topology_optimization_3d_mesh_export(
            req.result_data_id, req.approval_id,
            density_threshold=req.density_threshold,
            owner_id=actor_id, workspace_id=req.workspace_id, actor_id=actor_id,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Governed 3D topology result not found")
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except (RuntimeError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=f"3D mesh export failed: {type(exc).__name__}")
    return {"ok": True, "result": result}
