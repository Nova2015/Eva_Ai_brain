"""EVA Engineering workflow templates and dependency validation.

Templates describe engineering stages; they do not claim that any tool is installed,
validated, or enabled. Instantiation is blocked until every required tool is approved.
"""
from __future__ import annotations

import copy
import re
import uuid
from typing import Any, Optional

from . import execution_adapters, job_manager, tool_registry


_WORKFLOWS: dict[str, dict[str, Any]] = {
    "automotive_door_trim": {
        "name": "Automotive Door Trim Engineering",
        "description": "Governed CAD, DFM, mold, mesh, FEA, mold-flow and visualization workflow.",
        "steps": [
            {"step_id": "cad_model", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "dfm_review", "tool_id": "freecad", "job_type": "analysis", "depends_on": ["cad_model"], "requires_approval": True},
            {"step_id": "mold_design", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": ["dfm_review"], "requires_approval": True},
            {"step_id": "mesh_generation", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["mold_design"], "requires_approval": True},
            {"step_id": "structural_fea", "tool_id": "calculix", "job_type": "fea_solve", "depends_on": ["mesh_generation"], "requires_approval": True},
            {"step_id": "mold_flow", "tool_id": "openinjmoldsim", "job_type": "mold_flow", "depends_on": ["mold_design"], "requires_approval": True},
            {"step_id": "visualization", "tool_id": "blender", "job_type": "visualization", "depends_on": ["structural_fea", "mold_flow"], "requires_approval": False},
            {"step_id": "engineering_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["visualization"], "requires_approval": True},
        ],
    },
    "plastic_bracket": {
        "name": "Plastic Bracket Engineering",
        "description": "CAD, material/DFM review, meshing, structural analysis and visualization.",
        "steps": [
            {"step_id": "cad_model", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "mesh_generation", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["cad_model"], "requires_approval": True},
            {"step_id": "structural_fea", "tool_id": "calculix", "job_type": "fea_solve", "depends_on": ["mesh_generation"], "requires_approval": True},
            {"step_id": "visualization", "tool_id": "blender", "job_type": "visualization", "depends_on": ["structural_fea"], "requires_approval": False},
            {"step_id": "engineering_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["visualization"], "requires_approval": True},
        ],
    },
    "injection_mold": {
        "name": "Injection Mold Engineering",
        "description": "Core/cavity design, mold-flow, structural validation and CAM preparation.",
        "steps": [
            {"step_id": "mold_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "mold_flow", "tool_id": "openinjmoldsim", "job_type": "mold_flow", "depends_on": ["mold_cad"], "requires_approval": True},
            {"step_id": "mold_mesh", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["mold_cad"], "requires_approval": True},
            {"step_id": "mold_fea", "tool_id": "calculix", "job_type": "fea_solve", "depends_on": ["mold_mesh"], "requires_approval": True},
            {"step_id": "cam_preparation", "tool_id": "freecad_path", "job_type": "cam_postprocess", "depends_on": ["mold_fea", "mold_flow"], "requires_approval": True},
            {"step_id": "manufacturing_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["cam_preparation"], "requires_approval": True},
        ],
    },
    "cnc_component": {
        "name": "CNC Component Engineering",
        "description": "CAD, CAM, toolpath validation and operator approval; no machine start.",
        "steps": [
            {"step_id": "component_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "cam_toolpath", "tool_id": "freecad_path", "job_type": "cam_postprocess", "depends_on": ["component_cad"], "requires_approval": True},
            {"step_id": "gcode_validation", "tool_id": "gcode_validator", "job_type": "gcode_generate", "depends_on": ["cam_toolpath"], "requires_approval": True},
            {"step_id": "operator_review", "tool_id": "gcode_validator", "job_type": "machine_operation", "depends_on": ["gcode_validation"], "requires_approval": True},
        ],
    },
    "sheet_metal_bracket": {
        "name": "Sheet Metal Bracket Engineering",
        "description": "Parametric sheet-metal design, forming analysis, CAM and inspection preparation.",
        "steps": [
            {"step_id": "sheet_metal_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "forming_mesh", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["sheet_metal_cad"], "requires_approval": True},
            {"step_id": "forming_analysis", "tool_id": "code_aster", "job_type": "fea_solve", "depends_on": ["forming_mesh"], "requires_approval": True},
            {"step_id": "cam_preparation", "tool_id": "freecad_path", "job_type": "cam_postprocess", "depends_on": ["forming_analysis"], "requires_approval": True},
            {"step_id": "inspection_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["cam_preparation"], "requires_approval": True},
        ],
    },
    "plastic_assembly": {
        "name": "Plastic Assembly Engineering",
        "description": "Assembly design, fit/tolerance checks, structural validation and exploded visualization.",
        "steps": [
            {"step_id": "assembly_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "fitment_mesh", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["assembly_cad"], "requires_approval": True},
            {"step_id": "assembly_fea", "tool_id": "calculix", "job_type": "fea_solve", "depends_on": ["fitment_mesh"], "requires_approval": True},
            {"step_id": "exploded_visualization", "tool_id": "blender", "job_type": "visualization", "depends_on": ["assembly_fea"], "requires_approval": False},
            {"step_id": "assembly_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["exploded_visualization"], "requires_approval": True},
        ],
    },
    "blow_molding": {
        "name": "Blow Molding Engineering",
        "description": "Governed parison, mold, wall-thickness, flow and quality engineering.",
        "steps": [
            {"step_id": "part_and_parison_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "mesh_generation", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["part_and_parison_cad"], "requires_approval": True},
            {"step_id": "flow_and_thermal_analysis", "tool_id": "openfoam", "job_type": "cfd_solve", "depends_on": ["mesh_generation"], "requires_approval": True},
            {"step_id": "structural_review", "tool_id": "calculix", "job_type": "fea_solve", "depends_on": ["flow_and_thermal_analysis"], "requires_approval": True},
            {"step_id": "quality_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["structural_review"], "requires_approval": True},
        ],
    },
    "thermoforming": {
        "name": "Thermoforming and Vacuum Forming Engineering",
        "description": "Tool design, sheet forming, thinning, venting and springback review.",
        "steps": [
            {"step_id": "tool_and_trim_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "forming_mesh", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["tool_and_trim_cad"], "requires_approval": True},
            {"step_id": "forming_analysis", "tool_id": "calculix", "job_type": "fea_solve", "depends_on": ["forming_mesh"], "requires_approval": True},
            {"step_id": "surface_review", "tool_id": "blender", "job_type": "visualization", "depends_on": ["forming_analysis"], "requires_approval": True},
            {"step_id": "forming_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["surface_review"], "requires_approval": True},
        ],
    },
    "compression_molding": {
        "name": "Compression Molding Engineering",
        "description": "Charge, mold, thermal/process and structural review.",
        "steps": [
            {"step_id": "mold_and_charge_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "mold_mesh", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["mold_and_charge_cad"], "requires_approval": True},
            {"step_id": "thermal_process_analysis", "tool_id": "openfoam", "job_type": "cfd_solve", "depends_on": ["mold_mesh"], "requires_approval": True},
            {"step_id": "structural_review", "tool_id": "calculix", "job_type": "fea_solve", "depends_on": ["thermal_process_analysis"], "requires_approval": True},
            {"step_id": "process_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["structural_review"], "requires_approval": True},
        ],
    },
    "rim_rtm": {
        "name": "RIM and RTM Engineering",
        "description": "Resin flow, venting, cure thermal response and composite structural review.",
        "steps": [
            {"step_id": "mold_and_reinforcement_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "flow_mesh", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["mold_and_reinforcement_cad"], "requires_approval": True},
            {"step_id": "resin_flow_analysis", "tool_id": "openfoam", "job_type": "cfd_solve", "depends_on": ["flow_mesh"], "requires_approval": True},
            {"step_id": "cure_thermal_analysis", "tool_id": "elmer_fem", "job_type": "multiphysics_solve", "depends_on": ["resin_flow_analysis"], "requires_approval": True},
            {"step_id": "composite_structural_review", "tool_id": "calculix", "job_type": "fea_solve", "depends_on": ["cure_thermal_analysis"], "requires_approval": True},
            {"step_id": "composite_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["composite_structural_review"], "requires_approval": True},
        ],
    },
    "edm": {
        "name": "EDM Electrode and Process Engineering",
        "description": "Electrode geometry, clearance, flushing and quality review; no machine control.",
        "steps": [
            {"step_id": "electrode_and_workpiece_cad", "tool_id": "freecad", "job_type": "cad_modify", "depends_on": [], "requires_approval": True},
            {"step_id": "clearance_and_geometry_review", "tool_id": "calculix", "job_type": "analysis", "depends_on": ["electrode_and_workpiece_cad"], "requires_approval": True},
            {"step_id": "inspection_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["clearance_and_geometry_review"], "requires_approval": True},
        ],
    },
    "additive_manufacturing": {
        "name": "Additive Manufacturing Engineering",
        "description": "Build preparation, orientation, mesh and printability review; no printer start.",
        "steps": [
            {"step_id": "part_geometry_review", "tool_id": "freecad", "job_type": "analysis", "depends_on": [], "requires_approval": True},
            {"step_id": "build_orientation", "tool_id": "blender", "job_type": "visualization", "depends_on": ["part_geometry_review"], "requires_approval": True},
            {"step_id": "mesh_validation", "tool_id": "gmsh", "job_type": "mesh_generate", "depends_on": ["build_orientation"], "requires_approval": True},
            {"step_id": "printability_report", "tool_id": "python_reporting", "job_type": "report_generate", "depends_on": ["mesh_validation"], "requires_approval": True},
        ],
    }
}


def list_workflows() -> list[dict[str, Any]]:
    return [
        {
            "workflow_id": workflow_id,
            "name": template["name"],
            "description": template["description"],
            "step_count": len(template["steps"]),
        }
        for workflow_id, template in sorted(_WORKFLOWS.items())
    ]


def get_workflow(workflow_id: str) -> dict[str, Any]:
    template = _WORKFLOWS.get(workflow_id)
    if template is None:
        raise KeyError(f"Unknown engineering workflow: {workflow_id}")
    return {
        "workflow_id": workflow_id,
        "name": template["name"],
        "description": template["description"],
        "steps": copy.deepcopy(template["steps"]),
    }


def validate_workflow(workflow_id: str) -> dict[str, Any]:
    template = get_workflow(workflow_id)
    steps = template["steps"]
    if not isinstance(steps, list) or not steps:
        raise ValueError("Workflow must contain at least one step")
    required_fields = {"step_id", "tool_id", "job_type", "depends_on", "requires_approval"}
    by_id: dict[str, dict[str, Any]] = {}
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or not required_fields.issubset(step):
            raise ValueError(f"Workflow step {index} is missing required fields")
        for field in ("step_id", "tool_id", "job_type"):
            value = step[field]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Workflow step {index} has invalid {field}")
        if step["step_id"] in by_id:
            raise ValueError("Workflow contains duplicate step IDs")
        if step["job_type"] == "machine_start":
            raise ValueError("Workflow templates cannot contain automatic machine start")
        try:
            adapter = execution_adapters.resolve_execution_adapter(
                step["tool_id"], step["job_type"]
            )
        except PermissionError as exc:
            raise ValueError(
                f"Workflow step {step['step_id']} has no approved adapter contract"
            ) from exc
        if step["requires_approval"] and not adapter["approval_required"]:
            raise ValueError(
                f"Workflow step {step['step_id']} cannot weaken adapter approval requirements"
            )
        dependencies = step["depends_on"]
        if not isinstance(dependencies, list) or any(
            not isinstance(item, str) or not item.strip() for item in dependencies
        ):
            raise ValueError(f"Workflow step {step['step_id']} has invalid dependencies")
        if len(set(dependencies)) != len(dependencies):
            raise ValueError(f"Workflow step {step['step_id']} has duplicate dependencies")
        if step["step_id"] in dependencies:
            raise ValueError(f"Workflow step {step['step_id']} cannot depend on itself")
        if not isinstance(step["requires_approval"], bool):
            raise ValueError(f"Workflow step {step['step_id']} requires a boolean approval flag")
        by_id[step["step_id"]] = step

    for step in steps:
        for dependency in step["depends_on"]:
            if dependency not in by_id:
                raise ValueError(
                    f"Workflow step {step['step_id']} has unknown dependency {dependency}"
                )

    ordered: list[dict[str, Any]] = []
    pending = {step["step_id"]: step for step in steps}
    completed: set[str] = set()
    while pending:
        ready = [
            step for step in pending.values()
            if set(step["depends_on"]).issubset(completed)
        ]
        if not ready:
            raise ValueError("Workflow dependency graph contains a cycle")
        for step in ready:
            ordered.append(step)
            completed.add(step["step_id"])
            pending.pop(step["step_id"])

    return {
        "workflow_id": workflow_id,
        "valid": True,
        "step_order": [step["step_id"] for step in ordered],
        "steps": ordered,
    }



def assess_workflow_readiness(workflow_id: str) -> dict[str, Any]:
    """Report whether every workflow tool is locally validated and ready.

    This is a read-only preflight: it never enables tools, executes software,
    creates jobs, or grants engineering approval.
    """
    validated = validate_workflow(workflow_id)
    adapter_results = [
        execution_adapters.resolve_execution_adapter(step["tool_id"], step["job_type"])
        for step in validated["steps"]
    ]
    required_tool_ids: set[str] = set()
    for step, adapter in zip(validated["steps"], adapter_results):
        required_tool_ids.add(adapter.get("runtime_tool_id", step["tool_id"]))
        required_tool_ids.update(adapter.get("runtime_tools", []))
    tool_results: list[dict[str, Any]] = []
    all_ready = True
    for tool_id in sorted(required_tool_ids):
        tool = tool_registry.get_tool(tool_id)
        if tool is None:
            status = "missing"
            reason = "Tool is not registered"
        elif not tool.get("enabled"):
            status = "disabled"
            reason = "Tool has not been explicitly enabled"
        elif tool.get("validation_status") != "path_verified":
            status = "not_validated"
            reason = "Tool installation has not been validated"
        else:
            try:
                tool_registry.resolve_tool(tool_id)
            except (KeyError, PermissionError, ValueError, OSError) as exc:
                status = "invalid"
                reason = str(exc)
            else:
                status = "ready"
                reason = None
        if status != "ready":
            all_ready = False
        tool_results.append({
            "tool_id": tool_id,
            "status": status,
            "reason": reason,
        })
    return {
        "workflow_id": workflow_id,
        "valid": True,
        "ready": all_ready,
        "execution_ready": False,
        "tools": tool_results,
        "adapters": adapter_results,
        "execution_performed": False,
        "approval_granted": False,
        "machine_started": False,
    }


def instantiate_workflow(
    workflow_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    machine_id: str,
    actor_id: str,
    data_id: Optional[str],
    input_manifest: dict[str, Any],
) -> dict[str, Any]:
    """Create approval-gated jobs in topological order; no tool is executed."""
    for field, value in (
        ("owner_id", owner_id), ("workspace_id", workspace_id),
        ("machine_id", machine_id), ("actor_id", actor_id),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} is required")
    if actor_id != owner_id:
        raise PermissionError("Only the authenticated owner may instantiate a workflow")
    if not isinstance(input_manifest, dict):
        raise ValueError("input_manifest must be a dictionary")
    if data_id is not None and (not isinstance(data_id, str) or not data_id.strip()):
        raise ValueError("data_id must be a non-empty string when provided")
    validated = validate_workflow(workflow_id)
    ordered_steps = validated["steps"]
    classification = "confidential"
    if data_id is not None:
        from ..data_governance import get_record

        source_record = get_record(data_id)
        if source_record is None:
            raise KeyError(f"Unknown governed Data ID: {data_id}")
        if (
            source_record.get("owner_id") != owner_id
            or source_record.get("workspace_id") != workspace_id
        ):
            raise PermissionError("Workflow source is outside the requested owner/workspace scope")
        classification = source_record["classification"]

    # Preflight every handler and runtime dependency before creating partial jobs.
    required_tool_ids: set[str] = set()
    for step in ordered_steps:
        adapter = execution_adapters.resolve_execution_adapter(
            step["tool_id"], step["job_type"]
        )
        required_tool_ids.add(adapter.get("runtime_tool_id", step["tool_id"]))
        required_tool_ids.update(adapter.get("runtime_tools", []))
    for tool_id in sorted(required_tool_ids):
        tool_registry.resolve_tool(tool_id)

    workflow_run_id = "EVA-WORKFLOW-" + uuid.uuid4().hex.upper()
    created_jobs: list[dict[str, Any]] = []
    try:
        for step in ordered_steps:
            job = job_manager.create_job(
                job_type=step["job_type"],
                tool_id=step["tool_id"],
                owner_id=owner_id,
                workspace_id=workspace_id,
                machine_id=machine_id,
                actor_id=actor_id,
                input_manifest={
                    **input_manifest,
                    "workflow_id": workflow_id,
                    "workflow_step": step["step_id"],
                },
                data_id=data_id,
                classification=classification,
                workflow_id=workflow_run_id,
                step_id=step["step_id"],
                depends_on=step["depends_on"],
                requires_approval=step["requires_approval"],
            )
            created_jobs.append(job)
    except Exception as exc:
        for job in created_jobs:
            try:
                job_manager.fail_job(
                    job["job_id"], owner_id=owner_id, workspace_id=workspace_id,
                    actor_id=actor_id, error=f"Workflow creation aborted after partial enqueue: {type(exc).__name__}",
                )
            except Exception:
                pass
        raise

    return {
        "workflow_id": workflow_id,
        "workflow_run_id": workflow_run_id,
        "name": get_workflow(workflow_id)["name"],
        "jobs": created_jobs,
        "execution_performed": False,
    }

def get_workflow_run_status(
    workflow_id: str,
    workflow_run_id: str,
    *,
    owner_id: str,
    workspace_id: str,
) -> dict[str, Any]:
    """Return a read-only, scope-bound status and artifact summary for one run."""
    if not isinstance(workflow_run_id, str) or not re.fullmatch(
        r"EVA-WORKFLOW-[A-F0-9]{32}", workflow_run_id
    ):
        raise ValueError("invalid workflow run ID")
    validated = validate_workflow(workflow_id)
    jobs = job_manager.list_workflow_jobs(
        workflow_run_id, owner_id=owner_id, workspace_id=workspace_id
    )
    if not jobs:
        raise KeyError(f"Workflow run not found: {workflow_run_id}")

    expected = {step["step_id"]: step for step in validated["steps"]}
    by_step: dict[str, dict[str, Any]] = {}
    for job in jobs:
        step_id = job.get("step_id")
        if step_id not in expected or step_id in by_step:
            raise ValueError("Workflow run contains an unknown or duplicate step")
        step = expected[step_id]
        input_manifest = job.get("input_manifest")
        if not isinstance(input_manifest, dict):
            raise ValueError("Workflow run contains a malformed input manifest")
        if (
            job.get("tool_id") != step["tool_id"]
            or job.get("job_type") != step["job_type"]
            or job.get("depends_on") != step["depends_on"]
            or input_manifest.get("workflow_id") != workflow_id
            or input_manifest.get("workflow_step") != step_id
        ):
            raise ValueError("Workflow run job metadata does not match its validated template")
        if job.get("status") not in {
            "pending_approval", "queued", "running", "succeeded", "failed"
        }:
            raise ValueError("Workflow run contains an unknown job status")
        by_step[step_id] = job

    missing_steps = [step_id for step_id in expected if step_id not in by_step]
    step_results: list[dict[str, Any]] = []
    for step in validated["steps"]:
        job = by_step.get(step["step_id"])
        if job is None:
            step_results.append({
                "step_id": step["step_id"],
                "tool_id": step["tool_id"],
                "status": "not_created",
                "depends_on": list(step["depends_on"]),
                "artifacts": [],
            })
            continue
        manifest = job.get("output_manifest") or {}
        if not isinstance(manifest, dict):
            raise ValueError("Workflow run contains a malformed output manifest")
        raw_artifacts = manifest.get("artifacts", [])
        if not isinstance(raw_artifacts, list):
            raise ValueError("Workflow run contains a malformed output artifact manifest")
        if job["status"] == "succeeded" and not raw_artifacts:
            raise ValueError("Succeeded workflow step has no output artifacts")
        artifacts = []
        for artifact in raw_artifacts:
            if (
                not isinstance(artifact, dict)
                or not isinstance(artifact.get("name"), str)
                or not isinstance(artifact.get("sha256"), str)
                or not isinstance(artifact.get("data_id"), str)
                or not isinstance(artifact.get("classification"), str)
            ):
                raise ValueError("Workflow run contains an ungoverned output artifact")
            artifacts.append({
                "name": artifact["name"],
                "sha256": artifact["sha256"],
                "data_id": artifact["data_id"],
                "classification": artifact["classification"],
            })
        step_results.append({
            "step_id": step["step_id"],
            "job_id": job["job_id"],
            "tool_id": job["tool_id"],
            "job_type": job["job_type"],
            "status": job["status"],
            "depends_on": list(step["depends_on"]),
            "approval_required": job["approval_required"],
            "approved_by": job.get("approved_by"),
            "artifacts": artifacts,
        })

    statuses = [step["status"] for step in step_results]
    if missing_steps:
        run_status = "incomplete"
    elif "failed" in statuses:
        run_status = "failed"
    elif "pending_approval" in statuses:
        run_status = "awaiting_approval"
    elif "running" in statuses:
        run_status = "running"
    elif all(status == "succeeded" for status in statuses):
        run_status = "succeeded"
    else:
        blocked = any(
            step["status"] == "queued"
            and any(by_step.get(dep, {}).get("status") != "succeeded" for dep in step["depends_on"])
            for step in step_results
        )
        run_status = "blocked" if blocked else "queued"

    return {
        "workflow_id": workflow_id,
        "workflow_run_id": workflow_run_id,
        "status": run_status,
        "steps": step_results,
        "missing_steps": missing_steps,
        "execution_performed": False,
        "machine_started": False,
    }

