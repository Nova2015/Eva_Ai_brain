from __future__ import annotations

import math
from typing import Any


def _finite_positive(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return result


def _finite_nonnegative(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return result


def _von_mises(components: list[float]) -> float:
    sxx, syy, szz, sxy, syz, szx = components
    value = (
        0.5 * (
            (sxx - syy) ** 2
            + (syy - szz) ** 2
            + (szz - sxx) ** 2
        )
        + 3.0 * (sxy**2 + syz**2 + szx**2)
    )
    result = math.sqrt(max(0.0, value))
    if not math.isfinite(result):
        raise ValueError("Recomputed von Mises stress is not finite")
    return result


def validate_calculix_stress_results(
    stress_summary: dict[str, Any],
    *,
    expected_node_count: int | None = None,
    allowable_stress: float | None = None,
    minimum_factor_of_safety: float | None = None,
    relative_tolerance: float = 1e-5,
    absolute_tolerance: float = 1e-8,
) -> dict[str, Any]:
    """Validate parsed peak averaged-nodal von Mises stress.

    Allowable stress must use the same consistent unit as the input deck.
    This is screening only, never engineering certification.
    """
    if not isinstance(stress_summary, dict):
        raise ValueError("Stress summary must be a dictionary")

    if stress_summary.get("status") != "parsed":
        raise ValueError("Stress summary must have parsed status")

    if stress_summary.get("stress_basis") != "averaged_nodal":
        raise ValueError("Only averaged-nodal stress results are supported")

    if stress_summary.get("unit") != "consistent_with_input_deck":
        raise ValueError("Stress unit metadata is missing or unsupported")

    components_expected = ["SXX", "SYY", "SZZ", "SXY", "SYZ", "SZX"]
    if stress_summary.get("components") != components_expected:
        raise ValueError("Stress tensor component metadata is invalid")

    node_count = stress_summary.get("node_count")
    if (
        isinstance(node_count, bool)
        or not isinstance(node_count, int)
        or node_count <= 0
    ):
        raise ValueError("Stress node_count must be a positive integer")

    if expected_node_count is not None:
        if (
            isinstance(expected_node_count, bool)
            or not isinstance(expected_node_count, int)
            or expected_node_count <= 0
        ):
            raise ValueError("expected_node_count must be a positive integer")
        if node_count != expected_node_count:
            raise ValueError("Stress node coverage does not match mesh node count")

    node_id = stress_summary.get("maximum_von_mises_node_id")
    if isinstance(node_id, bool) or not isinstance(node_id, int) or node_id <= 0:
        raise ValueError("Maximum-stress node ID must be a positive integer")

    maximum = stress_summary.get("maximum_von_mises_stress")
    if isinstance(maximum, bool) or not isinstance(maximum, (int, float)):
        raise ValueError("Maximum von Mises stress must be numeric")
    maximum = float(maximum)
    if not math.isfinite(maximum) or maximum < 0:
        raise ValueError("Maximum von Mises stress must be finite and non-negative")

    components = stress_summary.get("stress_tensor_components_at_maximum")
    if not isinstance(components, (list, tuple)) or len(components) != 6:
        raise ValueError("Peak stress tensor must contain six components")

    tensor: list[float] = []
    for value in components:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("Stress tensor components must be numeric")
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("Stress tensor components must be finite")
        tensor.append(value)

    recomputed = _von_mises(tensor)
    if not math.isclose(
        maximum,
        recomputed,
        rel_tol=_finite_nonnegative(relative_tolerance, "relative_tolerance"),
        abs_tol=_finite_nonnegative(absolute_tolerance, "absolute_tolerance"),
    ):
        raise ValueError("Peak von Mises stress does not match its stress tensor")

    if minimum_factor_of_safety is not None:
        minimum_factor_of_safety = _finite_positive(
            minimum_factor_of_safety, "minimum_factor_of_safety"
        )

    factor_of_safety = None
    assessment = "no_allowable_stress_provided"
    if allowable_stress is not None:
        allowable = _finite_positive(allowable_stress, "allowable_stress")
        if maximum == 0:
            assessment = "zero_stress_factor_of_safety_not_applicable"
        else:
            factor_of_safety = allowable / maximum
            assessment = (
                "meets_screening_threshold"
                if minimum_factor_of_safety is None
                or factor_of_safety >= minimum_factor_of_safety
                else "below_screening_threshold"
            )

    return {
        "status": "validated_screening",
        "node_count": node_count,
        "maximum_von_mises_stress": maximum,
        "maximum_von_mises_node_id": node_id,
        "recomputed_von_mises_stress": recomputed,
        "stress_basis": "averaged_nodal",
        "unit": "consistent_with_input_deck",
        "factor_of_safety": factor_of_safety,
        "assessment": assessment,
        "engineering_result_validation": "screening_not_certified",
        "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }
