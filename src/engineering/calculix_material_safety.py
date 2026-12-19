"""Approved-material yield-strength safety-factor screening for CalculiX."""
from __future__ import annotations

import math
from typing import Any

_YIELD_TO_MPA = {"Pa": 1e-6, "kPa": 1e-3, "MPa": 1.0, "GPa": 1e3, "N/mm2": 1.0, "N/mm^2": 1.0}


def assess_calculix_material_safety_factor(stress_summary: dict[str, Any], material: dict[str, Any], *, minimum_factor_of_safety: float | None = None) -> dict[str, Any]:
    """Yield-strength FoS screening against peak averaged-nodal von Mises stress."""
    if not isinstance(stress_summary, dict) or stress_summary.get("status") != "parsed":
        raise ValueError("A parsed CalculiX stress summary is required")
    if stress_summary.get("stress_basis") != "averaged_nodal" or stress_summary.get("unit") != "consistent_with_input_deck":
        raise ValueError("Only averaged-nodal stress with consistent input-deck units is supported")
    stress = stress_summary.get("maximum_von_mises_stress")
    if isinstance(stress, bool) or not isinstance(stress, (int, float)) or not math.isfinite(float(stress)) or stress < 0:
        raise ValueError("Maximum von Mises stress must be finite and non-negative")
    if minimum_factor_of_safety is not None:
        if isinstance(minimum_factor_of_safety, bool) or not isinstance(minimum_factor_of_safety, (int, float)) or not math.isfinite(float(minimum_factor_of_safety)) or minimum_factor_of_safety <= 0:
            raise ValueError("minimum_factor_of_safety must be finite and positive")
        minimum_factor_of_safety = float(minimum_factor_of_safety)
    props = material.get("properties") if isinstance(material, dict) else None
    yield_prop = props.get("yield_strength") if isinstance(props, dict) else None
    base = {"material_id": material.get("material_id") if isinstance(material, dict) else None,
            "stress_basis": "averaged_nodal", "maximum_von_mises_stress_mpa": float(stress),
            "engineering_result_validation": "screening_not_certified", "engineering_approval": "not_granted"}
    if yield_prop is None:
        return {**base, "status": "not_assessed_missing_yield_strength"}
    if not isinstance(yield_prop, dict) or yield_prop.get("unit") not in _YIELD_TO_MPA:
        raise ValueError("Approved material yield_strength has an unsupported unit")
    value = yield_prop.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value <= 0:
        raise ValueError("Approved material yield_strength must be finite and positive")
    yield_mpa = float(value) * _YIELD_TO_MPA[yield_prop["unit"]]
    if not math.isfinite(yield_mpa) or yield_mpa <= 0:
        raise ValueError("Converted material yield strength is invalid")
    if stress == 0:
        return {**base, "status": "assessed_zero_stress", "yield_strength_mpa": yield_mpa,
                "factor_of_safety": None, "assessment": "factor_of_safety_not_applicable"}
    factor = yield_mpa / float(stress)
    if not math.isfinite(factor):
        raise ValueError("Calculated factor of safety is not finite")
    assessment = "meets_screening_threshold" if minimum_factor_of_safety is None or factor >= minimum_factor_of_safety else "below_screening_threshold"
    return {**base, "status": "assessed_screening", "yield_strength_mpa": yield_mpa,
            "factor_of_safety": factor, "minimum_factor_of_safety": minimum_factor_of_safety,
            "assessment": assessment}


def assess_calculix_allowable_stress(
    stress_summary: dict[str, Any],
    material: dict[str, Any],
    *,
    minimum_factor_of_safety: float | None = None,
) -> dict[str, Any]:
    """Screen averaged-nodal stress against explicitly approved allowable stress."""
    if not isinstance(stress_summary, dict) or stress_summary.get("status") != "parsed":
        raise ValueError("A parsed CalculiX stress summary is required")
    if (
        stress_summary.get("stress_basis") != "averaged_nodal"
        or stress_summary.get("unit") != "consistent_with_input_deck"
    ):
        raise ValueError("Only averaged-nodal stress with consistent input-deck units is supported")

    stress = stress_summary.get("maximum_von_mises_stress")
    if (
        isinstance(stress, bool)
        or not isinstance(stress, (int, float))
        or not math.isfinite(float(stress))
        or stress < 0
    ):
        raise ValueError("Maximum von Mises stress must be finite and non-negative")

    if minimum_factor_of_safety is not None:
        if (
            isinstance(minimum_factor_of_safety, bool)
            or not isinstance(minimum_factor_of_safety, (int, float))
            or not math.isfinite(float(minimum_factor_of_safety))
            or minimum_factor_of_safety <= 0
        ):
            raise ValueError("minimum_factor_of_safety must be finite and positive")
        minimum_factor_of_safety = float(minimum_factor_of_safety)

    props = material.get("properties") if isinstance(material, dict) else None
    allowable_prop = props.get("allowable_stress") if isinstance(props, dict) else None
    base = {
        "material_id": material.get("material_id") if isinstance(material, dict) else None,
        "stress_basis": "averaged_nodal",
        "maximum_von_mises_stress_mpa": float(stress),
        "engineering_result_validation": "screening_not_certified",
        "engineering_approval": "not_granted",
        "design_acceptance": "not_granted",
    }

    if allowable_prop is None:
        return {**base, "status": "not_assessed_missing_allowable_stress"}

    if not isinstance(allowable_prop, dict) or allowable_prop.get("unit") not in _YIELD_TO_MPA:
        raise ValueError("Approved material allowable_stress has an unsupported unit")

    value = allowable_prop.get("value")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or value <= 0
    ):
        raise ValueError("Approved material allowable_stress must be finite and positive")

    allowable_mpa = float(value) * _YIELD_TO_MPA[allowable_prop["unit"]]
    if not math.isfinite(allowable_mpa) or allowable_mpa <= 0:
        raise ValueError("Converted allowable stress is invalid")

    if stress == 0:
        return {
            **base,
            "status": "assessed_zero_stress",
            "allowable_stress_mpa": allowable_mpa,
            "factor_of_safety_against_allowable": None,
            "assessment": "factor_of_safety_not_applicable",
        }

    factor = allowable_mpa / float(stress)
    if not math.isfinite(factor):
        raise ValueError("Calculated allowable-stress factor is not finite")

    assessment = (
        "meets_screening_threshold"
        if minimum_factor_of_safety is None or factor >= minimum_factor_of_safety
        else "below_screening_threshold"
    )
    return {
        **base,
        "status": "assessed_screening",
        "allowable_stress_mpa": allowable_mpa,
        "factor_of_safety_against_allowable": factor,
        "minimum_factor_of_safety": minimum_factor_of_safety,
        "assessment": assessment,
    }
