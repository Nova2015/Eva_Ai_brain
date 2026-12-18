"""Evidence-aware material, process and engineering-tool selection.

This module ranks only explicitly supplied requirements and existing governed
registries. It does not invent material properties, convert units, certify a
design, size tooling, or execute software/machines.
"""
from __future__ import annotations

import math
from typing import Any

from . import materials, manufacturing, tool_registry


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def _validate_property_requirements(requirements: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(requirements, dict):
        raise ValueError("property_requirements must be a dictionary")
    validated: dict[str, dict[str, Any]] = {}
    for name, rule in requirements.items():
        if not isinstance(name, str) or not isinstance(rule, dict):
            raise ValueError("Each property requirement must be a named rule")
        unit = rule.get("unit")
        if not isinstance(unit, str) or not unit.strip():
            raise ValueError(f"{name}.unit is required; unit conversion is not implicit")
        clean: dict[str, Any] = {"unit": unit.strip()}
        if "min" in rule:
            clean["min"] = _finite_number(rule["min"], f"{name}.min")
        if "max" in rule:
            clean["max"] = _finite_number(rule["max"], f"{name}.max")
        if "min" not in clean and "max" not in clean:
            raise ValueError(f"{name} requires min and/or max")
        if "min" in clean and "max" in clean and clean["min"] > clean["max"]:
            raise ValueError(f"{name}.min cannot exceed max")
        validated[name] = clean
    return validated


def rank_materials(
    *,
    owner_id: str,
    workspace_id: str,
    property_requirements: dict[str, Any],
    family: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Rank approved, owner-scoped materials against explicit same-unit bounds."""
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("owner_id is required")
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ValueError("workspace_id is required")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    requirements = _validate_property_requirements(property_requirements)
    if not requirements:
        raise ValueError("At least one property requirement is required")

    records = materials.list_materials(
        owner_id=owner_id, workspace_id=workspace_id, status="approved"
    )
    ranked: list[dict[str, Any]] = []
    for record in records:
        if family and record["family"].casefold() != family.casefold():
            continue
        matched: list[str] = []
        missing: list[str] = []
        incompatible_units: list[str] = []
        failed: list[str] = []
        for name, rule in requirements.items():
            actual = record["properties"].get(name)
            if not isinstance(actual, dict) or "value" not in actual or "unit" not in actual:
                missing.append(name)
                continue
            if actual["unit"] != rule["unit"]:
                incompatible_units.append(name)
                continue
            value = _finite_number(actual["value"], f"{record['material_id']}.{name}")
            if ("min" in rule and value < rule["min"]) or (
                "max" in rule and value > rule["max"]
            ):
                failed.append(name)
            else:
                matched.append(name)
        total = len(requirements)
        score = round(100.0 * len(matched) / total, 2)
        ranked.append({
            "material_id": record["material_id"],
            "name": record["name"],
            "family": record["family"],
            "grade": record["grade"],
            "source_reference": record["source_reference"],
            "score": score,
            "eligible": len(matched) == total,
            "matched_properties": matched,
            "missing_properties": missing,
            "unit_mismatches": incompatible_units,
            "out_of_range_properties": failed,
            "status": "meets_all_requirements" if len(matched) == total else "requirements_not_met",
        })
    ranked.sort(key=lambda item: (-item["score"], item["name"].casefold(), item["material_id"]))
    return {
        "catalog_version": "eva-engineering-selection-0.1.0",
        "selection_type": "material",
        "ranking_method": "equal_weight_explicit_property_bounds",
        "unit_conversion_performed": False,
        "materials_considered": len(ranked),
        "recommendations": ranked[:limit],
        "engineering_approval": False,
        "design_certified": False,
    }


def rank_processes(
    *,
    input_manifest: dict[str, Any],
    process_ids: list[str] | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Rank catalogue processes by explicit required-input coverage."""
    if not isinstance(input_manifest, dict):
        raise ValueError("input_manifest must be a dictionary")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    if process_ids is not None and (
        not isinstance(process_ids, list)
        or any(not isinstance(item, str) or not item.strip() for item in process_ids)
        or len(set(process_ids)) != len(process_ids)
    ):
        raise ValueError("process_ids must contain unique non-empty strings")

    catalog = manufacturing.list_processes()
    if process_ids is not None:
        requested = set(process_ids)
        known = {item["process_id"] for item in catalog}
        unknown = sorted(requested - known)
        if unknown:
            raise ValueError("Unknown process_ids: " + ", ".join(unknown))
        catalog = [item for item in catalog if item["process_id"] in requested]

    def present(value: Any) -> bool:
        return not (
            value is None or value is False
            or (isinstance(value, str) and not value.strip())
            or (isinstance(value, (list, dict, tuple, set)) and not value)
        )

    ranked = []
    for process in catalog:
        required = process["required_inputs"]
        matched = [key for key in required if key in input_manifest and present(input_manifest[key])]
        missing = [key for key in required if key not in matched]
        score = round(100.0 * len(matched) / len(required), 2) if required else 100.0
        ranked.append({
            "process_id": process["process_id"],
            "name": process["name"],
            "category": process["category"],
            "score": score,
            "eligible": not missing,
            "matched_inputs": matched,
            "missing_inputs": missing,
            "validation_checks": process["validation_checks"],
            "tool_candidates": process["tool_candidates"],
            "machine_start_allowed": False,
        })
    ranked.sort(key=lambda item: (-item["score"], item["process_id"]))
    return {
        "catalog_version": "eva-engineering-selection-0.1.0",
        "selection_type": "manufacturing_process",
        "ranking_method": "equal_weight_required_input_coverage",
        "processes_considered": len(ranked),
        "recommendations": ranked[:limit],
        "engineering_approval": False,
        "physical_execution_performed": False,
    }


def rank_tools(
    *,
    process_id: str,
    required_capabilities: list[str] | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Rank registered process-compatible tools; only verified/enabled tools qualify."""
    process = manufacturing.get_process(process_id)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer from 1 to 100")
    if required_capabilities is None:
        required_capabilities = []
    if not isinstance(required_capabilities, list) or any(
        not isinstance(item, str) or not item.strip() for item in required_capabilities
    ):
        raise ValueError("required_capabilities must contain non-empty strings")
    if len(set(required_capabilities)) != len(required_capabilities):
        raise ValueError("required_capabilities must be unique")

    ranked = []
    for tool_id in process["tool_candidates"]:
        tool = tool_registry.get_tool(tool_id)
        if tool is None:
            continue
        capabilities = set(tool.get("capabilities", []))
        matched = sorted(set(required_capabilities) & capabilities)
        missing = sorted(set(required_capabilities) - capabilities)
        ready = bool(tool["enabled"] and tool["validation_status"] == "path_verified")
        score = round(100.0 * len(matched) / len(required_capabilities), 2) if required_capabilities else 100.0
        ranked.append({
            "tool_id": tool_id,
            "name": tool["name"],
            "enabled": tool["enabled"],
            "validation_status": tool["validation_status"],
            "license_type": tool["license_type"],
            "matched_capabilities": matched,
            "missing_capabilities": missing,
            "score": score,
            "eligible": ready and not missing,
            "status": "ready" if ready and not missing else (
                "capability_requirements_not_met" if missing else "not_enabled_and_validated"
            ),
            "machine_start_allowed": False,
        })
    ranked.sort(key=lambda item: (-int(item["eligible"]), -item["score"], item["tool_id"]))
    return {
        "catalog_version": "eva-engineering-selection-0.1.0",
        "selection_type": "engineering_tool",
        "process_id": process_id,
        "ranking_method": "registered_process_candidates_and_capability_overlap",
        "tools_considered": len(ranked),
        "recommendations": ranked[:limit],
        "tool_execution_performed": False,
        "machine_start_allowed": False,
    }
