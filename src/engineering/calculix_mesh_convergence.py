"""Screening-level mesh convergence comparison for validated CalculiX results.

The caller must supply a SHA-256 analysis signature derived from identical
geometry, material, loads, constraints, solver settings and unit conventions.
This module compares global maximum displacement and averaged nodal von Mises
stress; it does not certify spatial or engineering convergence.
"""
from __future__ import annotations

import math
import re
from typing import Any


_SIGNATURE = re.compile(r"^[0-9a-f]{64}$")


def assess_calculix_mesh_convergence(
    mesh_runs: list[dict[str, Any]],
    *,
    relative_tolerance: float = 0.05,
) -> dict[str, Any]:
    """Compare at least three progressively refined, same-analysis result sets."""
    if not isinstance(mesh_runs, list) or len(mesh_runs) < 3:
        raise ValueError("At least three mesh runs are required for convergence assessment")
    if (
        isinstance(relative_tolerance, bool)
        or not isinstance(relative_tolerance, (int, float))
        or not math.isfinite(relative_tolerance)
        or not 0 < relative_tolerance <= 0.5
    ):
        raise ValueError("relative_tolerance must be finite and within (0, 0.5]")

    normalized = []
    signature = None
    for index, run in enumerate(mesh_runs, 1):
        if not isinstance(run, dict):
            raise ValueError(f"Mesh run {index} must be an object")
        current_signature = run.get("analysis_signature")
        if not isinstance(current_signature, str) or not _SIGNATURE.fullmatch(current_signature):
            raise ValueError(f"Mesh run {index} requires a lowercase SHA-256 analysis_signature")
        if signature is None:
            signature = current_signature
        elif current_signature != signature:
            raise ValueError("Mesh runs do not share an identical analysis signature")

        h = run.get("characteristic_element_size_mm")
        if isinstance(h, bool) or not isinstance(h, (int, float)) or not math.isfinite(h) or h <= 0:
            raise ValueError(f"Mesh run {index} has an invalid characteristic element size")
        for field in ("node_count", "element_count"):
            value = run.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"Mesh run {index} has an invalid {field}")
        summary = run.get("result_summary")
        if not isinstance(summary, dict):
            raise ValueError(f"Mesh run {index} is missing a validated result_summary")
        displacement = summary.get("displacement")
        stress = summary.get("stress")
        if not isinstance(displacement, dict) or displacement.get("status") != "parsed":
            raise ValueError(f"Mesh run {index} is missing parsed displacement results")
        if not isinstance(stress, dict) or stress.get("status") != "parsed":
            raise ValueError(f"Mesh run {index} is missing parsed stress results")
        u = displacement.get("maximum_displacement_magnitude")
        vm = stress.get("maximum_von_mises_stress")
        for name, value in (("maximum displacement", u), ("maximum von Mises stress", vm)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f"Mesh run {index} has invalid {name}")
        normalized.append({
            "characteristic_element_size_mm": float(h),
            "node_count": run["node_count"],
            "element_count": run["element_count"],
            "maximum_displacement": float(u),
            "maximum_von_mises_stress": float(vm),
        })

    for previous, current in zip(normalized, normalized[1:]):
        if current["characteristic_element_size_mm"] >= previous["characteristic_element_size_mm"]:
            raise ValueError("Mesh runs must be ordered from coarse to strictly finer meshes")
        if current["node_count"] <= previous["node_count"] or current["element_count"] <= previous["element_count"]:
            raise ValueError("Each refined mesh must increase both node and element counts")

    coarse, fine = normalized[-2], normalized[-1]
    def relative_change(new: float, old: float) -> float:
        scale = max(abs(new), abs(old))
        if scale == 0:
            return 0.0
        return abs(new - old) / scale

    displacement_change = relative_change(
        fine["maximum_displacement"], coarse["maximum_displacement"]
    )
    stress_change = relative_change(
        fine["maximum_von_mises_stress"], coarse["maximum_von_mises_stress"]
    )
    tolerance = float(relative_tolerance)
    converged = displacement_change <= tolerance and stress_change <= tolerance
    return {
        "status": "converged_screening" if converged else "not_converged",
        "analysis_signature": signature,
        "mesh_run_count": len(normalized),
        "relative_tolerance": tolerance,
        "last_refinement": {
            "coarse_element_size_mm": coarse["characteristic_element_size_mm"],
            "fine_element_size_mm": fine["characteristic_element_size_mm"],
            "displacement_relative_change": displacement_change,
            "von_mises_relative_change": stress_change,
        },
        "metrics": {
            "maximum_displacement": fine["maximum_displacement"],
            "maximum_von_mises_stress": fine["maximum_von_mises_stress"],
            "node_count": fine["node_count"],
            "element_count": fine["element_count"],
        },
        "engineering_convergence": "screening_only_not_certified",
        "limitations": [
            "Analysis signature must be computed from identical geometry, material, loads, constraints, solver settings and units.",
            "Global maxima can move between nodes and do not establish spatial convergence.",
            "Averaged nodal stress may conceal stress concentrations and singularities.",
            "Use element/integration-point stress, local probes, mesh-quality checks and engineering review before design decisions.",
        ],
    }
