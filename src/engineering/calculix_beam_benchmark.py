"""Closed-form Euler-Bernoulli reference for a rectangular cantilever beam.

Units are mm, N and MPa (N/mm^2). The result is a verification reference,
not a substitute for a 3D elasticity solution or engineering certification.
"""
from __future__ import annotations

import math
from typing import Any


def calculate_cantilever_beam_reference(
    *,
    length_mm: float,
    width_mm: float,
    depth_mm: float,
    end_load_n: float,
    elastic_modulus_mpa: float,
) -> dict[str, Any]:
    """Return tip deflection and maximum root bending stress for a tip-loaded beam.

    The beam axis is X, width is along Z, depth is along Y, and the end load
    acts in Y. The second moment is therefore Izz = width * depth**3 / 12.
    Small-deflection, linear-elastic Euler-Bernoulli theory is assumed.
    """
    values = {
        "length_mm": length_mm,
        "width_mm": width_mm,
        "depth_mm": depth_mm,
        "end_load_n": end_load_n,
        "elastic_modulus_mpa": elastic_modulus_mpa,
    }
    for name, value in values.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a finite number")
        if not math.isfinite(value):
            raise ValueError(f"{name} must be a finite number")
    if length_mm <= 0 or width_mm <= 0 or depth_mm <= 0 or elastic_modulus_mpa <= 0:
        raise ValueError("Beam dimensions and elastic modulus must be positive")
    if end_load_n == 0:
        raise ValueError("end_load_n must be non-zero")

    inertia_mm4 = width_mm * depth_mm**3 / 12.0
    load = abs(float(end_load_n))
    tip_deflection_mm = load * length_mm**3 / (3.0 * elastic_modulus_mpa * inertia_mm4)
    root_bending_moment_nmm = load * length_mm
    maximum_bending_stress_mpa = (
        root_bending_moment_nmm * (depth_mm / 2.0) / inertia_mm4
    )
    slenderness_ratio = length_mm / depth_mm

    return {
        "benchmark": "euler_bernoulli_rectangular_cantilever_tip_load",
        "assumptions": [
            "linear elastic isotropic material",
            "small deflection and small rotation",
            "slender beam; shear deformation neglected",
            "prismatic rectangular cross-section",
            "point load applied at the free-end centroid",
            "fully fixed root; no stress concentration or local load effects",
        ],
        "unit_system": "mm-N-MPa",
        "second_moment_of_area_mm4": inertia_mm4,
        "root_bending_moment_nmm": root_bending_moment_nmm,
        "maximum_tip_deflection_mm": tip_deflection_mm,
        "maximum_root_bending_stress_mpa": maximum_bending_stress_mpa,
        "slenderness_ratio_length_over_depth": slenderness_ratio,
        "slender_beam_screening": "applicable" if slenderness_ratio >= 10.0 else "use_with_caution_shear_effects",
        "reference_status": "analytical_reference_not_certification",
    }
