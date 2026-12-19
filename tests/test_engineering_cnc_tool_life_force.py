import pytest

from src.engineering.cnc_cutting_calculator import (
    calculate_cnc_tool_life_and_cutting_force,
)


def _inputs(**overrides):
    values = {
        "operation": "turning",
        "cutting_speed_m_min": 100,
        "workpiece_diameter_mm": 40,
        "feed_per_rev_mm_rev": 0.2,
        "depth_of_cut_mm": 1,
        "specific_cutting_force_n_mm2": 1800,
        "cutting_data_source": "supplier-cutting-data:grade-x",
        "machine_efficiency": 0.8,
        "taylor_tool_life_constant_m_min": 300,
        "taylor_exponent": 0.25,
        "tool_life_data_source": "tool-maker-test-report:grade-x",
    }
    values.update(overrides)
    return values


def test_tool_life_uses_taylor_equation_and_reports_source():
    result = calculate_cnc_tool_life_and_cutting_force(_inputs())
    assert result["tool_life"]["estimated_minutes"] == pytest.approx(81.0)
    assert result["tool_life"]["data_source"] == "tool-maker-test-report:grade-x"
    assert result["engineering_approval_granted"] is False
    assert result["machine_execution_performed"] is False


def test_cutting_force_is_derived_from_cutting_power_and_speed():
    result = calculate_cnc_tool_life_and_cutting_force(_inputs())
    power = result["cutting_calculation"]["results"]["estimated_cutting_power_kw"]
    expected_force = 60_000 * power / 100
    assert result["cutting_force"]["estimated_mean_tangential_force_n"] == pytest.approx(
        expected_force
    )


def test_machine_cutting_force_limit_is_checked_advisory_only():
    result = calculate_cnc_tool_life_and_cutting_force(
        _inputs(machine_max_cutting_force_n=1)
    )
    assert result["cutting_force"]["machine_limit_check"]["status"] == "limit_exceeded"
    assert result["machine_execution_performed"] is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("taylor_tool_life_constant_m_min", 0),
        ("taylor_exponent", float("nan")),
        ("tool_life_data_source", " "),
        ("machine_max_cutting_force_n", -1),
    ],
)
def test_invalid_tool_life_and_force_inputs_are_rejected(field, value):
    with pytest.raises(ValueError):
        calculate_cnc_tool_life_and_cutting_force(_inputs(**{field: value}))
