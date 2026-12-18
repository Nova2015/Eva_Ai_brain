"""Evidence-based first-pass CNC cutting calculations.

All cutting data, including specific cutting force, must be supplied with a source
reference. Results are estimates for engineering review, not CAM output or machine
commands. Metric units are used throughout.
"""
from __future__ import annotations

import math
from typing import Any


_CATALOG_VERSION = "eva-cnc-cutting-calculator-0.1.0"
_POWER_DENOMINATOR = 60_000_000.0  # (mm3/min * N/mm2) to kW


def _positive(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite positive number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{field} must be a finite positive number")
    return number


def calculate_cnc_cutting_parameters(inputs: dict[str, Any]) -> dict[str, Any]:
    """Calculate spindle speed, feed, MRR, estimated power and torque.

    Supported operation-specific inputs:
      milling: cutter_diameter_mm, flute_count, feed_per_tooth_mm,
               axial_depth_mm, radial_width_mm
      drilling: drill_diameter_mm, feed_per_rev_mm_rev
      turning: workpiece_diameter_mm, feed_per_rev_mm_rev, depth_of_cut_mm

    Common inputs: operation, cutting_speed_m_min,
    specific_cutting_force_n_mm2, cutting_data_source, machine_efficiency.
    """
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be a dictionary")
    operation = inputs.get("operation")
    if not isinstance(operation, str) or operation not in {"milling", "drilling", "turning"}:
        raise ValueError("operation must be milling, drilling, or turning")

    source = inputs.get("cutting_data_source")
    if not isinstance(source, str) or not source.strip():
        raise ValueError("cutting_data_source is required")
    cutting_speed = _positive(inputs.get("cutting_speed_m_min"), "cutting_speed_m_min")
    specific_force = _positive(
        inputs.get("specific_cutting_force_n_mm2"),
        "specific_cutting_force_n_mm2",
    )
    efficiency = _positive(inputs.get("machine_efficiency"), "machine_efficiency")
    if efficiency > 1:
        raise ValueError("machine_efficiency must be greater than 0 and at most 1")

    if operation == "milling":
        diameter = _positive(inputs.get("cutter_diameter_mm"), "cutter_diameter_mm")
        flute_count_raw = inputs.get("flute_count")
        if isinstance(flute_count_raw, bool) or not isinstance(flute_count_raw, int) or flute_count_raw <= 0:
            raise ValueError("flute_count must be a positive integer")
        feed_per_tooth = _positive(inputs.get("feed_per_tooth_mm"), "feed_per_tooth_mm")
        axial_depth = _positive(inputs.get("axial_depth_mm"), "axial_depth_mm")
        radial_width = _positive(inputs.get("radial_width_mm"), "radial_width_mm")
        spindle_rpm = (1000.0 * cutting_speed) / (math.pi * diameter)
        feed_rate = spindle_rpm * flute_count_raw * feed_per_tooth
        mrr = axial_depth * radial_width * feed_rate
        operation_inputs = {
            "cutter_diameter_mm": diameter,
            "flute_count": flute_count_raw,
            "feed_per_tooth_mm": feed_per_tooth,
            "axial_depth_mm": axial_depth,
            "radial_width_mm": radial_width,
        }
        feed_basis = "mm/min = rpm * flute_count * feed_per_tooth"
        mrr_basis = "mm3/min = axial_depth * radial_width * feed_rate"
    elif operation == "drilling":
        diameter = _positive(inputs.get("drill_diameter_mm"), "drill_diameter_mm")
        feed_per_rev = _positive(inputs.get("feed_per_rev_mm_rev"), "feed_per_rev_mm_rev")
        spindle_rpm = (1000.0 * cutting_speed) / (math.pi * diameter)
        feed_rate = spindle_rpm * feed_per_rev
        mrr = (math.pi * diameter * diameter / 4.0) * feed_rate
        operation_inputs = {
            "drill_diameter_mm": diameter,
            "feed_per_rev_mm_rev": feed_per_rev,
        }
        feed_basis = "mm/min = rpm * feed_per_rev"
        mrr_basis = "mm3/min = pi/4 * drill_diameter^2 * feed_rate"
    else:
        diameter = _positive(inputs.get("workpiece_diameter_mm"), "workpiece_diameter_mm")
        feed_per_rev = _positive(inputs.get("feed_per_rev_mm_rev"), "feed_per_rev_mm_rev")
        depth = _positive(inputs.get("depth_of_cut_mm"), "depth_of_cut_mm")
        spindle_rpm = (1000.0 * cutting_speed) / (math.pi * diameter)
        feed_rate = spindle_rpm * feed_per_rev
        mrr = math.pi * diameter * feed_per_rev * depth * spindle_rpm
        operation_inputs = {
            "workpiece_diameter_mm": diameter,
            "feed_per_rev_mm_rev": feed_per_rev,
            "depth_of_cut_mm": depth,
        }
        feed_basis = "mm/min = rpm * feed_per_rev"
        mrr_basis = "mm3/min = pi * workpiece_diameter * feed_per_rev * depth_of_cut * rpm"

    cutting_power_kw = (mrr * specific_force) / _POWER_DENOMINATOR
    required_spindle_power_kw = cutting_power_kw / efficiency
    cutting_torque_nm = 9550.0 * cutting_power_kw / spindle_rpm
    required_spindle_torque_nm = 9550.0 * required_spindle_power_kw / spindle_rpm

    warnings: list[str] = []
    machine_checks: dict[str, Any] = {"status": "not_assessed"}
    max_rpm = inputs.get("machine_max_spindle_rpm")
    rated_power = inputs.get("machine_rated_spindle_power_kw")
    if max_rpm is not None or rated_power is not None:
        limits: dict[str, Any] = {}
        exceeded: list[str] = []
        if max_rpm is not None:
            limit = _positive(max_rpm, "machine_max_spindle_rpm")
            limits["machine_max_spindle_rpm"] = limit
            if spindle_rpm > limit:
                exceeded.append("maximum_spindle_speed")
        if rated_power is not None:
            limit = _positive(rated_power, "machine_rated_spindle_power_kw")
            limits["machine_rated_spindle_power_kw"] = limit
            if required_spindle_power_kw > limit:
                exceeded.append("rated_spindle_power")
        machine_checks = {
            "status": "limit_exceeded" if exceeded else "within_supplied_limits",
            "limits": limits,
            "exceeded_limits": exceeded,
        }
        if exceeded:
            warnings.append("Calculated demand exceeds one or more supplied machine limits.")

    warnings.extend([
        "Cutting speed, feed, specific cutting force and efficiency are user-supplied; verify them against the tool/workpiece supplier and machine.",
        "Power and torque are first-pass estimates; actual values vary with engagement, chip thinning, tool geometry, wear, coolant and machine dynamics.",
        "Tool life, chatter, thermal limits, chip evacuation, holder limits and CAM collision checks are not evaluated.",
        "No machine command, toolpath or physical execution is generated.",
    ])
    return {
        "catalog_version": _CATALOG_VERSION,
        "operation": operation,
        "status": "calculated",
        "inputs": {
            **operation_inputs,
            "cutting_speed_m_min": cutting_speed,
            "specific_cutting_force_n_mm2": specific_force,
            "cutting_data_source": source.strip(),
            "machine_efficiency": efficiency,
        },
        "results": {
            "spindle_speed_rpm": round(spindle_rpm, 3),
            "feed_rate_mm_min": round(feed_rate, 3),
            "material_removal_rate_mm3_min": round(mrr, 3),
            "estimated_cutting_power_kw": round(cutting_power_kw, 6),
            "estimated_required_spindle_power_kw": round(required_spindle_power_kw, 6),
            "estimated_cutting_torque_nm": round(cutting_torque_nm, 6),
            "estimated_required_spindle_torque_nm": round(required_spindle_torque_nm, 6),
        },
        "formula_basis": {
            "spindle_speed": "rpm = 1000 * cutting_speed_m_min / (pi * effective_diameter_mm)",
            "feed_rate": feed_basis,
            "material_removal_rate": mrr_basis,
            "cutting_power": "kW = MRR_mm3_min * specific_cutting_force_N_mm2 / 60000000",
            "required_spindle_power": "cutting_power / machine_efficiency",
            "torque": "N*m = 9550 * power_kW / spindle_speed_rpm",
        },
        "machine_limit_check": machine_checks,
        "warnings": warnings,
        "engineering_approval_granted": False,
        "machine_execution_performed": False,
    }
