"""Fail-closed mapping from engineering jobs to approved adapter contracts.

This module does not launch software. Handler status describes whether a dedicated,
governed execution route exists; runner leases still cannot start physical machines.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any


_ADAPTERS: dict[tuple[str, str], dict[str, Any]] = {
    ("freecad", "cad_modify"): {
        "adapter_id": "freecad_cad",
        "handler_status": "implemented",
        "handler_route": "/engineering/cad/freecad/execute",
        "approval_model": "one_use_artifact_hash_and_runtime_identity",
        "execution_mode": "local_application",
        "approval_required": True,
    },
    ("freecad", "analysis"): {
        "adapter_id": "freecad_analysis",
        "handler_status": "implemented",
        "handler_route": "/engineering/cad/freecad/execute",
        "approval_model": "one_use_artifact_hash_and_runtime_identity",
        "execution_mode": "local_application",
        "approval_required": True,
    },
    ("gmsh", "mesh_generate"): {
        "adapter_id": "gmsh_mesh",
        "handler_status": "implemented",
        "handler_route": "/engineering/mesh/gmsh/execute",
        "approval_model": "one_use_artifact_hash_and_pinned_image_identity",
        "runtime_tools": ["docker"],
        "execution_mode": "isolated_local_process",
        "approval_required": True,
    },
    ("calculix", "fea_solve"): {
        "adapter_id": "calculix_fea",
        "handler_status": "implemented",
        "handler_route": "/engineering/fea/calculix/execute",
        "approval_model": "one_use_artifact_hash_and_pinned_image_identity",
        "runtime_tool_id": "docker",
        "runtime_tools": ["docker"],
        "execution_mode": "isolated_local_process",
        "approval_required": True,
    },
    ("calculix", "analysis"): {
        "adapter_id": "calculix_analysis",
        "handler_status": "implemented",
        "handler_route": "/engineering/fea/calculix/execute",
        "approval_model": "one_use_artifact_hash_and_pinned_image_identity",
        "runtime_tool_id": "docker",
        "runtime_tools": ["docker"],
        "execution_mode": "isolated_local_process",
        "approval_required": True,
    },
    ("code_aster", "fea_solve"): {
        "adapter_id": "code_aster_fea",
        "execution_mode": "isolated_wsl_process",
        "approval_required": True,
    },
    ("openfoam", "cfd_solve"): {
        "adapter_id": "openfoam_cfd",
        "execution_mode": "isolated_wsl_process",
        "approval_required": True,
    },
    ("elmer_fem", "multiphysics_solve"): {
        "adapter_id": "elmer_multiphysics",
        "execution_mode": "isolated_local_process",
        "approval_required": True,
    },
    ("openinjmoldsim", "mold_flow"): {
        "adapter_id": "openinjmoldsim_flow",
        "execution_mode": "isolated_local_process",
        "approval_required": True,
    },
    ("blender", "visualization"): {
        "adapter_id": "blender_visualization",
        "handler_status": "plan_only",
        "handler_route": "/engineering/3d/blender/script",
        "execution_mode": "isolated_local_process",
        "approval_required": False,
    },
    ("python_reporting", "report_generate"): {
        "adapter_id": "python_reporting",
        "handler_status": "not_implemented",
        "execution_mode": "restricted_local_python",
        "approval_required": True,
    },
    ("freecad_path", "cam_postprocess"): {
        "adapter_id": "freecad_cam_post",
        "execution_mode": "local_application",
        "approval_required": True,
    },
    ("gcode_validator", "gcode_generate"): {
        "adapter_id": "gcode_validation",
        "handler_status": "validation_only",
        "execution_mode": "offline_validation_only",
        "approval_required": True,
    },
    ("gcode_validator", "machine_operation"): {
        "adapter_id": "operator_review_only",
        "handler_status": "human_review_only",
        "execution_mode": "human_review_only",
        "approval_required": True,
    },
}


def resolve_execution_adapter(tool_id: str, job_type: str) -> dict[str, Any]:
    """Return a known adapter contract; reject every unregistered pair."""
    if not isinstance(tool_id, str) or not tool_id.strip():
        raise ValueError("tool_id is required")
    if not isinstance(job_type, str) or not job_type.strip():
        raise ValueError("job_type is required")
    if job_type.strip().lower() in {"machine_start", "machine_execute", "controller_execute"}:
        raise PermissionError("Machine and controller execution are prohibited")
    contract = _ADAPTERS.get((tool_id.strip(), job_type.strip()))
    if contract is None:
        raise PermissionError(
            f"No approved execution adapter contract for {tool_id!r}/{job_type!r}"
        )
    return {
        "tool_id": tool_id.strip(),
        "job_type": job_type.strip(),
        **deepcopy(contract),
        "implementation_status": contract.get("handler_status", "not_implemented"),
        "launch_allowed": False,
        "machine_start_allowed": False,
    }


def list_execution_adapters() -> list[dict[str, Any]]:
    """Return the deterministic adapter contract catalogue."""
    return [
        resolve_execution_adapter(tool_id, job_type)
        for tool_id, job_type in sorted(_ADAPTERS)
    ]
