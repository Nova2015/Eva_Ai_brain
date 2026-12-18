"""CalculiX modal-analysis input validation and eigenfrequency parsing.

This module is deliberately separate from the linear-static result validator.
It does not execute a solver or certify a structure.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any


_MAX_REQUESTED_MODES = 50
_DENSITY_TO_TONNE_PER_MM3 = {
    "kg/m3": 1e-12,
    "kg/m^3": 1e-12,
    "g/cm3": 1e-9,
    "g/cm^3": 1e-9,
    "kg/mm3": 1e-3,
    "kg/mm^3": 1e-3,
    "tonne/mm3": 1.0,
    "tonne/mm^3": 1.0,
}


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def density_to_tonne_per_mm3(value: Any, unit: str) -> float:
    """Convert mass density to the consistent mm-N-MPa-s mass unit (tonne)."""
    density = _finite_number(value, "density")
    if density <= 0:
        raise ValueError("density must be positive")
    if not isinstance(unit, str):
        raise ValueError("density unit must be explicitly supported")
    factor = _DENSITY_TO_TONNE_PER_MM3.get(unit.strip().casefold())
    if factor is None:
        raise ValueError("Unsupported density unit; use kg/m3, g/cm3, kg/mm3 or tonne/mm3")
    converted = density * factor
    if not math.isfinite(converted) or converted <= 0:
        raise ValueError("Converted density is outside the supported numeric range")
    return converted


def validate_modal_analysis_request(
    *, requested_modes: Any, density_value: Any, density_unit: str,
    lower_frequency: Any = 0.0, upper_frequency: Any = None,
) -> dict[str, Any]:
    """Validate bounded mode count, positive density and optional frequency range."""
    if isinstance(requested_modes, bool) or not isinstance(requested_modes, int):
        raise ValueError("requested_modes must be an integer")
    if not 1 <= requested_modes <= _MAX_REQUESTED_MODES:
        raise ValueError(f"requested_modes must be between 1 and {_MAX_REQUESTED_MODES}")
    lower = _finite_number(lower_frequency, "lower_frequency")
    if lower < 0:
        raise ValueError("lower_frequency must be non-negative")
    upper = None if upper_frequency is None else _finite_number(
        upper_frequency, "upper_frequency"
    )
    if upper is not None and upper <= lower:
        raise ValueError("upper_frequency must be greater than lower_frequency")
    return {
        "analysis_type": "modal_frequency",
        "requested_modes": requested_modes,
        "density_tonne_per_mm3": density_to_tonne_per_mm3(
            density_value, density_unit
        ),
        "density_source_unit": density_unit.strip(),
        "frequency_range_cycles_per_time": {
            "lower": lower,
            "upper": upper,
        },
        "unit_system": "mm-N-MPa-s",
        "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }


def parse_calculix_modal_frequencies(
    dat_path: str | Path, *, requested_modes: int,
) -> dict[str, Any]:
    """Parse CalculiX's EIGENVALUE OUTPUT section from a .dat file.

    The native CCX report identifies the section with spaced lettering and
    places five report/header lines before the numeric rows. A compact
    labelled-table form is also accepted for isolated parser fixtures.
    """
    if isinstance(requested_modes, bool) or not isinstance(requested_modes, int):
        raise ValueError("requested_modes must be an integer")
    if not 1 <= requested_modes <= _MAX_REQUESTED_MODES:
        raise ValueError("requested_modes is outside the supported range")
    path = Path(dat_path)
    if path.is_symlink():
        raise PermissionError("CalculiX modal .dat file must not be a symlink")
    if not path.is_file():
        raise ValueError("CalculiX modal .dat file is missing or not a regular file")

    number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][+-]?\d+)?"
    row_pattern = re.compile(
        rf"^\s*(\d+)\s+({number})\s+({number})\s+({number})\s+({number})\s*$"
    )
    rows: list[dict[str, Any]] = []
    native_section = False
    legacy_header = False
    native_skip = 0
    started_rows = False
    try:
        with path.open("r", encoding="ascii", errors="strict") as stream:
            for line in stream:
                if len(line) > 1024 * 1024:
                    raise ValueError("CalculiX modal .dat contains an oversized line")
                folded = " ".join(line.upper().split())
                compact = re.sub(r"\s+", "", line.upper())
                if "EIGENVALUEOUTPUT" in compact:
                    native_section = True
                    native_skip = 5
                    legacy_header = False
                    started_rows = False
                    rows = []
                    continue
                if native_section and native_skip:
                    native_skip -= 1
                    continue
                if not native_section and (
                    "MODE NO" in folded and "EIGENVALUE" in folded and "FREQUENCY" in folded
                ):
                    legacy_header = True
                    started_rows = False
                    rows = []
                    continue
                if not native_section and not legacy_header:
                    continue
                stripped = line.strip()
                if not stripped:
                    if started_rows:
                        break
                    continue
                match = row_pattern.match(line)
                if not match:
                    if started_rows:
                        break
                    # Native reports can contain a separator line after the
                    # five-line preamble; ignore it until the first data row.
                    continue
                mode_number = int(match.group(1))
                values = [
                    float(value.replace("D", "E").replace("d", "e"))
                    for value in match.groups()[1:]
                ]
                if mode_number <= 0 or any(
                    row["mode_number"] == mode_number for row in rows
                ):
                    raise ValueError("CalculiX modal table contains an invalid or duplicate mode number")
                if not all(math.isfinite(value) for value in values):
                    raise ValueError("CalculiX modal table contains non-finite values")
                eigenvalue, angular, cycles, imaginary = values
                rows.append({
                    "mode_number": mode_number,
                    "eigenvalue": eigenvalue,
                    "angular_frequency_rad_per_time": angular,
                    "frequency_cycles_per_time": cycles,
                    "imaginary_frequency_rad_per_time": imaginary,
                    "mode_stability": (
                        "unstable_or_complex"
                        if eigenvalue < 0 or abs(imaginary) > 1e-12
                        else "real_positive_or_zero"
                    ),
                })
                started_rows = True
                if len(rows) > _MAX_REQUESTED_MODES:
                    raise ValueError("CalculiX modal table exceeds the supported mode limit")
    except (OSError, UnicodeError) as exc:
        raise ValueError("CalculiX modal .dat results could not be read") from exc

    if not rows:
        raise ValueError("CalculiX .dat result is missing the eigenfrequency table")
    if [row["mode_number"] for row in rows] != list(range(1, len(rows) + 1)):
        raise ValueError("CalculiX modal table mode numbers must be consecutive from 1")
    return {
        "status": "parsed",
        "mode_count": len(rows),
        "requested_mode_count": requested_modes,
        "requested_mode_count_satisfied": len(rows) >= requested_modes,
        "modes": rows,
        "frequency_unit": "cycles_per_input_time_unit",
        "angular_frequency_unit": "radians_per_input_time_unit",
        "engineering_result_validation": "parsed_not_certified",
    }



def parse_calculix_modal_shapes(
    frd_path: str | Path, *, requested_modes: int,
) -> dict[str, Any]:
    """Parse ASCII CalculiX FRD DISP result blocks as ordered modal datasets.

    CalculiX writes one DISP result block for each frequency mode. The FRD
    dataset order is used as the mode index; binary FRD output is rejected.
    """
    if isinstance(requested_modes, bool) or not isinstance(requested_modes, int):
        raise ValueError("requested_modes must be an integer")
    if not 1 <= requested_modes <= _MAX_REQUESTED_MODES:
        raise ValueError("requested_modes is outside the supported range")
    path = Path(frd_path)
    if path.is_symlink():
        raise PermissionError("CalculiX modal .frd file must not be a symlink")
    if not path.is_file():
        raise ValueError("CalculiX modal .frd file is missing or not a regular file")

    modes: list[dict[str, Any]] = []
    active = False
    components: list[str] = []
    displacements: dict[int, tuple[float, float, float]] = {}
    block_count = 0
    try:
        with path.open("r", encoding="ascii", errors="strict") as stream:
            for line in stream:
                if len(line) > 1024 * 1024:
                    raise ValueError("CalculiX modal .frd contains an oversized record")
                record = line[1:3] if len(line) >= 3 else ""
                if record == "-4":
                    if active:
                        raise ValueError("CalculiX modal .frd contains a nested result block")
                    active = line[5:13].strip().upper() == "DISP"
                    if active:
                        components = []
                        displacements = {}
                        block_count += 1
                elif active and record == "-5":
                    components.append(line[5:13].strip().upper())
                elif active and record == "-1":
                    if len(line) < 49:
                        raise ValueError("CalculiX modal DISP record is truncated")
                    try:
                        node_id = int(line[3:13].strip())
                        values = tuple(
                            float(line[offset:offset + 12].replace("D", "E").replace("d", "e"))
                            for offset in (13, 25, 37)
                        )
                    except (TypeError, ValueError) as exc:
                        raise ValueError("CalculiX modal DISP record contains invalid fixed-width values") from exc
                    if node_id <= 0 or node_id in displacements:
                        raise ValueError("CalculiX modal DISP block contains an invalid or duplicate node ID")
                    if not all(math.isfinite(value) for value in values):
                        raise ValueError("CalculiX modal DISP block contains non-finite values")
                    displacements[node_id] = values
                    if len(displacements) > 2_000_000:
                        raise ValueError("CalculiX modal DISP block exceeds the supported node limit")
                elif active and record == "-3":
                    if components[:3] != ["D1", "D2", "D3"] or not displacements:
                        raise ValueError("CalculiX modal DISP block is incomplete")
                    magnitudes = {
                        node_id: math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2)
                        for node_id, v in displacements.items()
                    }
                    max_node = max(magnitudes, key=magnitudes.get)
                    modes.append({
                        "mode_number": len(modes) + 1,
                        "dataset_order": len(modes) + 1,
                        "node_count": len(displacements),
                        "components": components[:3],
                        "maximum_displacement_magnitude": magnitudes[max_node],
                        "maximum_displacement_node_id": max_node,
                        "nodal_displacements": [
                            {"node_id": node_id, "d1": values[0], "d2": values[1], "d3": values[2]}
                            for node_id, values in sorted(displacements.items())
                        ],
                    })
                    active = False
                    if len(modes) > _MAX_REQUESTED_MODES:
                        raise ValueError("CalculiX modal .frd exceeds the supported mode limit")
    except (OSError, UnicodeError) as exc:
        raise ValueError("CalculiX modal .frd results could not be read") from exc

    if active:
        raise ValueError("CalculiX modal .frd ends with an incomplete DISP block")
    if not modes:
        raise ValueError("CalculiX modal .frd is missing ASCII nodal DISP mode datasets")
    return {
        "status": "parsed",
        "mode_count": len(modes),
        "requested_mode_count": requested_modes,
        "requested_mode_count_satisfied": len(modes) >= requested_modes,
        "dataset_identity": "ordered_ASCII_FRD_DISP_blocks",
        "modes": modes,
        "engineering_result_validation": "parsed_not_certified",
    }

def validate_calculix_modal_results(
    frequency_result: dict[str, Any],
    mode_shape_result: dict[str, Any],
    *,
    expected_rigid_body_modes: int | None = None,
    zero_frequency_tolerance: float = 1e-6,
    relative_consistency_tolerance: float = 1e-4,
    expected_node_count: int | None = None,
) -> dict[str, Any]:
    """Cross-check parsed modal frequencies and FRD mode shapes.

    Rigid-body modes are counted using the caller-supplied frequency tolerance.
    The expected count is optional because it depends on model constraints;
    this function never assumes every model has six rigid-body modes.
    Results are screening checks, not engineering certification.
    """
    issues: list[str] = []
    if not isinstance(frequency_result, dict) or frequency_result.get("status") != "parsed":
        raise ValueError("frequency_result must be a parsed modal frequency result")
    if not isinstance(mode_shape_result, dict) or mode_shape_result.get("status") != "parsed":
        raise ValueError("mode_shape_result must be a parsed modal shape result")
    zero_tol = _finite_number(zero_frequency_tolerance, "zero_frequency_tolerance")
    rel_tol = _finite_number(relative_consistency_tolerance, "relative_consistency_tolerance")
    if zero_tol <= 0:
        raise ValueError("zero_frequency_tolerance must be positive")
    if not 0 < rel_tol < 1:
        raise ValueError("relative_consistency_tolerance must be between 0 and 1")
    if expected_rigid_body_modes is not None:
        if (isinstance(expected_rigid_body_modes, bool)
                or not isinstance(expected_rigid_body_modes, int)
                or expected_rigid_body_modes < 0):
            raise ValueError("expected_rigid_body_modes must be a non-negative integer")
    if expected_node_count is not None:
        if isinstance(expected_node_count, bool) or not isinstance(expected_node_count, int) or expected_node_count <= 0:
            raise ValueError("expected_node_count must be a positive integer")

    frequencies = frequency_result.get("modes")
    shapes = mode_shape_result.get("modes")
    if not isinstance(frequencies, list) or not frequencies:
        raise ValueError("frequency_result contains no modal rows")
    if not isinstance(shapes, list) or not shapes:
        raise ValueError("mode_shape_result contains no mode shapes")
    if len(frequencies) != len(shapes):
        issues.append("frequency_and_mode_shape_counts_do_not_match")

    rigid_modes: list[int] = []
    frequency_checks: list[dict[str, Any]] = []
    previous_frequency = -math.inf
    for index, mode in enumerate(frequencies, start=1):
        if not isinstance(mode, dict) or mode.get("mode_number") != index:
            issues.append(f"frequency_mode_sequence_invalid:{index}")
            continue
        try:
            eigenvalue = _finite_number(mode.get("eigenvalue"), f"mode_{index}_eigenvalue")
            angular = _finite_number(
                mode.get("angular_frequency_rad_per_time"),
                f"mode_{index}_angular_frequency",
            )
            cycles = _finite_number(
                mode.get("frequency_cycles_per_time"),
                f"mode_{index}_frequency",
            )
            imaginary = _finite_number(
                mode.get("imaginary_frequency_rad_per_time"),
                f"mode_{index}_imaginary_frequency",
            )
        except ValueError:
            issues.append(f"frequency_values_invalid:{index}")
            continue

        near_zero = abs(cycles) <= zero_tol and abs(angular) <= zero_tol
        if near_zero:
            rigid_modes.append(index)
        if cycles < -zero_tol or angular < -zero_tol or eigenvalue < -(zero_tol ** 2):
            issues.append(f"negative_eigenvalue_or_frequency:{index}")
        imaginary_limit = max(zero_tol, abs(angular) * rel_tol)
        if abs(imaginary) > imaginary_limit:
            issues.append(f"complex_frequency_component:{index}")
        angular_expected = 2.0 * math.pi * cycles
        if abs(angular - angular_expected) > max(zero_tol, abs(angular_expected) * rel_tol):
            issues.append(f"angular_frequency_consistency_failed:{index}")
        eigenvalue_expected = angular * angular
        if abs(eigenvalue - eigenvalue_expected) > max(zero_tol ** 2, abs(eigenvalue_expected) * rel_tol):
            issues.append(f"eigenvalue_consistency_failed:{index}")
        if cycles + zero_tol < previous_frequency:
            issues.append(f"frequency_order_not_ascending:{index}")
        previous_frequency = cycles
        frequency_checks.append({
            "mode_number": index,
            "near_zero_frequency": near_zero,
            "angular_frequency_consistent": abs(angular - angular_expected)
                <= max(zero_tol, abs(angular_expected) * rel_tol),
            "eigenvalue_consistent": abs(eigenvalue - eigenvalue_expected)
                <= max(zero_tol ** 2, abs(eigenvalue_expected) * rel_tol),
            "real_frequency": abs(imaginary) <= imaginary_limit,
        })

    if expected_rigid_body_modes is not None and len(rigid_modes) != expected_rigid_body_modes:
        issues.append("rigid_body_mode_count_mismatch")

    shape_node_counts: list[int] = []
    shape_checks: list[dict[str, Any]] = []
    for index, shape in enumerate(shapes, start=1):
        if not isinstance(shape, dict) or shape.get("mode_number") != index:
            issues.append(f"mode_shape_sequence_invalid:{index}")
            continue
        vectors = shape.get("nodal_displacements")
        if not isinstance(vectors, list) or not vectors:
            issues.append(f"mode_shape_nodal_vectors_missing:{index}")
            continue
        node_ids: set[int] = set()
        magnitudes: list[tuple[int, float]] = []
        valid_vectors = True
        for vector in vectors:
            if not isinstance(vector, dict):
                valid_vectors = False
                break
            node_id = vector.get("node_id")
            if isinstance(node_id, bool) or not isinstance(node_id, int) or node_id <= 0 or node_id in node_ids:
                valid_vectors = False
                break
            node_ids.add(node_id)
            try:
                d1 = _finite_number(vector.get("d1"), f"mode_{index}_d1")
                d2 = _finite_number(vector.get("d2"), f"mode_{index}_d2")
                d3 = _finite_number(vector.get("d3"), f"mode_{index}_d3")
            except ValueError:
                valid_vectors = False
                break
            magnitudes.append((node_id, math.sqrt(d1*d1 + d2*d2 + d3*d3)))
        if not valid_vectors:
            issues.append(f"mode_shape_nodal_vectors_invalid:{index}")
            continue
        node_count = len(node_ids)
        shape_node_counts.append(node_count)
        max_node, max_magnitude = max(magnitudes, key=lambda item: item[1])
        try:
            reported_max = _finite_number(
                shape.get("maximum_displacement_magnitude"),
                f"mode_{index}_maximum_displacement",
            )
            reported_node = shape.get("maximum_displacement_node_id")
        except ValueError:
            reported_max = math.nan
            reported_node = None
        magnitude_ok = math.isfinite(reported_max) and abs(reported_max - max_magnitude) <= max(
            zero_tol, abs(max_magnitude) * rel_tol
        )
        node_ok = reported_node == max_node
        if not magnitude_ok:
            issues.append(f"mode_shape_maximum_magnitude_mismatch:{index}")
        if not node_ok:
            issues.append(f"mode_shape_maximum_node_mismatch:{index}")
        if expected_node_count is not None and node_count != expected_node_count:
            issues.append(f"mode_shape_node_count_mismatch:{index}")
        shape_checks.append({
            "mode_number": index,
            "nodal_vector_count": node_count,
            "maximum_magnitude_consistent": magnitude_ok,
            "maximum_node_consistent": node_ok,
        })

    if shape_node_counts and len(set(shape_node_counts)) != 1:
        issues.append("mode_shape_node_counts_are_inconsistent")

    return {
        "status": "validated_screening" if not issues else "validation_failed",
        "mode_count": len(frequencies),
        "mode_shape_count": len(shapes),
        "rigid_body_modes": rigid_modes,
        "rigid_body_mode_count": len(rigid_modes),
        "expected_rigid_body_modes": expected_rigid_body_modes,
        "frequency_checks": frequency_checks,
        "mode_shape_checks": shape_checks,
        "issues": issues,
        "engineering_result_validation": "screening_not_certified",
    }
