from pathlib import Path

import pytest

from src.engineering import calculix_buckling_analysis as buckling


def test_buckling_request_defaults_are_bounded_and_do_not_execute():
    result = buckling.validate_buckling_analysis_request(requested_factors=3)
    assert result["analysis_type"] == "linear_buckling"
    assert result["requested_factor_count"] == 3
    assert result["accuracy"] == pytest.approx(0.01)
    assert result["lanczos_vectors"] == 6
    assert result["max_iterations"] == 1000
    assert result["solver_execution_performed"] is False
    assert result["engineering_approval"] == "not_granted"


@pytest.mark.parametrize("count", [0, 51, True, 2.5, "2"])
def test_buckling_request_rejects_invalid_factor_count(count):
    with pytest.raises(ValueError, match="requested_factors"):
        buckling.validate_buckling_analysis_request(requested_factors=count)


@pytest.mark.parametrize("accuracy", [0, -0.1, 1.1, float("nan"), True])
def test_buckling_request_rejects_invalid_accuracy(accuracy):
    with pytest.raises(ValueError, match="accuracy"):
        buckling.validate_buckling_analysis_request(
            requested_factors=2, accuracy=accuracy,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("lanczos_vectors", 0),
        ("lanczos_vectors", 1001),
        ("lanczos_vectors", True),
        ("max_iterations", 0),
        ("max_iterations", 100001),
        ("max_iterations", True),
    ],
)
def test_buckling_request_rejects_invalid_solver_controls(field, value):
    with pytest.raises(ValueError, match=field):
        buckling.validate_buckling_analysis_request(
            requested_factors=2, **{field: value},
        )


def test_parse_native_calculix_buckling_factor_table_preserves_signed_factors(tmp_path):
    path = tmp_path / "buckling.dat"
    path.write_text(
        " CalculiX report\n"
        " B U C K L I N G   F A C T O R   O U T P U T\n"
        " MODE NO       BUCKLING\n"
        "                FACTOR\n"
        "      1  -0.1554302E+01\n"
        "      2  -0.1545839E+01\n"
        "      3   0.1250000E+01\n"
        "\n"
        " other output\n",
        encoding="ascii",
    )
    result = buckling.parse_calculix_buckling_factors(
        path, requested_factors=4,
    )
    assert result["status"] == "parsed"
    assert result["analysis_type"] == "linear_buckling"
    assert result["mode_count"] == 3
    assert result["requested_factor_count_satisfied"] is False
    assert result["modes"][0]["buckling_factor"] == pytest.approx(-1.554302)
    assert result["modes"][0]["factor_sign"] == "negative"
    assert result["modes"][2]["factor_sign"] == "positive"
    assert result["factor_definition"] == "multiplier_of_load_defined_in_buckle_step"
    assert result["engineering_result_validation"] == "parsed_not_certified"


def test_parse_buckling_factor_table_accepts_fortran_d_exponents(tmp_path):
    path = tmp_path / "buckling.dat"
    path.write_text(
        "B U C K L I N G   F A C T O R   O U T P U T\n"
        "MODE NO BUCKLING FACTOR\n"
        "1 2.500000D+00\n"
        "2 0.000000D+00\n",
        encoding="ascii",
    )
    result = buckling.parse_calculix_buckling_factors(path, requested_factors=2)
    assert result["requested_factor_count_satisfied"] is True
    assert result["modes"][0]["buckling_factor"] == pytest.approx(2.5)
    assert result["modes"][1]["factor_sign"] == "zero"


def test_parse_buckling_rejects_nonconsecutive_mode_numbers(tmp_path):
    path = tmp_path / "buckling.dat"
    path.write_text(
        "BUCKLING FACTOR OUTPUT\n"
        "1 2.5E+00\n"
        "3 3.5E+00\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="consecutive"):
        buckling.parse_calculix_buckling_factors(path, requested_factors=2)


def test_parse_buckling_rejects_duplicate_mode_numbers(tmp_path):
    path = tmp_path / "buckling.dat"
    path.write_text(
        "BUCKLING FACTOR OUTPUT\n"
        "1 2.5E+00\n"
        "1 3.5E+00\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="duplicate"):
        buckling.parse_calculix_buckling_factors(path, requested_factors=2)


def test_parse_buckling_rejects_malformed_row_after_data_starts(tmp_path):
    path = tmp_path / "buckling.dat"
    path.write_text(
        "BUCKLING FACTOR OUTPUT\n"
        "1 2.5E+00\n"
        "2 NaN\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="malformed row"):
        buckling.parse_calculix_buckling_factors(path, requested_factors=2)


def test_parse_buckling_rejects_missing_table_or_file(tmp_path):
    path = tmp_path / "buckling.dat"
    path.write_text("ordinary CalculiX output\n", encoding="ascii")
    with pytest.raises(ValueError, match="missing the buckling factor"):
        buckling.parse_calculix_buckling_factors(path, requested_factors=1)
    with pytest.raises(ValueError, match="missing or not a regular file"):
        buckling.parse_calculix_buckling_factors(
            tmp_path / "missing.dat", requested_factors=1,
        )


def test_parse_buckling_rejects_symlink(tmp_path):
    target = tmp_path / "real.dat"
    target.write_text(
        "BUCKLING FACTOR OUTPUT\n1 2.5E+00\n", encoding="ascii",
    )
    link = tmp_path / "linked.dat"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")
    with pytest.raises(PermissionError, match="symlink"):
        buckling.parse_calculix_buckling_factors(link, requested_factors=1)


def _buckling_validation_fixture(modes=None, requested_satisfied=True):
    if modes is None:
        modes = [
            {"mode_number": 1, "buckling_factor": -1.5},
            {"mode_number": 2, "buckling_factor": 2.5},
            {"mode_number": 3, "buckling_factor": 3.5},
        ]
    return {
        "status": "parsed",
        "analysis_type": "linear_buckling",
        "mode_count": len(modes),
        "requested_factor_count_satisfied": requested_satisfied,
        "modes": modes,
    }


def test_validate_buckling_results_accepts_valid_signed_factors():
    result = buckling.validate_calculix_buckling_results(
        _buckling_validation_fixture(),
        expected_mode_count=3,
    )
    assert result["status"] == "validated_screening"
    assert result["positive_mode_numbers"] == [2, 3]
    assert result["negative_mode_numbers"] == [1]
    assert result["lowest_positive_factor"] == pytest.approx(2.5)
    assert result["engineering_result_validation"] == "screening_not_certified"


def test_validate_buckling_results_rejects_no_positive_factors():
    result = buckling.validate_calculix_buckling_results(
        _buckling_validation_fixture([
            {"mode_number": 1, "buckling_factor": -1.5},
            {"mode_number": 2, "buckling_factor": 0.0},
        ])
    )
    assert result["status"] == "validation_failed"
    assert "no_positive_buckling_factors" in result["issues"]


def test_validate_buckling_results_identifies_near_zero_factors():
    result = buckling.validate_calculix_buckling_results(
        _buckling_validation_fixture([
            {"mode_number": 1, "buckling_factor": 1e-12},
            {"mode_number": 2, "buckling_factor": 2.5},
        ]),
        zero_factor_tolerance=1e-10,
    )
    assert result["near_zero_mode_numbers"] == [1]
    assert result["positive_mode_numbers"] == [2]


def test_validate_buckling_results_rejects_unexpected_mode_count():
    result = buckling.validate_calculix_buckling_results(
        _buckling_validation_fixture(),
        expected_mode_count=6,
    )
    assert result["status"] == "validation_failed"
    assert "unexpected_mode_count" in result["issues"]


def test_validate_buckling_results_rejects_incomplete_requested_count():
    result = buckling.validate_calculix_buckling_results(
        _buckling_validation_fixture(requested_satisfied=False)
    )
    assert result["status"] == "validation_failed"
    assert "requested_factor_count_not_satisfied" in result["issues"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_validate_buckling_results_rejects_non_finite_factors(value):
    with pytest.raises(ValueError, match="buckling_factor"):
        buckling.validate_calculix_buckling_results(
            _buckling_validation_fixture([
                {"mode_number": 1, "buckling_factor": value},
            ])
        )


@pytest.mark.parametrize("invalid", [None, {}, {"status": "failed"}])
def test_validate_buckling_results_rejects_invalid_input(invalid):
    with pytest.raises(ValueError):
        buckling.validate_calculix_buckling_results(invalid)
