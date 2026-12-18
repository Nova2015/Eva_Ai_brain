"""Advisory DFM screening for blow-molded parts."""
from __future__ import annotations

import math
from typing import Any

from .materials import record_material_analysis, resolve_material_for_analysis


_DEFAULT_RULES = {
    "max_parison_wall_variation_ratio": 1.5,
    "max_final_wall_variation_ratio": 1.5,
    "max_cooling_temperature_spread_c": 10.0,
    "max_shrinkage_percent": 3.0,
    "max_warpage_mm": 1.0,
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
        raise ValueError(f"{field} must be {'non-negative' if allow_zero else 'positive'}")
    return result


def _samples(value: Any, field: str, *, allow_zero: bool = False) -> list[float]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    result = [_number(item, f"{field}[{i}]", allow_zero=allow_zero)
              for i, item in enumerate(value)]
    if not result:
        raise ValueError(f"{field} must not be empty")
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
    return result


def analyze_blow_molding_dfm(
    analysis: dict[str, Any],
    *,
    material_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run advisory checks; this is not simulation or engineering certification."""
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

    parison = _samples(
        analysis.get("parison_wall_thickness_samples_mm"),
        "parison_wall_thickness_samples_mm",
    )
    final_wall = _samples(
        analysis.get("final_wall_thickness_samples_mm"),
        "final_wall_thickness_samples_mm",
    )

    parison_ratio = max(parison) / min(parison)
    final_ratio = max(final_wall) / min(final_wall)
    if not math.isfinite(parison_ratio) or not math.isfinite(final_ratio):
        raise ValueError("Wall thickness variation ratio overflowed")

    if parison_ratio > thresholds["max_parison_wall_variation_ratio"]:
        add(
            "PARISON_WALL_VARIATION", "warning",
            "Parison wall thickness variation exceeds the configured screening limit",
            ratio=parison_ratio,
            limit=thresholds["max_parison_wall_variation_ratio"],
        )
    if final_ratio > thresholds["max_final_wall_variation_ratio"]:
        add(
            "FINAL_WALL_VARIATION", "warning",
            "Final part wall thickness variation exceeds the configured screening limit",
            ratio=final_ratio,
            limit=thresholds["max_final_wall_variation_ratio"],
        )

    for field, code, label in (
        ("pinch_off_review", "PINCH_OFF_REVIEW", "Pinch-off design"),
        ("venting_review", "VENTING_REVIEW", "Mold venting"),
    ):
        value = analysis.get(field)
        if not isinstance(value, bool):
            raise ValueError(f"{field} must be a boolean")
        if not value:
            add(code, "review", f"{label} requires engineering review")

    cooling = _samples(
        analysis.get("cooling_temperature_samples_c"),
        "cooling_temperature_samples_c",
        allow_zero=True,
    )
    cooling_spread = max(cooling) - min(cooling)
    if cooling_spread > thresholds["max_cooling_temperature_spread_c"]:
        add(
            "COOLING_NON_UNIFORMITY", "warning",
            "Cooling temperature spread exceeds the configured screening limit",
            spread_c=cooling_spread,
            limit_c=thresholds["max_cooling_temperature_spread_c"],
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

    status = "review_required" if findings else "preliminary_pass"
    result = {
        "analysis_type": "blow_molding_dfm_screen",
        "ruleset_version": "eva-blow-molding-dfm-0.1",
        "status": status,
        "material_id": material_id,
        "material_name": material["name"],
        "material_family": material["family"],
        "material_grade": material["grade"],
        "material_source_reference": material["source_reference"],
        "parison_wall_thickness_variation_ratio": parison_ratio,
        "final_wall_thickness_variation_ratio": final_ratio,
        "cooling_temperature_spread_c": cooling_spread,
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
            "ruleset_version": "eva-blow-molding-dfm-0.1",
            "status": status,
            "finding_codes": [item["code"] for item in findings],
            "rules": thresholds,
        },
    )
    return result
