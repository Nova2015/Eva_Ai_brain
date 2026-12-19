import math

import pytest

from src.engineering.calculix_stress_validation import (
    validate_calculix_stress_results,
)


def _summary():
    return {
        "status": "parsed",
        "node_count": 8,
        "components": ["SXX", "SYY", "SZZ", "SXY", "SYZ", "SZX"],
        "maximum_von_mises_stress": 10.0,
        "maximum_von_mises_node_id": 1,
        "stress_tensor_components_at_maximum": [
            10.0, 0.0, 0.0, 0.0, 0.0, 0.0
        ],
        "unit": "consistent_with_input_deck",
        "stress_basis": "averaged_nodal",
    }


def test_valid_stress_result_is_screening_only():
    result = validate_calculix_stress_results(_summary())

    assert result["status"] == "validated_screening"
    assert result["maximum_von_mises_stress"] == pytest.approx(10.0)
    assert result["recomputed_von_mises_stress"] == pytest.approx(10.0)
    assert result["stress_basis"] == "averaged_nodal"
    assert result["engineering_result_validation"] == "screening_not_certified"
    assert result["solver_execution_performed"] is False
    assert result["engineering_approval"] == "not_granted"


def test_allowable_stress_and_factor_of_safety():
    result = validate_calculix_stress_results(
        _summary(),
        allowable_stress=30.0,
        minimum_factor_of_safety=2.0,
    )

    assert result["factor_of_safety"] == pytest.approx(3.0)
    assert result["assessment"] == "meets_screening_threshold"


def test_factor_of_safety_below_threshold():
    result = validate_calculix_stress_results(
        _summary(),
        allowable_stress=15.0,
        minimum_factor_of_safety=2.0,
    )

    assert result["factor_of_safety"] == pytest.approx(1.5)
    assert result["assessment"] == "below_screening_threshold"


def test_expected_mesh_node_count_must_match():
    with pytest.raises(ValueError, match="node coverage"):
        validate_calculix_stress_results(
            _summary(), expected_node_count=9
        )


def test_rejects_mismatched_von_mises_tensor():
    summary = _summary()
    summary["maximum_von_mises_stress"] = 11.0

    with pytest.raises(ValueError, match="does not match"):
        validate_calculix_stress_results(summary)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "failed"),
        ("stress_basis", "element_integration_point"),
        ("unit", "MPa"),
        ("components", ["SXX", "SYY"]),
        ("node_count", 0),
        ("maximum_von_mises_node_id", 0),
        ("maximum_von_mises_stress", math.inf),
        ("stress_tensor_components_at_maximum", [1.0] * 5),
    ],
)
def test_rejects_invalid_stress_metadata_and_values(field, value):
    summary = _summary()
    summary[field] = value

    with pytest.raises(ValueError):
        validate_calculix_stress_results(summary)


@pytest.mark.parametrize("value", [-1, math.inf, math.nan, True])
def test_rejects_invalid_allowable_stress(value):
    with pytest.raises(ValueError, match="allowable_stress"):
        validate_calculix_stress_results(
            _summary(), allowable_stress=value
        )


def test_zero_stress_has_no_infinite_factor_of_safety():
    summary = _summary()
    summary["maximum_von_mises_stress"] = 0.0
    summary["stress_tensor_components_at_maximum"] = [0.0] * 6

    result = validate_calculix_stress_results(
        summary, allowable_stress=100.0
    )

    assert result["factor_of_safety"] is None
    assert result["assessment"] == "zero_stress_factor_of_safety_not_applicable"


@pytest.mark.parametrize("value", [-1, math.inf, math.nan, True])
def test_rejects_invalid_tolerances(value):
    with pytest.raises(ValueError):
        validate_calculix_stress_results(
            _summary(), relative_tolerance=value
        )


def test_zero_tolerances_are_allowed():
    result = validate_calculix_stress_results(
        _summary(),
        relative_tolerance=0,
        absolute_tolerance=0,
    )

    assert result["status"] == "validated_screening"


def test_rejects_non_dictionary_summary():
    with pytest.raises(ValueError, match="dictionary"):
        validate_calculix_stress_results([])
