from __future__ import annotations

import hashlib

import pytest

from src.engineering import calculix_execution


def _buckling_output(tmp_path, *, factors="1 2.5E+00\\n2 -1.25E+00\\n"):
    output = tmp_path / "buckling-output"
    output.mkdir()
    deck = "*HEADING\\nbuckling fixture\\n"
    (output / "model.inp").write_text(deck, encoding="ascii")
    (output / "model.dat").write_text(
        " B U C K L I N G F A C T O R O U T P U T\\n"
        " header line\\n" + factors + "\\n",
        encoding="ascii",
    )
    (output / "model.frd").write_text("1C\\n9999\\n", encoding="ascii")
    return output, hashlib.sha256(deck.encode("ascii")).hexdigest()


def test_buckling_output_validation_parses_signed_factors_and_frd(tmp_path):
    output, digest = _buckling_output(tmp_path)
    result = calculix_execution._validate_calculix_outputs(
        output, digest, analysis_type="linear_buckling", requested_factors=2,
    )
    summary = result["result_summary"]["buckling_factors"]
    assert result["status"] == "validated"
    assert summary["mode_count"] == 2
    assert summary["requested_factor_count_satisfied"] is True
    assert [item["factor_sign"] for item in summary["modes"]] == ["positive", "negative"]
    assert summary["engineering_result_validation"] == "parsed_not_certified"


def test_buckling_output_validation_rejects_missing_factor_table(tmp_path):
    output, digest = _buckling_output(tmp_path, factors=" solver completed\\n")
    with pytest.raises(ValueError, match="missing the buckling factor output table"):
        calculix_execution._validate_calculix_outputs(
            output, digest, analysis_type="linear_buckling", requested_factors=2,
        )


def test_buckling_output_validation_rejects_nonfinite_frd(tmp_path):
    output, digest = _buckling_output(tmp_path)
    (output / "model.frd").write_text("1C\\nDISP NaN\\n", encoding="ascii")
    with pytest.raises(ValueError, match="non-finite output"):
        calculix_execution._validate_calculix_outputs(
            output, digest, analysis_type="linear_buckling", requested_factors=2,
        )


def test_buckling_requested_factor_count_is_read_from_deck(tmp_path):
    deck = tmp_path / "model.inp"
    deck.write_text("*STEP\\n*BUCKLE\\n6, 0.01, 1000\\n*END STEP\\n", encoding="ascii")
    assert calculix_execution._read_buckling_requested_factors(deck) == 6


def test_buckling_requested_factor_count_rejects_missing_keyword(tmp_path):
    deck = tmp_path / "model.inp"
    deck.write_text("*STEP\\n*STATIC\\n*END STEP\\n", encoding="ascii")
    with pytest.raises(ValueError, match="missing its \\*BUCKLE factor count"):
        calculix_execution._read_buckling_requested_factors(deck)
