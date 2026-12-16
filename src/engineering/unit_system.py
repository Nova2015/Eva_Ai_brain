"""Canonical length-unit conversion for EVA engineering.

All geometry calculations and neutral CAD exchange coordinates are normalized to mm.
This module performs numeric conversion only; it does not modify CAD documents.
"""
from __future__ import annotations

import math
from typing import Any, Iterable


_UNIT_TO_MM = {
    "mm": 1.0,
    "millimeter": 1.0,
    "millimeters": 1.0,
    "millimetre": 1.0,
    "millimetres": 1.0,
    "cm": 10.0,
    "centimeter": 10.0,
    "centimeters": 10.0,
    "centimetre": 10.0,
    "centimetres": 10.0,
    "m": 1000.0,
    "meter": 1000.0,
    "meters": 1000.0,
    "metre": 1000.0,
    "metres": 1000.0,
    "in": 25.4,
    "inch": 25.4,
    "inches": 25.4,
}

_CANONICAL_UNITS = {"mm", "cm", "m", "inch"}


def normalize_length_unit(unit: str) -> str:
    """Return a supported canonical unit name; reject unknown/non-string values."""
    if not isinstance(unit, str):
        raise ValueError("Length unit must be a string")
    key = unit.strip().lower()
    factor = _UNIT_TO_MM.get(key)
    if factor is None:
        raise ValueError(f"Unsupported length unit: {unit!r}")
    if factor == 1.0:
        return "mm"
    if factor == 10.0:
        return "cm"
    if factor == 1000.0:
        return "m"
    return "inch"


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be numeric, not boolean")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def to_mm(value: Any, unit: str, *, field: str = "length") -> float:
    """Convert a finite length from a supported user unit into millimetres."""
    canonical = normalize_length_unit(unit)
    number = _finite_number(value, field)
    result = number * _UNIT_TO_MM[canonical]
    if not math.isfinite(result):
        raise ValueError(f"{field} overflowed during conversion to mm")
    return result


def from_mm(value_mm: Any, unit: str, *, field: str = "length") -> float:
    """Convert a finite canonical millimetre length into a requested display unit."""
    canonical = normalize_length_unit(unit)
    number = _finite_number(value_mm, field)
    result = number / _UNIT_TO_MM[canonical]
    if not math.isfinite(result):
        raise ValueError(f"{field} overflowed during conversion from mm")
    return result


def convert_length(value: Any, from_unit: str, to_unit: str, *, field: str = "length") -> float:
    """Convert a finite length between supported units through canonical mm."""
    return from_mm(to_mm(value, from_unit, field=field), to_unit, field=field)


def vector_to_mm(values: Iterable[Any], unit: str, *, field: str = "vector") -> list[float]:
    """Convert a 3D coordinate/vector into canonical mm, requiring exactly 3 values."""
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{field} must contain exactly three numeric values")
    try:
        items = list(values)
    except TypeError as exc:
        raise ValueError(f"{field} must contain exactly three numeric values") from exc
    if len(items) != 3:
        raise ValueError(f"{field} must contain exactly three numeric values")
    return [to_mm(value, unit, field=f"{field}[{index}]") for index, value in enumerate(items)]


def length_unit_metadata(input_unit: str, display_unit: str) -> dict[str, str]:
    """Describe user-facing units while declaring mm as the canonical geometry unit."""
    return {
        "input_unit": normalize_length_unit(input_unit),
        "display_unit": normalize_length_unit(display_unit),
        "internal_unit": "mm",
        "step_export_unit": "mm",
    }
