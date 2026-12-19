"""Advisory DFM screening for Resin Injection Molding (RIM) and Resin Transfer Molding (RTM).

Thresholds are configurable screening defaults, not material/process standards.
This module does not simulate resin flow, permeability, cure kinetics, or certify a part.
"""
from __future__ import annotations

import math
from typing import Any

from .materials import record_material_analysis, resolve_material_for_analysis


_DEFAULT_RULES = {
    "max_resin_viscosity_mpa_s": 500.0,
    "max_injection_pressure_mpa": 10.0,
    "max_fill_time_to_gel_ratio": 0.75,
    "max_mold_temperature_spread_c": 10.0,
    "min_fiber_volume_fraction": 0.20,
    "max_fiber_volume_fraction": 0.65,
    "max_void_content_percent": 2.0,
    "max_shrinkage_percent": 3.0,
    "max_warpage_mm": 1.0,
    "max_cure_time_s": 3600.0,
    "max_mix_ratio_deviation_percent": 5.0,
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
    if result["min_fiber_volume_fraction"] > result["max_fiber_volume_fraction"]:
        raise ValueError("min_fiber_volume_fraction must not exceed max_fiber_volume_fraction")
    return result


def analyze_rim_rtm_dfm(
    analysis: dict[str, Any],
    *,
    material_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run configurable RIM/RTM screening; output is advisory only."""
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

    viscosity = _number(analysis.get("resin_viscosity_mpa_s"), "resin_viscosity_mpa_s")
    if viscosity > thresholds["max_resin_viscosity_mpa_s"]:
        add(
            "RESIN_VISCOSITY_REVIEW", "review",
            "Resin viscosity exceeds the configured screening limit; verify temperature, resin data, and preform permeability",
            measured_mpa_s=viscosity, limit_mpa_s=thresholds["max_resin_viscosity_mpa_s"],
        )

    pressure = _number(analysis.get("injection_pressure_mpa"), "injection_pressure_mpa")
    if pressure > thresholds["max_injection_pressure_mpa"]:
        add(
            "INJECTION_PRESSURE_REVIEW", "review",
            "Injection pressure exceeds the configured screening limit; review tooling, clamping, and preform compaction",
            measured_mpa=pressure, limit_mpa=thresholds["max_injection_pressure_mpa"],
        )

    fill_time = _number(analysis.get("fill_time_s"), "fill_time_s")
    gel_time = _number(analysis.get("gel_time_s"), "gel_time_s")
    fill_ratio = fill_time / gel_time
    if not math.isfinite(fill_ratio):
        raise ValueError("Fill-time to gel-time ratio overflowed")
    if fill_ratio >= 1.0:
        add(
            "FILL_AFTER_GEL_RISK", "critical",
            "Supplied fill time is not shorter than gel time; process feasibility requires immediate engineering review",
            fill_time_s=fill_time, gel_time_s=gel_time, ratio=fill_ratio,
        )
    elif fill_ratio > thresholds["max_fill_time_to_gel_ratio"]:
        add(
            "FILL_TIME_MARGIN_LOW", "review",
            "Fill time consumes too much of the supplied gel-time window",
            fill_time_s=fill_time, gel_time_s=gel_time, ratio=fill_ratio,
            limit_ratio=thresholds["max_fill_time_to_gel_ratio"],
        )

    temperatures = _samples(
        analysis.get("mold_temperature_samples_c"),
        "mold_temperature_samples_c", allow_zero=True,
    )
    temperature_spread = max(temperatures) - min(temperatures)
    if not math.isfinite(temperature_spread):
        raise ValueError("Mold temperature spread overflowed")
    if temperature_spread > thresholds["max_mold_temperature_spread_c"]:
        add(
            "MOLD_TEMPERATURE_NON_UNIFORMITY", "warning",
            "Mold temperature spread exceeds the configured screening limit",
            spread_c=temperature_spread, limit_c=thresholds["max_mold_temperature_spread_c"],
        )

    fiber_fraction = _number(
        analysis.get("fiber_volume_fraction"), "fiber_volume_fraction", allow_zero=True
    )
    if fiber_fraction > 1.0:
        raise ValueError("fiber_volume_fraction must not exceed 1.0")
    if fiber_fraction < thresholds["min_fiber_volume_fraction"] or fiber_fraction > thresholds["max_fiber_volume_fraction"]:
        add(
            "FIBER_VOLUME_FRACTION_REVIEW", "review",
            "Fiber volume fraction is outside the configured screening window; verify laminate design and impregnation capability",
            measured_fraction=fiber_fraction,
            minimum=thresholds["min_fiber_volume_fraction"],
            maximum=thresholds["max_fiber_volume_fraction"],
        )

    compaction_review = analysis.get("preform_compaction_review")
    if not isinstance(compaction_review, bool):
        raise ValueError("preform_compaction_review must be a boolean")
    if not compaction_review:
        add(
            "PREFORM_COMPACTION_REVIEW", "review",
            "Preform fit, compaction, race-tracking, and permeability require engineering review",
        )

    venting_review = analysis.get("venting_review")
    if not isinstance(venting_review, bool):
        raise ValueError("venting_review must be a boolean")
    if not venting_review:
        add(
            "VENTING_REVIEW", "review",
            "Vent locations and air evacuation require engineering review",
        )

    vacuum = _number(
        analysis.get("vacuum_pressure_kpa_abs"), "vacuum_pressure_kpa_abs", allow_zero=True
    )
    if vacuum > 101.325:
        raise ValueError("vacuum_pressure_kpa_abs must not exceed 101.325 kPa")

    void_content = _number(
        analysis.get("measured_void_content_percent"),
        "measured_void_content_percent", allow_zero=True,
    )
    if void_content > thresholds["max_void_content_percent"]:
        add(
            "VOID_CONTENT_RISK", "review",
            "Measured void content exceeds the configured screening limit",
            measured_percent=void_content,
            limit_percent=thresholds["max_void_content_percent"],
        )

    mix_ratio = _number(analysis.get("actual_mix_ratio"), "actual_mix_ratio")
    target_mix_ratio = _number(analysis.get("target_mix_ratio"), "target_mix_ratio")
    mix_deviation = abs(mix_ratio - target_mix_ratio) / target_mix_ratio * 100.0
    if not math.isfinite(mix_deviation):
        raise ValueError("Mix-ratio deviation overflowed")
    if mix_deviation > thresholds["max_mix_ratio_deviation_percent"]:
        add(
            "RESIN_MIX_RATIO_REVIEW", "review",
            "Actual resin mix ratio differs from the supplied target beyond the configured limit",
            deviation_percent=mix_deviation,
            limit_percent=thresholds["max_mix_ratio_deviation_percent"],
        )

    cure_time = _number(analysis.get("cure_time_s"), "cure_time_s")
    if cure_time > thresholds["max_cure_time_s"]:
        add(
            "CURE_CYCLE_REVIEW", "review",
            "Supplied cure time exceeds the configured screening limit; validate cure kinetics against approved material data",
            measured_s=cure_time, limit_s=thresholds["max_cure_time_s"],
        )

    shrinkage = _number(
        analysis.get("estimated_shrinkage_percent"),
        "estimated_shrinkage_percent", allow_zero=True,
    )
    if shrinkage > thresholds["max_shrinkage_percent"]:
        add(
            "SHRINKAGE_RISK", "review",
            "Estimated shrinkage exceeds the configured screening limit",
            measured_percent=shrinkage, limit_percent=thresholds["max_shrinkage_percent"],
        )

    warpage = _samples(
        analysis.get("warpage_measurements_mm"),
        "warpage_measurements_mm", allow_zero=True,
    )
    max_warpage = max(warpage)
    if max_warpage > thresholds["max_warpage_mm"]:
        add(
            "WARPAGE_RISK", "review",
            "Measured warpage exceeds the configured screening limit",
            max_warpage_mm=max_warpage, limit_mm=thresholds["max_warpage_mm"],
        )

    status = "review_required" if findings else "preliminary_pass"
    ruleset = "eva-rim-rtm-dfm-0.1"
    result = {
        "analysis_type": "rim_rtm_dfm_screen",
        "ruleset_version": ruleset,
        "status": status,
        "material_id": material_id,
        "material_name": material["name"],
        "material_family": material["family"],
        "material_grade": material["grade"],
        "material_source_reference": material["source_reference"],
        "resin_viscosity_mpa_s": viscosity,
        "injection_pressure_mpa": pressure,
        "fill_time_s": fill_time,
        "gel_time_s": gel_time,
        "fill_time_to_gel_time_ratio": fill_ratio,
        "mold_temperature_spread_c": temperature_spread,
        "fiber_volume_fraction": fiber_fraction,
        "vacuum_pressure_kpa_abs": vacuum,
        "measured_void_content_percent": void_content,
        "mix_ratio_deviation_percent": mix_deviation,
        "cure_time_s": cure_time,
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
