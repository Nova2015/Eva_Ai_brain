import pytest
from src.engineering.calculix_material_safety import assess_calculix_material_safety_factor


def _stress(value=100.0):
    return {"status": "parsed", "stress_basis": "averaged_nodal", "unit": "consistent_with_input_deck", "maximum_von_mises_stress": value}


def test_fos_and_threshold():
    result = assess_calculix_material_safety_factor(_stress(), {"material_id": "mat-1", "properties": {"yield_strength": {"value": 250, "unit": "MPa"}}}, minimum_factor_of_safety=2.0)
    assert result["factor_of_safety"] == 2.5
    assert result["assessment"] == "meets_screening_threshold"
    assert result["engineering_result_validation"] == "screening_not_certified"


@pytest.mark.parametrize(("value", "unit"), [(250000000, "Pa"), (250000, "kPa"), (0.25, "GPa"), (250, "N/mm2"), (250, "N/mm^2")])
def test_yield_units(value, unit):
    result = assess_calculix_material_safety_factor(_stress(), {"properties": {"yield_strength": {"value": value, "unit": unit}}})
    assert result["yield_strength_mpa"] == 250.0


def test_missing_yield_and_zero_stress():
    assert assess_calculix_material_safety_factor(_stress(), {"properties": {}})["status"] == "not_assessed_missing_yield_strength"
    assert assess_calculix_material_safety_factor(_stress(0), {"properties": {"yield_strength": {"value": 250, "unit": "MPa"}}})["status"] == "assessed_zero_stress"


def test_invalid_threshold_unit_and_stress():
    with pytest.raises(ValueError, match="finite and positive"):
        assess_calculix_material_safety_factor(_stress(), {"properties": {}}, minimum_factor_of_safety=0)
    with pytest.raises(ValueError, match="unsupported unit"):
        assess_calculix_material_safety_factor(_stress(), {"properties": {"yield_strength": {"value": 2, "unit": "psi"}}})
    with pytest.raises(ValueError, match="finite and non-negative"):
        assess_calculix_material_safety_factor(_stress(float("nan")), {"properties": {}})
