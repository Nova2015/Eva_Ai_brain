import pytest

from src.engineering import materials, rim_rtm_dfm as dfm


def _approved_material(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    item = materials.register_material(
        name="DFM RTM Epoxy",
        family="thermoset",
        grade="Epoxy Composite",
        source_reference="test-rim-rtm-material",
        properties={"density": {"value": 1.2, "unit": "g/cm3"}},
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
        "resin_viscosity_mpa_s": 250.0,
        "injection_pressure_mpa": 5.0,
        "fill_time_s": 60.0,
        "gel_time_s": 300.0,
        "mold_temperature_samples_c": [80.0, 84.0, 82.0],
        "fiber_volume_fraction": 0.4,
        "preform_compaction_review": True,
        "venting_review": True,
        "vacuum_pressure_kpa_abs": 20.0,
        "measured_void_content_percent": 0.5,
        "actual_mix_ratio": 100.0,
        "target_mix_ratio": 100.0,
        "cure_time_s": 1200.0,
        "estimated_shrinkage_percent": 1.2,
        "warpage_measurements_mm": [0.2, 0.3],
    }


def _run(material, analysis=None, **kwargs):
    return dfm.analyze_rim_rtm_dfm(
        analysis if analysis is not None else _analysis(),
        material_id=material["material_id"],
        owner_id="owner-1",
        workspace_id="cad",
        actor_id=kwargs.pop("actor_id", "owner-1"),
        **kwargs,
    )


def test_rim_rtm_dfm_preliminary_pass_is_advisory_not_approval(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    result = _run(material)
    assert result["status"] == "preliminary_pass"
    assert result["findings"] == []
    assert result["ruleset_version"] == "eva-rim-rtm-dfm-0.1"
    assert result["fill_time_to_gel_time_ratio"] == pytest.approx(0.2)
    assert result["advisory_only"] is True
    assert result["engineering_approval"] == "not_granted"
    assert result["solver_execution_performed"] is False
    assert result["requires_engineer_review"] is True


def test_rim_rtm_dfm_reports_process_and_quality_findings(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis.update({
        "resin_viscosity_mpa_s": 900.0,
        "injection_pressure_mpa": 15.0,
        "fill_time_s": 280.0,
        "gel_time_s": 300.0,
        "mold_temperature_samples_c": [70.0, 95.0],
        "fiber_volume_fraction": 0.75,
        "preform_compaction_review": False,
        "venting_review": False,
        "vacuum_pressure_kpa_abs": 35.0,
        "measured_void_content_percent": 4.0,
        "actual_mix_ratio": 120.0,
        "target_mix_ratio": 100.0,
        "cure_time_s": 4000.0,
        "estimated_shrinkage_percent": 5.0,
        "warpage_measurements_mm": [0.2, 2.0],
    })
    result = _run(material, analysis)
    codes = {item["code"] for item in result["findings"]}
    assert {
        "RESIN_VISCOSITY_REVIEW",
        "INJECTION_PRESSURE_REVIEW",
        "FILL_TIME_MARGIN_LOW",
        "MOLD_TEMPERATURE_NON_UNIFORMITY",
        "FIBER_VOLUME_FRACTION_REVIEW",
        "PREFORM_COMPACTION_REVIEW",
        "VENTING_REVIEW",
        "VOID_CONTENT_RISK",
        "RESIN_MIX_RATIO_REVIEW",
        "CURE_CYCLE_REVIEW",
        "SHRINKAGE_RISK",
        "WARPAGE_RISK",
    }.issubset(codes)
    assert result["status"] == "review_required"
    events = materials.list_material_audit(
        material["material_id"], owner_id="owner-1", workspace_id="cad"
    )
    assert events[-1]["action"] == "dfm_analysis_completed"


def test_rim_rtm_dfm_flags_fill_time_that_reaches_gel_time(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis["fill_time_s"] = 300.0
    result = _run(material, analysis)
    assert "FILL_AFTER_GEL_RISK" in {x["code"] for x in result["findings"]}


def test_rim_rtm_dfm_requires_approved_material_and_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    pending = materials.register_material(
        name="Pending RTM Resin",
        family="thermoset",
        grade="Epoxy",
        source_reference="test",
        properties={"density": {"value": 1.2, "unit": "g/cm3"}},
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
    ("resin_viscosity_mpa_s", True),
    ("injection_pressure_mpa", float("inf")),
    ("fill_time_s", 0),
    ("gel_time_s", float("nan")),
    ("mold_temperature_samples_c", []),
    ("mold_temperature_samples_c", [80.0, float("inf")]),
    ("fiber_volume_fraction", 1.1),
    ("preform_compaction_review", 1),
    ("venting_review", "yes"),
    ("vacuum_pressure_kpa_abs", 102.0),
    ("measured_void_content_percent", -0.1),
    ("actual_mix_ratio", True),
    ("target_mix_ratio", 0),
    ("cure_time_s", float("inf")),
    ("estimated_shrinkage_percent", True),
    ("warpage_measurements_mm", []),
])
def test_rim_rtm_dfm_rejects_invalid_inputs(tmp_path, monkeypatch, field, value):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis[field] = value
    with pytest.raises(ValueError):
        _run(material, analysis)


def test_rim_rtm_dfm_rejects_invalid_rules(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Unsupported DFM rule"):
        _run(material, rules={"unknown_rule": 1})
    with pytest.raises(ValueError, match="numeric"):
        _run(material, rules={"max_void_content_percent": True})
    with pytest.raises(ValueError, match="must not exceed"):
        _run(material, rules={
            "min_fiber_volume_fraction": 0.7,
            "max_fiber_volume_fraction": 0.6,
        })


def test_rim_rtm_dfm_api_is_authenticated_and_material_scoped(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    material = _approved_material(tmp_path, monkeypatch)
    request = routes.RIMRTMDFMRequest(
        material_id=material["material_id"],
        workspace_id="cad",
        analysis=_analysis(),
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_analyze_rim_rtm_dfm(request, user_id="anonymous")
    assert error.value.status_code == 401

    result = routes.engineering_analyze_rim_rtm_dfm(request, user_id="owner-1")
    assert result["ok"] is True
    assert result["dfm"]["status"] == "preliminary_pass"
    assert result["dfm"]["engineering_approval"] == "not_granted"
