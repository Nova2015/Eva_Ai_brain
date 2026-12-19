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
