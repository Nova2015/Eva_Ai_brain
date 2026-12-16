import math

import pytest

from src.engineering.unit_system import (
    convert_length,
    from_mm,
    length_unit_metadata,
    normalize_length_unit,
    to_mm,
    vector_to_mm,
)


@pytest.mark.parametrize(
    "unit,value,expected",
    [
        ("mm", 25.4, 25.4),
        ("cm", 2.54, 25.4),
        ("m", 0.0254, 25.4),
        ("in", 1, 25.4),
        ("inch", 1, 25.4),
        ("inches", 1, 25.4),
        ("millimetres", 25.4, 25.4),
    ],
)
def test_to_mm_normalizes_supported_user_units(unit, value, expected):
    assert to_mm(value, unit) == pytest.approx(expected)


@pytest.mark.parametrize(
    "unit,expected",
    [("mm", 25.4), ("cm", 2.54), ("m", 0.0254), ("inch", 1.0)],
)
def test_from_mm_converts_to_display_unit(unit, expected):
    assert from_mm(25.4, unit) == pytest.approx(expected)


@pytest.mark.parametrize("unit", ["mm", "cm", "m", "inch"])
def test_round_trip_conversion_preserves_length(unit):
    original = 123.456789
    assert convert_length(convert_length(original, unit, "mm"), "mm", unit) == pytest.approx(original)


def test_vector_conversion_uses_one_declared_unit_for_all_coordinates():
    assert vector_to_mm([1, 2, 3], "cm") == [10.0, 20.0, 30.0]


@pytest.mark.parametrize("unit,canonical", [
    ("MM", "mm"), ("millimeter", "mm"), ("CM", "cm"),
    ("meter", "m"), ("in", "inch"), ("inches", "inch"),
])
def test_unit_aliases_are_normalized(unit, canonical):
    assert normalize_length_unit(unit) == canonical


@pytest.mark.parametrize("unit", ["", "ft", "yard", None, 12])
def test_unknown_or_non_string_units_are_rejected(unit):
    with pytest.raises(ValueError):
        normalize_length_unit(unit)


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), -float("inf"), "bad"])
def test_non_finite_boolean_or_non_numeric_lengths_are_rejected(value):
    with pytest.raises(ValueError):
        to_mm(value, "mm")


def test_conversion_overflow_is_rejected():
    with pytest.raises(ValueError, match="overflow"):
        to_mm(1e308, "m")


@pytest.mark.parametrize("values", [[1, 2], [1, 2, 3, 4], "123", None])
def test_vector_requires_exactly_three_values(values):
    with pytest.raises(ValueError):
        vector_to_mm(values, "mm")


def test_metadata_keeps_internal_and_step_units_in_mm():
    assert length_unit_metadata("in", "cm") == {
        "input_unit": "inch",
        "display_unit": "cm",
        "internal_unit": "mm",
        "step_export_unit": "mm",
    }
