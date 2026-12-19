"""Advisory DFM screening for thermoformed parts."""
from __future__ import annotations

import math
from typing import Any

from .materials import record_material_analysis, resolve_material_for_analysis


_DEFAULT_RULES = {
    "max_sheet_thickness_variation_ratio": 1.5,
    "max_draw_ratio": 2.5,
    "min_corner_radius_to_sheet_ratio": 1.0,
    "min_draft_angle_deg": 3.0,
    "max_heating_temperature_spread_c": 10.0,
    "max_cooling_temperature_spread_c": 10.0,
    "max_shrinkage_percent": 3.0,
    "max_warpage_mm": 1.0,
    "min_trimming_allowance_mm": 2.0,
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
        result[key] = _number(
            item, f"rules.{key}",
            allow_zero=(key == "min_draft_angle_deg"
                        or key == "min_corner_radius_to_sheet_ratio"
                        or key == "min_trimming_allowance_mm"),
        )
    return result


def analyze_thermoforming_dfm(
    analysis: dict[str, Any],
    *,
    material_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run configurable screening checks; this is not simulation or certification."""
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

    sheet = _samples(
        analysis.get("sheet_thickness_samples_mm"),
        "sheet_thickness_samples_mm",
    )
    sheet_ratio = max(sheet) / min(sheet)
    if not math.isfinite(sheet_ratio):
        raise ValueError("Sheet thickness variation ratio overflowed")
    if sheet_ratio > thresholds["max_sheet_thickness_variation_ratio"]:
        add(
            "SHEET_THICKNESS_VARIATION", "warning",
            "Sheet thickness variation exceeds the configured screening limit",
            ratio=sheet_ratio,
            limit=thresholds["max_sheet_thickness_variation_ratio"],
        )

    draw_ratio = _number(analysis.get("draw_ratio"), "draw_ratio")
    if draw_ratio > thresholds["max_draw_ratio"]:
        add(
            "DRAW_RATIO_REVIEW", "review",
            "Draw ratio exceeds the configured screening limit; thinning and process capability require review",
            measured_ratio=draw_ratio, limit=thresholds["max_draw_ratio"],
        )

    sheet_reference = min(sheet)
    corners = _samples(
        analysis.get("corner_radius_samples_mm"),
        "corner_radius_samples_mm",
    )
    corner_ratios = [radius / sheet_reference for radius in corners]
    if any(not math.isfinite(ratio) for ratio in corner_ratios):
        raise ValueError("Corner radius ratio overflowed")
    low_corner = [
        {"index": index, "ratio": ratio}
        for index, ratio in enumerate(corner_ratios)
        if ratio < thresholds["min_corner_radius_to_sheet_ratio"]
    ]
    if low_corner:
        add(
            "CORNER_RADIUS_THINNING_RISK", "warning",
            "One or more corner radii are below the configured radius-to-sheet screening ratio",
            locations=low_corner,
            minimum_ratio=thresholds["min_corner_radius_to_sheet_ratio"],
        )

    raw_draft = analysis.get("draft_angles_deg")
    if not isinstance(raw_draft, list) or not raw_draft:
        raise ValueError("draft_angles_deg must be a non-empty list")
    draft = [
        _number(angle, f"draft_angles_deg[{index}]", allow_zero=True)
        for index, angle in enumerate(raw_draft)
    ]
    low_draft = [
        {"index": index, "angle_deg": angle}
        for index, angle in enumerate(draft)
        if angle < thresholds["min_draft_angle_deg"]
    ]
    if low_draft:
        add(
            "LOW_DRAFT_ANGLE", "warning",
            "One or more draft angles are below the configured screening minimum",
            measurements=low_draft,
            minimum_deg=thresholds["min_draft_angle_deg"],
        )

    heating = _samples(
        analysis.get("heating_temperature_samples_c"),
        "heating_temperature_samples_c", allow_zero=True,
    )
    heating_spread = max(heating) - min(heating)
    if not math.isfinite(heating_spread):
        raise ValueError("Heating temperature spread overflowed")
    if heating_spread > thresholds["max_heating_temperature_spread_c"]:
        add(
            "HEATING_NON_UNIFORMITY", "warning",
            "Heating temperature spread exceeds the configured screening limit",
            spread_c=heating_spread,
            limit_c=thresholds["max_heating_temperature_spread_c"],
        )

    cooling = _samples(
        analysis.get("cooling_temperature_samples_c"),
        "cooling_temperature_samples_c", allow_zero=True,
    )
    cooling_spread = max(cooling) - min(cooling)
    if not math.isfinite(cooling_spread):
        raise ValueError("Cooling temperature spread overflowed")
    if cooling_spread > thresholds["max_cooling_temperature_spread_c"]:
        add(
            "COOLING_NON_UNIFORMITY", "warning",
            "Cooling temperature spread exceeds the configured screening limit",
            spread_c=cooling_spread,
            limit_c=thresholds["max_cooling_temperature_spread_c"],
        )

    shrinkage = _number(
        analysis.get("estimated_shrinkage_percent"),
        "estimated_shrinkage_percent", allow_zero=True,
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
        "warpage_measurements_mm", allow_zero=True,
    )
    max_warpage = max(warpage)
    if max_warpage > thresholds["max_warpage_mm"]:
        add(
            "WARPAGE_RISK", "review",
            "Measured warpage exceeds the configured screening limit",
            max_warpage_mm=max_warpage,
            limit_mm=thresholds["max_warpage_mm"],
        )

    trimming = _number(
        analysis.get("trimming_allowance_mm"),
        "trimming_allowance_mm", allow_zero=True,
    )
    if trimming < thresholds["min_trimming_allowance_mm"]:
        add(
            "TRIMMING_ALLOWANCE_REVIEW", "review",
            "Trimming allowance is below the configured screening minimum",
            measured_mm=trimming,
            minimum_mm=thresholds["min_trimming_allowance_mm"],
        )

    webbing_review = analysis.get("webbing_review")
    if not isinstance(webbing_review, bool):
        raise ValueError("webbing_review must be a boolean")
    if not webbing_review:
        add(
            "WEBBING_REVIEW", "review",
            "Webbing risk requires engineering review of part spacing and forming geometry",
        )

    status = "review_required" if findings else "preliminary_pass"
    result = {
        "analysis_type": "thermoforming_dfm_screen",
        "ruleset_version": "eva-thermoforming-dfm-0.1",
        "status": status,
        "material_id": material_id,
        "material_name": material["name"],
        "material_family": material["family"],
        "material_grade": material["grade"],
        "material_source_reference": material["source_reference"],
        "sheet_thickness_variation_ratio": sheet_ratio,
        "draw_ratio": draw_ratio,
        "heating_temperature_spread_c": heating_spread,
        "cooling_temperature_spread_c": cooling_spread,
        "estimated_shrinkage_percent": shrinkage,
        "max_warpage_mm": max_warpage,
        "trimming_allowance_mm": trimming,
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
            "ruleset_version": "eva-thermoforming-dfm-0.1",
            "status": status,
            "finding_codes": [item["code"] for item in findings],
            "rules": thresholds,
        },
    )
    return result
