"""Evidence-led material, process, and tooling decision support.

Recommendations use owner-scoped, independently approved material records and the
existing manufacturing/tool catalogues. This module does not invent material data,
calculate production-ready tool geometry, certify designs, or execute machines.
"""
from __future__ import annotations

import copy
import math
from typing import Any

from . import manufacturing, materials, tool_registry


_CATALOG_VERSION = "eva-material-process-tool-selection-0.1.0"

_TOOL_DESIGN_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "cnc_cutting_tool": (
        "workpiece_material", "machining_operation", "tool_material",
        "tool_diameter_mm", "flute_count", "tool_overhang_mm",
        "holder_interface", "machine_interface", "cutting_data_source",
    ),
    "injection_mould": (
        "part_geometry_data_id", "part_material_id", "cavity_count",
        "parting_line_defined", "gating_concept", "cooling_concept",
        "venting_concept", "ejection_concept", "mould_base_material",
        "core_cavity_material", "shrinkage_data_source",
    ),
    "blow_mould": (
        "part_geometry_data_id", "polymer_grade", "cavity_count",
        "parting_line_defined", "parison_or_preform_concept",
        "pinch_off_concept", "venting_concept", "cooling_concept",
        "mould_material", "shrinkage_data_source",
    ),
    "thermoforming_tool": (
        "part_geometry_data_id", "sheet_material", "sheet_thickness_mm",
        "draw_ratio_assessment", "draft_assessment", "vacuum_vent_layout",
        "trim_strategy", "tool_material", "thermal_control_concept",
    ),
    "compression_mould": (
        "part_geometry_data_id", "compound_grade", "charge_mass_source",
        "cavity_count", "parting_line_defined", "venting_concept",
        "heating_concept", "ejection_concept", "mould_material",
        "cure_cycle_source",
    ),
    "rim_rtm_mould": (
        "part_geometry_data_id", "resin_system", "reinforcement_specification",
        "cavity_count", "gate_layout", "vent_layout", "flow_path_assessment",
        "thermal_control_concept", "mould_material", "cure_data_source",
    ),
    "sheet_metal_die": (
        "part_geometry_data_id", "sheet_grade", "sheet_thickness_mm",
        "operation_sequence", "blank_development_source", "clearance_source",
        "punch_material", "die_material", "press_capacity_source",
        "strip_or_workholding_concept",
    ),
    "casting_die": (
        "part_geometry_data_id", "casting_alloy", "casting_process",
        "parting_line_defined", "gating_design_source", "riser_or_feeding_design",
        "venting_concept", "cooling_concept", "die_material",
    ),
    "fixture": (
        "part_geometry_data_id", "datum_scheme", "locating_strategy",
        "clamping_strategy", "cutting_or_process_load_source",
        "repeatability_requirement", "machine_interface",
        "collision_clearance_review",
    ),
    "edm_electrode": (
        "cavity_geometry_data_id", "workpiece_material", "electrode_material",
        "spark_gap_source", "electrode_wear_allowance_source",
        "flushing_strategy", "holder_interface",
    ),
    "additive_build_support": (
        "part_geometry_data_id", "printer_process", "build_orientation",
        "support_strategy", "support_material", "removal_access_review",
        "thermal_distortion_assessment", "build_volume_check",
    ),
}


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    return value.strip()


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def list_selection_catalog() -> dict[str, Any]:
    """Return supported processes and tooling design input checklists."""
    return {
        "catalog_version": _CATALOG_VERSION,
        "processes": manufacturing.list_processes(),
        "tool_design_families": [
            {"tool_family": family, "required_inputs": list(fields)}
            for family, fields in sorted(_TOOL_DESIGN_REQUIREMENTS.items())
        ],
        "limitations": [
            "Material properties must come from independently approved records.",
            "Process and tool results are decision-support candidates, not certifications.",
            "Tool design checks completeness only; they do not generate production-ready dimensions.",
            "Machine execution and manufacturing approval are not performed.",
        ],
    }


def select_materials(
    criteria: dict[str, Any],
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, Any]:
    """Rank approved materials against explicit same-unit min/max criteria."""
    for field, value in (
        ("owner_id", owner_id), ("workspace_id", workspace_id), ("actor_id", actor_id)
    ):
        _required_text(value, field)
    if actor_id != owner_id:
        raise PermissionError("Only the authenticated data owner may select materials in this scope")
    if not isinstance(criteria, dict) or not criteria:
        raise ValueError("At least one material criterion is required")

    normalized: dict[str, dict[str, Any]] = {}
    for property_name, spec in criteria.items():
        if not isinstance(property_name, str) or not isinstance(spec, dict):
            raise ValueError("Each material criterion must be a named object")
        unit = _required_text(spec.get("unit"), f"criteria.{property_name}.unit")
        if "min" not in spec and "max" not in spec:
            raise ValueError(f"criteria.{property_name} requires min or max")
        lower = _finite_number(spec["min"], f"criteria.{property_name}.min") if "min" in spec else None
        upper = _finite_number(spec["max"], f"criteria.{property_name}.max") if "max" in spec else None
        if lower is not None and upper is not None and lower > upper:
            raise ValueError(f"criteria.{property_name}.min cannot exceed max")
        weight = _finite_number(spec.get("weight", 1.0), f"criteria.{property_name}.weight")
        if weight <= 0:
            raise ValueError(f"criteria.{property_name}.weight must be positive")
        normalized[property_name] = {"unit": unit, "min": lower, "max": upper, "weight": weight}

    approved = materials.list_materials(
        owner_id=owner_id, workspace_id=workspace_id, status="approved"
    )
    ranked = []
    for material in approved:
        matched: list[str] = []
        failed: list[str] = []
        unavailable: list[str] = []
        total_weight = sum(rule["weight"] for rule in normalized.values())
        matched_weight = 0.0
        props = material.get("properties", {})
        for property_name, rule in normalized.items():
            prop = props.get(property_name)
            if not isinstance(prop, dict) or prop.get("unit") != rule["unit"]:
                unavailable.append(property_name)
                continue
            value = _finite_number(prop.get("value"), f"material.{property_name}")
            meets = (
                (rule["min"] is None or value >= rule["min"])
                and (rule["max"] is None or value <= rule["max"])
            )
            if meets:
                matched.append(property_name)
                matched_weight += rule["weight"]
            else:
                failed.append(property_name)
        score = matched_weight / total_weight if total_weight else 0.0
        fully_comparable = not unavailable and not failed
        ranked.append({
            "material_id": material["material_id"],
            "name": material["name"],
            "family": material["family"],
            "grade": material["grade"],
            "manufacturer": material.get("manufacturer", ""),
            "source_reference": material["source_reference"],
            "matched_criteria": matched,
            "failed_criteria": failed,
            "unavailable_criteria": unavailable,
            "score": round(score, 6),
            "evaluated_weight": total_weight,
            "status": (
                "criteria_matched" if fully_comparable and len(matched) == len(normalized)
                else "partial_match" if matched
                else "no_comparable_data" if len(unavailable) == len(normalized)
                else "criteria_not_met"
            ),
        })
    ranked.sort(
        key=lambda item: (
            item["score"] is not None,
            item["score"] if item["score"] is not None else -1,
            -len(item["failed_criteria"]),
            item["name"].casefold(),
        ),
        reverse=True,
    )
    return {
        "catalog_version": _CATALOG_VERSION,
        "status": "ranked_candidates" if ranked else "no_approved_materials",
        "criteria": copy.deepcopy(normalized),
        "candidates": ranked,
        "recommendation_is_advisory": True,
        "engineering_approval_granted": False,
    }


def select_processes(
    part_requirements: dict[str, Any],
    *,
    candidate_process_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Rank process candidates by supplied required-input completeness."""
    if not isinstance(part_requirements, dict):
        raise ValueError("part_requirements must be a dictionary")
    if candidate_process_ids is not None:
        if not isinstance(candidate_process_ids, list) or not candidate_process_ids:
            raise ValueError("candidate_process_ids must be a non-empty list")
        if any(not isinstance(item, str) or not item.strip() for item in candidate_process_ids):
            raise ValueError("candidate_process_ids must contain non-empty strings")
        if len(set(candidate_process_ids)) != len(candidate_process_ids):
            raise ValueError("candidate_process_ids must not contain duplicates")
        processes = [manufacturing.get_process(item) for item in candidate_process_ids]
    else:
        processes = manufacturing.list_processes()

    candidates = []
    for process in processes:
        required = process["required_inputs"]
        missing = [
            field for field in required
            if field not in part_requirements
            or part_requirements[field] is False
            or (isinstance(part_requirements[field], str) and not part_requirements[field].strip())
            or (isinstance(part_requirements[field], (list, dict, tuple, set)) and not part_requirements[field])
        ]
        candidates.append({
            "process_id": process["process_id"],
            "name": process["name"],
            "category": process["category"],
            "required_inputs": list(required),
            "missing_inputs": missing,
            "input_completeness": round((len(required) - len(missing)) / len(required), 6),
            "validation_checks": list(process["validation_checks"]),
            "tool_candidates": list(process["tool_candidates"]),
            "physical_execution_performed": False,
        })
    candidates.sort(
        key=lambda item: (item["input_completeness"], -len(item["missing_inputs"]), item["name"]),
        reverse=True,
    )
    return {
        "catalog_version": _CATALOG_VERSION,
        "status": "ranked_candidates" if candidates else "no_process_candidates",
        "candidates": candidates,
        "selection_basis": "required_input_completeness_only",
        "recommendation_is_advisory": True,
        "engineering_approval_granted": False,
    }


def select_tools(
    process_id: str,
    *,
    required_capabilities: list[str] | None = None,
) -> dict[str, Any]:
    """List process-compatible registered tools and capability coverage."""
    process = manufacturing.get_process(_required_text(process_id, "process_id"))
    requested = required_capabilities or []
    if not isinstance(requested, list) or any(
        not isinstance(item, str) or not item.strip() for item in requested
    ):
        raise ValueError("required_capabilities must be a list of non-empty strings")
    if len(set(requested)) != len(requested):
        raise ValueError("required_capabilities must not contain duplicates")
    candidates = []
    for tool_id in process["tool_candidates"]:
        tool = tool_registry.get_tool(tool_id)
        if tool is None:
            continue
        capabilities = set(tool.get("capabilities", []))
        covered = [item for item in requested if item in capabilities]
        missing = [item for item in requested if item not in capabilities]
        candidates.append({
            "tool_id": tool_id,
            "name": tool["name"],
            "category": tool["category"],
            "license_type": tool["license_type"],
            "enabled": tool["enabled"],
            "validation_status": tool["validation_status"],
            "matched_capabilities": covered,
            "missing_capabilities": missing,
            "capability_match": not missing,
            "ready_for_use": bool(
                tool["enabled"] and tool["validation_status"] == "path_verified"
            ),
            "eligible_for_requested_capabilities": bool(
                tool["enabled"]
                and tool["validation_status"] == "path_verified"
                and not missing
            ),
            "machine_start_allowed": False,
        })
    candidates.sort(
        key=lambda item: (
            item["eligible_for_requested_capabilities"],
            item["capability_match"],
            len(item["matched_capabilities"]),
            item["enabled"],
        ),
        reverse=True,
    )
    return {
        "catalog_version": _CATALOG_VERSION,
        "process_id": process_id,
        "status": "candidates_found" if candidates else "no_registered_tools",
        "required_capabilities": list(requested),
        "candidates": candidates,
        "tool_selection_is_advisory": True,
        "execution_performed": False,
    }


def screen_tool_design(
    tool_family: str,
    design_inputs: dict[str, Any],
) -> dict[str, Any]:
    """Check tool-design input completeness without inventing dimensions or settings."""
    family = _required_text(tool_family, "tool_family")
    if family not in _TOOL_DESIGN_REQUIREMENTS:
        raise KeyError(f"Unknown tool design family: {family}")
    if not isinstance(design_inputs, dict):
        raise ValueError("design_inputs must be a dictionary")
    required = _TOOL_DESIGN_REQUIREMENTS[family]
    missing = []
    invalid = []
    for field in required:
        if field not in design_inputs or design_inputs[field] is None or design_inputs[field] == "":
            missing.append(field)
            continue
        value = design_inputs[field]
        if isinstance(value, str) and not value.strip():
            missing.append(field)
        elif isinstance(value, bool) is False and isinstance(value, (int, float)):
            if not math.isfinite(float(value)) or float(value) <= 0:
                invalid.append(field)
    return {
        "catalog_version": _CATALOG_VERSION,
        "tool_family": family,
        "status": "incomplete" if missing else "invalid_inputs" if invalid else "ready_for_engineering_review",
        "required_inputs": list(required),
        "missing_inputs": missing,
        "invalid_positive_numeric_inputs": invalid,
        "design_generated": False,
        "engineering_approval_granted": False,
        "note": "Completeness screening only; no production-ready tool geometry, clearances, strength, or tool-life calculation is performed.",
    }
