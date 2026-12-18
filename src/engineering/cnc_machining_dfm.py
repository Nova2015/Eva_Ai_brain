"""Advisory DFM screening for CNC-machined parts.

Thresholds are configurable screening defaults, not machining standards.
This module does not generate toolpaths, select cutting parameters, or certify a part.
"""
from __future__ import annotations

import math
from typing import Any

from .materials import record_material_analysis, resolve_material_for_analysis


_DEFAULT_RULES = {
    "min_wall_thickness_mm": 1.5,
    "max_hole_depth_diameter_ratio": 4.0,
    "min_internal_corner_radius_mm": 1.0,
    "min_slot_width_tool_diameter_ratio": 1.2,
    "max_setup_count": 3.0,
    "max_surface_roughness_ra_um": 3.2,
    "min_machining_allowance_mm": 0.2,
}


def _number(value: Any, field: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be numeric")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} must be finite")
    if result < 0 or (result == 0 and not allow_zero):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{field} must be {qualifier}")
    return result


def _samples(value: Any, field: str) -> list[float]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} must be a non-empty list")
    return [_number(item, f"{field}[{i}]") for i, item in enumerate(value)]


def _features(value: Any, field: str, first: str, second: str) -> list[tuple[float, float]]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} must be a non-empty list")
    result = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"{field}[{index}] must be a dictionary")
        result.append((
            _number(item.get(first), f"{field}[{index}].{first}"),
            _number(item.get(second), f"{field}[{index}].{second}"),
        ))
    return result


def _rules(value: dict[str, Any] | None) -> dict[str, float]:
    result = dict(_DEFAULT_RULES)
    if value is None:
        return result
    if not isinstance(value, dict):
        raise ValueError("rules must be a dictionary")
    if any(not isinstance(key, str) for key in value):
        raise ValueError("DFM rule names must be strings")
    unknown = set(value) - set(result)
    if unknown:
        raise ValueError("Unsupported DFM rule overrides: " + ", ".join(sorted(unknown)))
    for key, item in value.items():
        result[key] = _number(item, f"rules.{key}")
    if not result["max_setup_count"].is_integer():
        raise ValueError("rules.max_setup_count must be an integer")
    return result


def analyze_cnc_machining_dfm(
    analysis: dict[str, Any],
    *,
    material_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run configurable CNC machining checks; output is advisory only."""
    if not isinstance(analysis, dict):
        raise ValueError("analysis must be a dictionary")
    for field, value in (
        ("material_id", material_id), ("owner_id", owner_id),
        ("workspace_id", workspace_id), ("actor_id", actor_id),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} is required")
    if actor_id != owner_id:
        raise PermissionError("Only the authenticated data owner may run this DFM analysis")

    material = resolve_material_for_analysis(
        material_id, owner_id=owner_id, workspace_id=workspace_id
    )
    thresholds = _rules(rules)
    findings: list[dict[str, Any]] = []

    def add(code: str, severity: str, message: str, **details: Any) -> None:
        findings.append({
            "code": code, "severity": severity,
            "message": message, "details": details,
        })

    walls = _samples(analysis.get("wall_thickness_samples_mm"), "wall_thickness_samples_mm")
    min_wall = min(walls)
    if min_wall < thresholds["min_wall_thickness_mm"]:
        add(
            "THIN_WALL_RISK", "review",
            "Minimum supplied wall thickness is below the configured machining screening limit; review rigidity, deflection, and workholding",
            measured_min_mm=min_wall, limit_mm=thresholds["min_wall_thickness_mm"],
        )

    holes = _features(
        analysis.get("hole_features"), "hole_features", "diameter_mm", "depth_mm"
    )
    hole_ratios = [depth / diameter for diameter, depth in holes]
    if any(not math.isfinite(ratio) for ratio in hole_ratios):
        raise ValueError("Hole depth-to-diameter ratio overflowed")
    max_hole_ratio = max(hole_ratios)
    if max_hole_ratio > thresholds["max_hole_depth_diameter_ratio"]:
        add(
            "DEEP_HOLE_RISK", "review",
            "A supplied hole depth-to-diameter ratio exceeds the configured screening limit; review drilling strategy, chip evacuation, and tool reach",
            measured_ratio=max_hole_ratio,
            limit_ratio=thresholds["max_hole_depth_diameter_ratio"],
        )

    corner_radii = _samples(
        analysis.get("internal_corner_radii_mm"), "internal_corner_radii_mm"
    )
    min_corner = min(corner_radii)
    if min_corner < thresholds["min_internal_corner_radius_mm"]:
        add(
            "SMALL_INTERNAL_CORNER_RADIUS", "review",
            "Internal corner radius is below the configured screening limit; verify cutter access and residual corner geometry",
            measured_min_mm=min_corner,
            limit_mm=thresholds["min_internal_corner_radius_mm"],
        )

    slots = _features(
        analysis.get("slot_features"), "slot_features", "width_mm", "tool_diameter_mm"
    )
    slot_ratios = [width / diameter for width, diameter in slots]
    if any(not math.isfinite(ratio) for ratio in slot_ratios):
        raise ValueError("Slot width-to-tool diameter ratio overflowed")
    min_slot_ratio = min(slot_ratios)
    if min_slot_ratio < thresholds["min_slot_width_tool_diameter_ratio"]:
        add(
            "NARROW_SLOT_RISK", "review",
            "Slot width provides insufficient clearance relative to the supplied tool diameter under the configured screening rule",
            measured_min_ratio=min_slot_ratio,
            limit_ratio=thresholds["min_slot_width_tool_diameter_ratio"],
        )

    access_review = analysis.get("tool_access_review")
    if not isinstance(access_review, bool):
        raise ValueError("tool_access_review must be a boolean")
    if not access_review:
        add(
            "TOOL_ACCESS_REVIEW", "review",
            "Tool approach, holder clearance, and collision access require engineering review",
        )

    setup_count = analysis.get("setup_count")
    if isinstance(setup_count, bool) or not isinstance(setup_count, int) or setup_count <= 0:
        raise ValueError("setup_count must be a positive integer")
    if setup_count > thresholds["max_setup_count"]:
        add(
            "MULTIPLE_SETUP_RISK", "warning",
            "Setup count exceeds the configured screening limit; review datum strategy, cumulative tolerance, and handling",
            measured_count=setup_count,
            limit_count=int(thresholds["max_setup_count"]),
        )

    required_tolerance = _number(
        analysis.get("required_tolerance_mm"), "required_tolerance_mm"
    )
    capability_tolerance = _number(
        analysis.get("process_capability_tolerance_mm"), "process_capability_tolerance_mm"
    )
    if required_tolerance < capability_tolerance:
        add(
            "TOLERANCE_CAPABILITY_RISK", "review",
            "Required tolerance is tighter than the supplied process capability estimate",
            required_tolerance_mm=required_tolerance,
            process_capability_tolerance_mm=capability_tolerance,
        )

    target_roughness = _number(
        analysis.get("target_surface_roughness_ra_um"), "target_surface_roughness_ra_um"
    )
    capability_roughness = _number(
        analysis.get("process_surface_roughness_capability_ra_um"),
        "process_surface_roughness_capability_ra_um",
    )
    if target_roughness < capability_roughness:
        add(
            "SURFACE_FINISH_CAPABILITY_RISK", "review",
            "Target surface roughness is finer than the supplied process capability estimate",
            target_ra_um=target_roughness,
            capability_ra_um=capability_roughness,
        )
    if target_roughness > thresholds["max_surface_roughness_ra_um"]:
        add(
            "SURFACE_FINISH_REVIEW", "warning",
            "Target surface roughness exceeds the configured screening value; confirm functional and cosmetic requirements",
            target_ra_um=target_roughness,
            limit_ra_um=thresholds["max_surface_roughness_ra_um"],
        )

    allowance = _number(
        analysis.get("machining_allowance_mm"), "machining_allowance_mm", allow_zero=True
    )
    if allowance < thresholds["min_machining_allowance_mm"]:
        add(
            "LOW_MACHINING_ALLOWANCE", "review",
            "Supplied machining allowance is below the configured screening minimum; verify stock condition and cleanup requirements",
            measured_mm=allowance,
            minimum_mm=thresholds["min_machining_allowance_mm"],
        )

    deburring_review = analysis.get("deburring_review")
    if not isinstance(deburring_review, bool):
        raise ValueError("deburring_review must be a boolean")
    if not deburring_review:
        add(
            "BURR_AND_EDGE_BREAK_REVIEW", "review",
            "Burr formation, edge breaks, and deburring access require engineering review",
        )

    status = "review_required" if findings else "preliminary_pass"
    ruleset = "eva-cnc-machining-dfm-0.1"
    result = {
        "analysis_type": "cnc_machining_dfm_screen",
        "ruleset_version": ruleset,
        "status": status,
        "material_id": material_id,
        "material_name": material["name"],
        "material_family": material["family"],
        "material_grade": material["grade"],
        "material_source_reference": material["source_reference"],
        "minimum_wall_thickness_mm": min_wall,
        "maximum_hole_depth_diameter_ratio": max_hole_ratio,
        "minimum_internal_corner_radius_mm": min_corner,
        "minimum_slot_width_tool_diameter_ratio": min_slot_ratio,
        "setup_count": setup_count,
        "required_tolerance_mm": required_tolerance,
        "process_capability_tolerance_mm": capability_tolerance,
        "target_surface_roughness_ra_um": target_roughness,
        "process_surface_roughness_capability_ra_um": capability_roughness,
        "machining_allowance_mm": allowance,
        "rules": thresholds,
        "findings": findings,
        "finding_count": len(findings),
        "toolpath_generation_performed": False,
        "machine_execution_performed": False,
        "engineering_approval": "not_granted",
        "advisory_only": True,
        "requires_engineer_review": True,
    }
    record_material_analysis(
        material_id,
        owner_id=owner_id,
        workspace_id=workspace_id,
        actor_id=actor_id,
        action="dfm_analysis_completed",
        details={
            "ruleset_version": ruleset,
            "status": status,
            "finding_codes": [item["code"] for item in findings],
            "rules": thresholds,
        },
    )
    return result
