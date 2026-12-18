from pathlib import Path

import pytest

from src.engineering import calculix_modal_analysis as modal


def test_density_converts_to_consistent_tonne_per_mm3():
    assert modal.density_to_tonne_per_mm3(7850, "kg/m3") == pytest.approx(7.85e-9)
    assert modal.density_to_tonne_per_mm3(7.85, "g/cm3") == pytest.approx(7.85e-9)
    assert modal.density_to_tonne_per_mm3(7.85e-9, "tonne/mm3") == pytest.approx(7.85e-9)


@pytest.mark.parametrize(
    ("value", "unit"),
    [(0, "kg/m3"), (-1, "kg/m3"), (7850, "lb/ft3"), (True, "kg/m3")],
)
def test_density_rejects_invalid_values_and_units(value, unit):
    with pytest.raises(ValueError):
        modal.density_to_tonne_per_mm3(value, unit)


def test_modal_request_is_bounded_and_does_not_claim_execution():
    result = modal.validate_modal_analysis_request(
        requested_modes=8, density_value=7850, density_unit="kg/m3",
        lower_frequency=0, upper_frequency=5000,
    )
    assert result["analysis_type"] == "modal_frequency"
    assert result["requested_modes"] == 8
    assert result["density_tonne_per_mm3"] == pytest.approx(7.85e-9)
    assert result["solver_execution_performed"] is False
    assert result["engineering_approval"] == "not_granted"


@pytest.mark.parametrize("count", [0, 51, True, 2.5])
def test_modal_request_rejects_invalid_mode_count(count):
    with pytest.raises(ValueError, match="requested_modes"):
        modal.validate_modal_analysis_request(
            requested_modes=count, density_value=7850, density_unit="kg/m3",
        )


def test_modal_request_rejects_invalid_frequency_range():
    with pytest.raises(ValueError, match="upper_frequency"):
        modal.validate_modal_analysis_request(
            requested_modes=4, density_value=7850, density_unit="kg/m3",
            lower_frequency=100, upper_frequency=100,
        )


def test_parse_calculix_modal_frequency_table(tmp_path):
    path = tmp_path / "model.dat"
    path.write_text(
        "header\n"
                " MODE NO  EIGENVALUE  FREQUENCY (RAD/TIME)  REAL PART (CYCLES/TIME)  IMAGINARY PART (RAD/TIME)\n"
        " 1  1.0000000E+04  1.0000000E+02  1.5915494E+01  0.0000000E+00\n"
        " 2  4.0000000E+04  2.0000000E+02  3.1830989E+01  0.0000000E+00\n"
        "\nother results\n",
        encoding="ascii",
    )
    result = modal.parse_calculix_modal_frequencies(path, requested_modes=3)
    assert result["status"] == "parsed"
    assert result["mode_count"] == 2
    assert result["requested_mode_count_satisfied"] is False
    assert result["modes"][0]["frequency_cycles_per_time"] == pytest.approx(15.915494)
    assert result["engineering_result_validation"] == "parsed_not_certified"


def test_parse_modal_table_surfaces_negative_eigenvalue(tmp_path):
    path = tmp_path / "model.dat"
    path.write_text(
        "MODE NO EIGENVALUE FREQUENCY (RAD/TIME) REAL PART (CYCLES/TIME) IMAGINARY PART (RAD/TIME)\n"
        "1 -1.0E+02 0.0E+00 0.0E+00 1.0E+01\n",
        encoding="ascii",
    )
    result = modal.parse_calculix_modal_frequencies(path, requested_modes=1)
    assert result["modes"][0]["mode_stability"] == "unstable_or_complex"


def test_parse_modal_table_rejects_nonconsecutive_modes(tmp_path):
    path = tmp_path / "model.dat"
    path.write_text(
        "MODE NO EIGENVALUE FREQUENCY REAL PART IMAGINARY PART\n"
        "2 4.0E+04 2.0E+02 3.1E+01 0.0E+00\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="consecutive"):
        modal.parse_calculix_modal_frequencies(path, requested_modes=1)


def test_parse_modal_table_rejects_missing_or_symlink_file(tmp_path):
    with pytest.raises(ValueError, match="missing or not a regular file"):
        modal.parse_calculix_modal_frequencies(tmp_path / "missing.dat", requested_modes=1)


def test_parse_native_calculix_eigenvalue_output_section(tmp_path):
    path = tmp_path / "native.dat"
    path.write_text(
        " CalculiX report\n"
        " E I G E N V A L U E O U T P U T\n"
        " header line 1\n"
        " header line 2\n"
        " header line 3\n"
        " header line 4\n"
        " header line 5\n"
        " 1  1.0000000E+04  1.0000000E+02  1.5915494E+01  0.0000000E+00\n"
        " 2  4.0000000E+04  2.0000000E+02  3.1830989E+01  0.0000000E+00\n"
        "\n"
        " P A R T I C I P A T I O N F A C T O R S\n",
        encoding="ascii",
    )
    result = modal.parse_calculix_modal_frequencies(path, requested_modes=2)
    assert result["mode_count"] == 2
    assert result["modes"][1]["frequency_cycles_per_time"] == pytest.approx(31.830989)



def _frd_disp_block(nodes):
    lines = [" -4  DISP", " -5  D1      ", " -5  D2      ", " -5  D3      "]
    for node_id, values in nodes:
        lines.append(
            f" -1{node_id:10d}{values[0]:12.5E}{values[1]:12.5E}{values[2]:12.5E}"
        )
    lines.append(" -3")
    return "\\n".join(lines) + "\\n"


def test_parse_calculix_modal_shapes_preserves_each_mode_and_nodal_vectors(tmp_path):
    path = tmp_path / "modal.frd"
    path.write_text(
        "    1C\n"
        + _frd_disp_block([(1, (0.0, 0.1, 0.0)), (2, (0.0, 0.2, 0.0))])
        + _frd_disp_block([(1, (0.0, 0.3, 0.0)), (2, (0.0, 0.4, 0.0))])
        + " 9999\n",
        encoding="ascii",
    )
    result = modal.parse_calculix_modal_shapes(path, requested_modes=3)
    assert result["status"] == "parsed"
    assert result["mode_count"] == 2
    assert result["requested_mode_count_satisfied"] is False
    assert result["dataset_identity"] == "ordered_ASCII_FRD_DISP_blocks"
    assert result["modes"][0]["maximum_displacement_node_id"] == 2
    assert result["modes"][0]["nodal_displacements"][1]["d2"] == pytest.approx(0.2)
    assert result["modes"][1]["maximum_displacement_magnitude"] == pytest.approx(0.4)
    assert result["engineering_result_validation"] == "parsed_not_certified"


def test_parse_calculix_modal_shapes_rejects_incomplete_dataset(tmp_path):
    path = tmp_path / "modal.frd"
    path.write_text(
        " -4  DISP\n -5  D1      \n -5  D2      \n -5  D3      \n"
        " -1         1 0.00000E+00 0.00000E+00 0.00000E+00\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="incomplete DISP block"):
        modal.parse_calculix_modal_shapes(path, requested_modes=1)


def test_parse_calculix_modal_shapes_rejects_duplicate_node_ids(tmp_path):
    path = tmp_path / "modal.frd"
    path.write_text(
        _frd_disp_block([(1, (0.0, 0.1, 0.0)), (1, (0.0, 0.2, 0.0))]),
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="duplicate node ID"):
        modal.parse_calculix_modal_shapes(path, requested_modes=1)


def test_parse_calculix_modal_shapes_rejects_missing_or_symlink_file(tmp_path):
    with pytest.raises(ValueError, match="missing or not a regular file"):
        modal.parse_calculix_modal_shapes(tmp_path / "missing.frd", requested_modes=1)
