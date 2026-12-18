import math

import pytest

from src.engineering.cnc_cutting_calculator import calculate_cnc_cutting_parameters


def _milling_inputs(**overrides):
    inputs = {
        "operation": "milling",
        "cutting_speed_m_min": 100,
        "cutter_diameter_mm": 10,
        "flute_count": 4,
        "feed_per_tooth_mm": 0.05,
        "axial_depth_mm": 2,
        "radial_width_mm": 5,
        "specific_cutting_force_n_mm2": 1800,
        "cutting_data_source": "supplier-datasheet:example-grade/tool",
        "machine_efficiency": 0.8,
    }
    inputs.update(overrides)
    return inputs


def test_milling_calculates_rpm_feed_mrr_power_and_torque():
    result = calculate_cnc_cutting_parameters(_milling_inputs())
    values = result["results"]
    assert values["spindle_speed_rpm"] == pytest.approx(3183.099, abs=0.001)
    assert values["feed_rate_mm_min"] == pytest.approx(636.62, abs=0.01)
    assert values["material_removal_rate_mm3_min"] == pytest.approx(6366.198, abs=0.01)
    assert values["estimated_cutting_power_kw"] == pytest.approx(0.190986, abs=0.00001)
    assert values["estimated_required_spindle_power_kw"] == pytest.approx(0.238732, abs=0.00001)
    assert result["engineering_approval_granted"] is False
    assert result["machine_execution_performed"] is False


def test_drilling_calculates_feed_and_removed_volume():
    result = calculate_cnc_cutting_parameters({
        "operation": "drilling",
        "cutting_speed_m_min": 60,
        "drill_diameter_mm": 10,
        "feed_per_rev_mm_rev": 0.2,
        "specific_cutting_force_n_mm2": 1500,
        "cutting_data_source": "supplier-catalog:drill",
        "machine_efficiency": 0.8,
    })
    rpm = 1000 * 60 / (math.pi * 10)
    assert result["results"]["spindle_speed_rpm"] == pytest.approx(rpm)
    assert result["results"]["feed_rate_mm_min"] == pytest.approx(rpm * 0.2)
    assert result["results"]["material_removal_rate_mm3_min"] == pytest.approx(
        math.pi * 10**2 / 4 * rpm * 0.2
    )


def test_turning_calculates_feed_and_mrr():
    result = calculate_cnc_cutting_parameters({
        "operation": "turning",
        "cutting_speed_m_min": 120,
        "workpiece_diameter_mm": 40,
        "feed_per_rev_mm_rev": 0.25,
        "depth_of_cut_mm": 1.5,
        "specific_cutting_force_n_mm2": 1900,
        "cutting_data_source": "approved-process-sheet:turning",
        "machine_efficiency": 0.8,
    })
    rpm = 1000 * 120 / (math.pi * 40)
    assert result["results"]["feed_rate_mm_min"] == pytest.approx(rpm * 0.25)
    assert result["results"]["material_removal_rate_mm3_min"] == pytest.approx(
        math.pi * 40 * 0.25 * 1.5 * rpm
    )


def test_machine_limits_are_reported_without_execution():
    result = calculate_cnc_cutting_parameters(
        _milling_inputs(machine_max_spindle_rpm=3000, machine_rated_spindle_power_kw=0.1)
    )
    check = result["machine_limit_check"]
    assert check["status"] == "limit_exceeded"
    assert set(check["exceeded_limits"]) == {"maximum_spindle_speed", "rated_spindle_power"}
    assert result["machine_execution_performed"] is False


@pytest.mark.parametrize("field,value", [
    ("cutting_speed_m_min", 0),
    ("cutter_diameter_mm", -1),
    ("specific_cutting_force_n_mm2", float("nan")),
    ("machine_efficiency", 1.1),
    ("flute_count", True),
])
def test_invalid_milling_inputs_are_rejected(field, value):
    with pytest.raises(ValueError):
        calculate_cnc_cutting_parameters(_milling_inputs(**{field: value}))


def test_cutting_data_source_is_mandatory():
    with pytest.raises(ValueError, match="cutting_data_source"):
        calculate_cnc_cutting_parameters(_milling_inputs(cutting_data_source="  "))


def test_unsupported_operation_is_rejected():
    with pytest.raises(ValueError, match="operation"):
        calculate_cnc_cutting_parameters(_milling_inputs(operation="grinding"))
    with pytest.raises(ValueError, match="operation"):
        calculate_cnc_cutting_parameters(_milling_inputs(operation=[]))


def test_machine_efficiency_is_required_and_must_be_physical():
    with pytest.raises(ValueError, match="machine_efficiency"):
        calculate_cnc_cutting_parameters(_milling_inputs(machine_efficiency=None))
