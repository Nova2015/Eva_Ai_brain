"""CalculiX linear-buckling request validation and factor parsing.

Buckling factors are signed load multipliers, not frequencies. Parsing does not
establish solver correctness, design adequacy, or engineering certification.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any


_MAX_REQUESTED_FACTORS = 50
_MAX_DAT_BYTES = 64 * 1024 * 1024
_MAX_LINE_LENGTH = 1024 * 1024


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


def validate_buckling_analysis_request(
    *,
    requested_factors: Any,
    accuracy: Any = 0.01,
    lanczos_vectors: Any = None,
    max_iterations: Any = 1000,
) -> dict[str, Any]:
    """Validate bounded *BUCKLE controls without executing CalculiX."""
    if (
        isinstance(requested_factors, bool)
        or not isinstance(requested_factors, int)
        or not 1 <= requested_factors <= _MAX_REQUESTED_FACTORS
    ):
        raise ValueError(
            f"requested_factors must be an integer between 1 and {_MAX_REQUESTED_FACTORS}"
        )

    accuracy_value = _finite_number(accuracy, "accuracy")
    if not 0 < accuracy_value <= 1:
        raise ValueError("accuracy must be greater than 0 and at most 1")

    if lanczos_vectors is None:
        lanczos_vectors = requested_factors * 2

    if (
        isinstance(lanczos_vectors, bool)
        or not isinstance(lanczos_vectors, int)
        or not requested_factors <= lanczos_vectors <= 1000
    ):
        raise ValueError(
            "lanczos_vectors must be an integer between requested_factors and 1000"
        )

    if (
        isinstance(max_iterations, bool)
        or not isinstance(max_iterations, int)
        or not 1 <= max_iterations <= 100000
    ):
        raise ValueError("max_iterations must be an integer between 1 and 100000")

    return {
        "analysis_type": "linear_buckling",
        "requested_factor_count": requested_factors,
        "accuracy": accuracy_value,
        "lanczos_vectors": lanczos_vectors,
        "max_iterations": max_iterations,
        "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }


def parse_calculix_buckling_factors(
    dat_path: str | Path, *, requested_factors: int,
) -> dict[str, Any]:
    """Parse the native BUCKLING FACTOR OUTPUT table from a CalculiX .dat file.

    Native rows contain a one-based mode number and one signed buckling factor.
    Factors are intentionally not sorted or forced positive: a factor is the
    multiplier applied to the load defined in the *BUCKLE step.
    """
    if (
        isinstance(requested_factors, bool)
        or not isinstance(requested_factors, int)
        or not 1 <= requested_factors <= _MAX_REQUESTED_FACTORS
    ):
        raise ValueError("requested_factors is outside the supported range")

    path = Path(dat_path)
    if path.is_symlink():
        raise PermissionError("CalculiX buckling .dat file must not be a symlink")
    if not path.is_file():
        raise ValueError("CalculiX buckling .dat file is missing or not a regular file")
    try:
        if path.stat().st_size > _MAX_DAT_BYTES:
            raise ValueError("CalculiX buckling .dat exceeds the supported size limit")
    except OSError as exc:
        raise ValueError("CalculiX buckling .dat file could not be inspected") from exc

    number = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][+-]?\d+)?"
    row_pattern = re.compile(rf"^\s*(\d+)\s+({number})\s*$")
    mode_prefix = re.compile(r"^\s*(\d+)\s+")
    rows: list[dict[str, Any]] = []
    in_section = False
    started_rows = False

    try:
        with path.open("r", encoding="ascii", errors="strict") as stream:
            for line in stream:
                if len(line) > _MAX_LINE_LENGTH:
                    raise ValueError("CalculiX buckling .dat contains an oversized line")
                compact = re.sub(r"\s+", "", line.upper())
                if "BUCKLINGFACTOROUTPUT" in compact:
                    if in_section:
                        raise ValueError("CalculiX .dat contains multiple buckling factor sections")
                    in_section = True
                    started_rows = False
                    continue
                if not in_section:
                    continue

                stripped = line.strip()
                if not stripped:
                    if started_rows:
                        break
                    continue

                match = row_pattern.match(line)
                if match is None:
                    if started_rows and mode_prefix.match(line):
                        raise ValueError("CalculiX buckling factor table contains a malformed row")
                    continue

                mode_number = int(match.group(1))
                factor = float(match.group(2).replace("D", "E").replace("d", "e"))
                if mode_number <= 0 or any(
                    row["mode_number"] == mode_number for row in rows
                ):
                    raise ValueError(
                        "CalculiX buckling factor table contains an invalid or duplicate mode number"
                    )
                if not math.isfinite(factor):
                    raise ValueError("CalculiX buckling factor table contains a non-finite factor")
                rows.append({
                    "mode_number": mode_number,
                    "buckling_factor": factor,
                    "factor_sign": (
                        "positive" if factor > 0 else "negative" if factor < 0 else "zero"
                    ),
                })
                started_rows = True
                if len(rows) > _MAX_REQUESTED_FACTORS:
                    raise ValueError("CalculiX buckling factor table exceeds the supported mode limit")
    except (OSError, UnicodeError) as exc:
        raise ValueError("CalculiX buckling .dat results could not be read") from exc

    if not rows:
        raise ValueError("CalculiX .dat result is missing the buckling factor output table")
    if [row["mode_number"] for row in rows] != list(range(1, len(rows) + 1)):
        raise ValueError("CalculiX buckling mode numbers must be consecutive from 1")

    return {
        "status": "parsed",
        "analysis_type": "linear_buckling",
        "mode_count": len(rows),
        "requested_factor_count": requested_factors,
        "requested_factor_count_satisfied": len(rows) >= requested_factors,
        "modes": rows,
        "factor_definition": "multiplier_of_load_defined_in_buckle_step",
        "engineering_result_validation": "parsed_not_certified",
    }


def validate_calculix_buckling_results(
    factors: dict[str, Any],
    *,
    expected_mode_count: int | None = None,
    zero_factor_tolerance: float = 1e-10,
) -> dict[str, Any]:
    """Validate parsed linear-buckling factors for screening only."""
    issues: list[str] = []

    if not isinstance(factors, dict) or factors.get("status") != "parsed":
        raise ValueError("factors must be a successfully parsed buckling result")

    modes = factors.get("modes")
    if not isinstance(modes, list) or not modes:
        raise ValueError("buckling modes must be a non-empty list")

    if (
        expected_mode_count is not None
        and (
            isinstance(expected_mode_count, bool)
            or not isinstance(expected_mode_count, int)
            or expected_mode_count < 1
        )
    ):
        raise ValueError("expected_mode_count must be a positive integer")

    tolerance = _finite_number(zero_factor_tolerance, "zero_factor_tolerance")
    if tolerance < 0:
        raise ValueError("zero_factor_tolerance must be non-negative")

    mode_numbers: list[int] = []
    values: list[float] = []

    for mode in modes:
        if not isinstance(mode, dict):
            raise ValueError("each buckling mode must be an object")

        number = mode.get("mode_number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            raise ValueError("buckling mode number must be a positive integer")

        value = _finite_number(mode.get("buckling_factor"), "buckling_factor")
        mode_numbers.append(number)
        values.append(value)

    if mode_numbers != list(range(1, len(modes) + 1)):
        issues.append("mode_numbers_not_consecutive")

    if len(set(mode_numbers)) != len(mode_numbers):
        issues.append("duplicate_mode_numbers")

    if expected_mode_count is not None and len(modes) != expected_mode_count:
        issues.append("unexpected_mode_count")

    if not factors.get("requested_factor_count_satisfied", False):
        issues.append("requested_factor_count_not_satisfied")

    zero_modes = [
        index + 1 for index, value in enumerate(values)
        if abs(value) <= tolerance
    ]
    positive_modes = [
        index + 1 for index, value in enumerate(values) if value > tolerance
    ]
    negative_modes = [
        index + 1 for index, value in enumerate(values) if value < -tolerance
    ]

    if not positive_modes:
        issues.append("no_positive_buckling_factors")

    return {
        "status": "validation_failed" if issues else "validated_screening",
        "analysis_type": "linear_buckling",
        "mode_count": len(modes),
        "positive_mode_numbers": positive_modes,
        "negative_mode_numbers": negative_modes,
        "near_zero_mode_numbers": zero_modes,
        "lowest_positive_factor": (
            min(values[index - 1] for index in positive_modes)
            if positive_modes else None
        ),
        "issues": issues,
        "engineering_result_validation": "screening_not_certified",
        "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }
