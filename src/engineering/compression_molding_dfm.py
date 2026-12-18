"""Advisory DFM screening for compression-molded parts.

Thresholds are configurable screening defaults, not material or process standards.
This module does not simulate a press, calculate a validated cure cycle, or grant
engineering approval.
"""
from __future__ import annotations

import math
from typing import Any

from .materials import record_material_analysis, resolve_material_for_analysis


_DEFAULT_RULES = {
    "min_charge_mass_ratio": 0.95,
    "max_charge_mass_ratio": 1.05,
    "max_molding_pressure_mpa": 25.0,
    "max_mold_temperature_spread_c": 10.0,
    "min_cure_time_s": 30.0,
    "max_cure_time_s": 600.0,
    "max_shrinkage_percent": 3.0,
    "max_warpage_mm": 1.0,
    "max_flash_gap_mm": 0.1,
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


def _samples(value: Any, field: str, *, allow_zero: bool = False) -> list[float]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field} must be a non-empty list")
    return [
        _number(item, f"{field}[{index}]", allow_zero=allow_zero)
        for index, item in enumerate(value)
    ]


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
    if result["min_charge_mass_ratio"] > result["max_charge_mass_ratio"]:
        raise ValueError("min_charge_mass_ratio must not exceed max_charge_mass_ratio")
    if result["min_cure_time_s"] > result["max_cure_time_s"]:
        raise ValueError("min_cure_time_s must not exceed max_cure_time_s")
    return result


def analyze_compression_molding_dfm(
    analysis: dict[str, Any],
    *,
    material_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run configurable compression-molding checks; output is advisory only."""
    if not isinstance(analysis, dict):
        raise ValueError("analysis must be a dictionary")
    for field, value in (
        ("material_id", material_id),
        ("owner_id", owner_id),
        ("workspace_id", workspace_id),
        ("actor_id", actor_id),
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
            "code": code,
            "severity": severity,
            "message": message,
            "details": details,
        })

    charge_mass = _number(analysis.get("charge_mass_g"), "charge_mass_g")
    target_mass = _number(analysis.get("target_charge_mass_g"), "target_charge_mass_g")
    charge_ratio = charge_mass / target_mass
    if not math.isfinite(charge_ratio):
        raise ValueError("Charge mass ratio overflowed")
    if charge_ratio < thresholds["min_charge_mass_ratio"] or charge_ratio > thresholds["max_charge_mass_ratio"]:
        add(
            "CHARGE_MASS_OUT_OF_RANGE", "warning",
            "Charge mass differs from the supplied target screening range",
            measured_ratio=charge_ratio,
            minimum_ratio=thresholds["min_charge_mass_ratio"],
            maximum_ratio=thresholds["max_charge_mass_ratio"],
        )

    placement_review = analysis.get("charge_placement_review")
    if not isinstance(placement_review, bool):
        raise ValueError("charge_placement_review must be a boolean")
    if not placement_review:
        add(
            "CHARGE_PLACEMENT_REVIEW", "review",
            "Charge location and distribution across the cavity require engineering review",
        )

    pressure = _number(analysis.get("molding_pressure_mpa"), "molding_pressure_mpa")
    if pressure > thresholds["max_molding_pressure_mpa"]:
        add(
            "MOLDING_PRESSURE_REVIEW", "review",
            "Supplied molding pressure exceeds the configured screening limit",
            measured_mpa=pressure,
            limit_mpa=thresholds["max_molding_pressure_mpa"],
        )

    mold_temps = _samples(
        analysis.get("mold_temperature_samples_c"),
        "mold_temperature_samples_c",
        allow_zero=True,
    )
    temperature_spread = max(mold_temps) - min(mold_temps)
    if not math.isfinite(temperature_spread):
        raise ValueError("Mold temperature spread overflowed")
    if temperature_spread > thresholds["max_mold_temperature_spread_c"]:
        add(
            "MOLD_TEMPERATURE_NON_UNIFORMITY", "warning",
            "Mold temperature spread exceeds the configured screening limit",
            spread_c=temperature_spread,
            limit_c=thresholds["max_mold_temperature_spread_c"],
        )

    cure_time = _number(analysis.get("cure_time_s"), "cure_time_s")
    if cure_time < thresholds["min_cure_time_s"] or cure_time > thresholds["max_cure_time_s"]:
        add(
            "CURE_CYCLE_REVIEW", "review",
            "Supplied cure time is outside the configured screening window; validate against material and part data",
            measured_s=cure_time,
            minimum_s=thresholds["min_cure_time_s"],
            maximum_s=thresholds["max_cure_time_s"],
        )

    flash_gap = _number(analysis.get("parting_line_gap_mm"), "parting_line_gap_mm", allow_zero=True)
    if flash_gap > thresholds["max_flash_gap_mm"]:
        add(
            "FLASH_RISK", "warning",
            "Supplied parting-line gap exceeds the configured flash-risk screening limit",
            measured_mm=flash_gap,
            limit_mm=thresholds["max_flash_gap_mm"],
        )

    shrinkage = _number(
        analysis.get("estimated_shrinkage_percent"),
        "estimated_shrinkage_percent",
        allow_zero=True,
    )
    if shrinkage > thresholds["max_shrinkage_percent"]:
        add(
            "SHRINKAGE_RISK", "review",
            "Estimated shrinkage exceeds the configured screening limit",
            measured_percent=shrinkage,
            limit_percent=thresholds["max_shrinkage_percent"],
        )

    warpage = _samples(
        analysis.get("warpage_measurements_mm"),
        "warpage_measurements_mm",
        allow_zero=True,
    )
    max_warpage = max(warpage)
    if max_warpage > thresholds["max_warpage_mm"]:
        add(
            "WARPAGE_RISK", "review",
            "Measured warpage exceeds the configured screening limit",
            max_warpage_mm=max_warpage,
            limit_mm=thresholds["max_warpage_mm"],
        )

    fiber_orientation_review = analysis.get("fiber_orientation_review")
    if not isinstance(fiber_orientation_review, bool):
        raise ValueError("fiber_orientation_review must be a boolean")
    if not fiber_orientation_review:
        add(
            "FIBER_ORIENTATION_REVIEW", "review",
            "Fiber orientation, flow alignment, and resulting anisotropy require engineering review",
        )

    status = "review_required" if findings else "preliminary_pass"
    ruleset = "eva-compression-molding-dfm-0.1"
    result = {
        "analysis_type": "compression_molding_dfm_screen",
        "ruleset_version": ruleset,
        "status": status,
        "material_id": material_id,
        "material_name": material["name"],
        "material_family": material["family"],
        "material_grade": material["grade"],
        "material_source_reference": material["source_reference"],
        "charge_mass_g": charge_mass,
        "target_charge_mass_g": target_mass,
        "charge_mass_ratio": charge_ratio,
        "molding_pressure_mpa": pressure,
        "mold_temperature_spread_c": temperature_spread,
        "cure_time_s": cure_time,
        "parting_line_gap_mm": flash_gap,
        "estimated_shrinkage_percent": shrinkage,
        "max_warpage_mm": max_warpage,
        "rules": thresholds,
        "findings": findings,
        "finding_count": len(findings),
        "solver_execution_performed": False,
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
