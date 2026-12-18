import pytest

from src.engineering import compression_molding_dfm as dfm
from src.engineering import materials


def _approved_material(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    item = materials.register_material(
        name="DFM Compression Compound",
        family="thermoset",
        grade="SMC",
        source_reference="test-material-source",
        properties={"density": {"value": 1.8, "unit": "g/cm3"}},
        owner_id="owner-1",
        workspace_id="cad",
        actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    materials.approve_material(
        item["material_id"],
        owner_id="owner-1",
        workspace_id="cad",
        actor_id="reviewer-1",
        approved=True,
    )
    return item


def _analysis():
    return {
        "charge_mass_g": 950.0,
        "target_charge_mass_g": 1000.0,
        "charge_placement_review": True,
        "molding_pressure_mpa": 12.0,
        "mold_temperature_samples_c": [150.0, 155.0, 152.0],
        "cure_time_s": 180.0,
        "parting_line_gap_mm": 0.05,
        "estimated_shrinkage_percent": 1.5,
        "warpage_measurements_mm": [0.2, 0.3],
        "fiber_orientation_review": True,
    }


def _run(material, analysis=None, **kwargs):
    return dfm.analyze_compression_molding_dfm(
        analysis if analysis is not None else _analysis(),
        material_id=material["material_id"],
        owner_id="owner-1",
        workspace_id="cad",
        actor_id=kwargs.pop("actor_id", "owner-1"),
        **kwargs,
    )


def test_compression_molding_dfm_reports_all_screening_findings(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis.update({
        "charge_mass_g": 1200.0,
        "charge_placement_review": False,
        "molding_pressure_mpa": 40.0,
        "mold_temperature_samples_c": [140.0, 170.0],
        "cure_time_s": 900.0,
        "parting_line_gap_mm": 0.3,
        "estimated_shrinkage_percent": 5.0,
        "warpage_measurements_mm": [0.2, 2.0],
        "fiber_orientation_review": False,
    })
    result = _run(material, analysis)
    codes = {item["code"] for item in result["findings"]}
    assert {
        "CHARGE_MASS_OUT_OF_RANGE",
        "CHARGE_PLACEMENT_REVIEW",
        "MOLDING_PRESSURE_REVIEW",
        "MOLD_TEMPERATURE_NON_UNIFORMITY",
        "CURE_CYCLE_REVIEW",
        "FLASH_RISK",
        "SHRINKAGE_RISK",
        "WARPAGE_RISK",
        "FIBER_ORIENTATION_REVIEW",
    }.issubset(codes)
    assert result["status"] == "review_required"
    assert result["ruleset_version"] == "eva-compression-molding-dfm-0.1"
    assert result["advisory_only"] is True
    assert result["engineering_approval"] == "not_granted"
    assert result["solver_execution_performed"] is False
    events = materials.list_material_audit(
        material["material_id"], owner_id="owner-1", workspace_id="cad"
    )
    assert events[-1]["action"] == "dfm_analysis_completed"


def test_compression_molding_dfm_preliminary_pass_is_not_approval(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    result = _run(material)
    assert result["status"] == "preliminary_pass"
    assert result["findings"] == []
    assert result["engineering_approval"] == "not_granted"
    assert result["requires_engineer_review"] is True


def test_compression_molding_dfm_requires_approved_material_and_owner(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    pending = materials.register_material(
        name="Pending SMC",
        family="thermoset",
        grade="SMC",
        source_reference="test",
        properties={"density": {"value": 1.8, "unit": "g/cm3"}},
        owner_id="owner-1",
        workspace_id="cad",
        actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    with pytest.raises(PermissionError, match="approved"):
        _run(pending)
    with pytest.raises(PermissionError, match="data owner"):
        _run(pending, actor_id="attacker")


@pytest.mark.parametrize("field,value", [
    ("charge_mass_g", True),
    ("target_charge_mass_g", float("inf")),
    ("charge_placement_review", 1),
    ("molding_pressure_mpa", float("nan")),
    ("mold_temperature_samples_c", []),
    ("mold_temperature_samples_c", [150.0, float("inf")]),
    ("cure_time_s", 0),
    ("parting_line_gap_mm", -0.1),
    ("estimated_shrinkage_percent", True),
    ("warpage_measurements_mm", []),
    ("fiber_orientation_review", "yes"),
])
def test_compression_molding_dfm_rejects_invalid_inputs(
    tmp_path, monkeypatch, field, value
):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis[field] = value
    with pytest.raises(ValueError):
        _run(material, analysis)


def test_compression_molding_dfm_rejects_unknown_and_inconsistent_rules(
    tmp_path, monkeypatch
):
    material = _approved_material(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Unsupported DFM rule"):
        _run(material, rules={"unknown_rule": 1})
    with pytest.raises(ValueError, match="numeric"):
        _run(material, rules={"max_shrinkage_percent": True})
    with pytest.raises(ValueError, match="must not exceed"):
        _run(material, rules={
            "min_charge_mass_ratio": 1.1,
            "max_charge_mass_ratio": 1.0,
        })


def test_compression_molding_dfm_api_is_authenticated_and_material_scoped(
    tmp_path, monkeypatch
):
    from fastapi import HTTPException
    from src.engineering import routes

    material = _approved_material(tmp_path, monkeypatch)
    request = routes.CompressionMoldingDFMRequest(
        material_id=material["material_id"],
        workspace_id="cad",
        analysis=_analysis(),
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_analyze_compression_molding_dfm(
            request, user_id="anonymous"
        )
    assert error.value.status_code == 401

    result = routes.engineering_analyze_compression_molding_dfm(
        request, user_id="owner-1"
    )
    assert result["ok"] is True
    assert result["dfm"]["status"] == "preliminary_pass"
    assert result["dfm"]["engineering_approval"] == "not_granted"
