import pytest

from src.engineering import thermoforming_dfm as dfm
from src.engineering import materials


def _approved_material(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    item = materials.register_material(
        name="DFM HDPE", family="thermoplastic", grade="HDPE",
        source_reference="test-material-source",
        properties={"density": {"value": 0.95, "unit": "g/cm3"}},
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    materials.approve_material(
        item["material_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="reviewer-1", approved=True,
    )
    return item


def _analysis():
    return {
        "sheet_thickness_samples_mm": [2.0, 2.1, 2.2],
        "draw_ratio": 2.0,
        "corner_radius_samples_mm": [3.0, 4.0],
        "draft_angles_deg": [3.0, 5.0],
        "heating_temperature_samples_c": [150, 155, 152],
        "cooling_temperature_samples_c": [20, 22, 21],
        "estimated_shrinkage_percent": 1.5,
        "warpage_measurements_mm": [0.2, 0.3],
        "trimming_allowance_mm": 3.0,
        "webbing_review": True,
    }


def _run(material, analysis=None, **kwargs):
    return dfm.analyze_thermoforming_dfm(
        analysis if analysis is not None else _analysis(),
        material_id=material["material_id"],
        owner_id="owner-1",
        workspace_id="cad",
        actor_id=kwargs.pop("actor_id", "owner-1"),
        **kwargs,
    )


def test_thermoforming_dfm_reports_all_screening_findings(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis.update({
        "sheet_thickness_samples_mm": [1.0, 3.0],
        "draw_ratio": 4.0,
        "corner_radius_samples_mm": [0.5, 1.0],
        "draft_angles_deg": [0.5, 1.0],
        "heating_temperature_samples_c": [100, 130],
        "cooling_temperature_samples_c": [20, 45],
        "estimated_shrinkage_percent": 5,
        "warpage_measurements_mm": [0.2, 2.0],
        "trimming_allowance_mm": 0.5,
        "webbing_review": False,
    })
    result = _run(material, analysis)
    codes = {item["code"] for item in result["findings"]}
    assert {
        "SHEET_THICKNESS_VARIATION", "DRAW_RATIO_REVIEW",
        "CORNER_RADIUS_THINNING_RISK", "LOW_DRAFT_ANGLE",
        "HEATING_NON_UNIFORMITY", "COOLING_NON_UNIFORMITY",
        "SHRINKAGE_RISK", "WARPAGE_RISK",
        "TRIMMING_ALLOWANCE_REVIEW", "WEBBING_REVIEW",
    }.issubset(codes)
    assert result["status"] == "review_required"
    assert result["ruleset_version"] == "eva-thermoforming-dfm-0.1"
    assert result["advisory_only"] is True
    assert result["engineering_approval"] == "not_granted"
    assert result["solver_execution_performed"] is False
    events = materials.list_material_audit(
        material["material_id"], owner_id="owner-1", workspace_id="cad"
    )
    assert events[-1]["action"] == "dfm_analysis_completed"


def test_thermoforming_dfm_preliminary_pass_is_not_approval(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    result = _run(material)
    assert result["status"] == "preliminary_pass"
    assert result["findings"] == []
    assert result["engineering_approval"] == "not_granted"
    assert result["requires_engineer_review"] is True


def test_thermoforming_dfm_requires_approved_material_and_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    pending = materials.register_material(
        name="Pending HDPE", family="thermoplastic", grade="HDPE",
        source_reference="test",
        properties={"density": {"value": 0.95, "unit": "g/cm3"}},
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    with pytest.raises(PermissionError, match="approved"):
        _run(pending)
    with pytest.raises(PermissionError, match="data owner"):
        _run(pending, actor_id="attacker")


@pytest.mark.parametrize("field,value", [
    ("draw_ratio", True),
    ("estimated_shrinkage_percent", float("nan")),
    ("sheet_thickness_samples_mm", []),
    ("corner_radius_samples_mm", [2.0, float("inf")]),
    ("draft_angles_deg", []),
    ("heating_temperature_samples_c", [100, float("nan")]),
    ("cooling_temperature_samples_c", [20, True]),
    ("warpage_measurements_mm", []),
    ("trimming_allowance_mm", True),
    ("webbing_review", 1),
])
def test_thermoforming_dfm_rejects_invalid_inputs(
    tmp_path, monkeypatch, field, value
):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis[field] = value
    with pytest.raises(ValueError):
        _run(material, analysis)


def test_thermoforming_dfm_rejects_unknown_or_invalid_rules(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Unsupported DFM rule"):
        _run(material, rules={"unknown_rule": 1})
    with pytest.raises(ValueError, match="numeric"):
        _run(material, rules={"max_shrinkage_percent": True})
    with pytest.raises(ValueError, match="strings"):
        _run(material, rules={1: 2})


def test_thermoforming_dfm_api_is_authenticated_and_material_scoped(
    tmp_path, monkeypatch
):
    from fastapi import HTTPException
    from src.engineering import routes

    material = _approved_material(tmp_path, monkeypatch)
    request = routes.ThermoformingDFMRequest(
        material_id=material["material_id"],
        workspace_id="cad",
        analysis=_analysis(),
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_analyze_thermoforming_dfm(
            request, user_id="anonymous"
        )
    assert error.value.status_code == 401

    result = routes.engineering_analyze_thermoforming_dfm(
        request, user_id="owner-1"
    )
    assert result["ok"] is True
    assert result["dfm"]["status"] == "preliminary_pass"
    assert result["dfm"]["engineering_approval"] == "not_granted"
