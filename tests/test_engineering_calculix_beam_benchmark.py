import math

import pytest

from src.engineering.calculix_beam_benchmark import calculate_cantilever_beam_reference


def test_rectangular_cantilever_reference_matches_closed_form():
    result = calculate_cantilever_beam_reference(
        length_mm=100.0,
        width_mm=10.0,
        depth_mm=20.0,
        end_load_n=100.0,
        elastic_modulus_mpa=210000.0,
    )
    inertia = 10.0 * 20.0**3 / 12.0
    assert result["second_moment_of_area_mm4"] == pytest.approx(inertia)
    assert result["maximum_tip_deflection_mm"] == pytest.approx(
        100.0 * 100.0**3 / (3.0 * 210000.0 * inertia)
    )
    assert result["maximum_root_bending_stress_mpa"] == pytest.approx(
        100.0 * 100.0 * 10.0 / (2.0 * inertia)
    )
    assert result["slender_beam_screening"] == "applicable"
    assert result["reference_status"] == "analytical_reference_not_certification"


def test_cantilever_reference_uses_load_magnitude_for_signed_end_load():
    positive = calculate_cantilever_beam_reference(
        length_mm=200, width_mm=20, depth_mm=10, end_load_n=50,
        elastic_modulus_mpa=70000,
    )
    negative = calculate_cantilever_beam_reference(
        length_mm=200, width_mm=20, depth_mm=10, end_load_n=-50,
        elastic_modulus_mpa=70000,
    )
    assert negative["maximum_tip_deflection_mm"] == pytest.approx(
        positive["maximum_tip_deflection_mm"]
    )
    assert negative["maximum_root_bending_stress_mpa"] == pytest.approx(
        positive["maximum_root_bending_stress_mpa"]
    )


@pytest.mark.parametrize("field,value", [
    ("length_mm", 0), ("width_mm", -1), ("depth_mm", 0),
    ("end_load_n", 0), ("elastic_modulus_mpa", 0),
    ("length_mm", math.inf), ("depth_mm", True),
])
def test_cantilever_reference_rejects_invalid_inputs(field, value):
    args = {
        "length_mm": 100.0, "width_mm": 10.0, "depth_mm": 20.0,
        "end_load_n": 100.0, "elastic_modulus_mpa": 210000.0,
    }
    args[field] = value
    with pytest.raises(ValueError):
        calculate_cantilever_beam_reference(**args)


def test_short_beam_is_flagged_for_shear_deformation_caution():
    result = calculate_cantilever_beam_reference(
        length_mm=50, width_mm=20, depth_mm=10, end_load_n=100,
        elastic_modulus_mpa=210000,
    )
    assert result["slender_beam_screening"] == "use_with_caution_shear_effects"
