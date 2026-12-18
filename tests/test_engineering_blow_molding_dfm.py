import pytest

from src.engineering import blow_molding_dfm as dfm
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
        "parison_wall_thickness_samples_mm": [2.0, 2.2, 2.1],
        "final_wall_thickness_samples_mm": [1.8, 2.0, 2.1],
        "pinch_off_review": True,
        "venting_review": True,
        "cooling_temperature_samples_c": [20, 22, 21],
        "estimated_shrinkage_percent": 1.5,
        "warpage_measurements_mm": [0.2, 0.3],
    }


def _run(material, analysis=None, **kwargs):
    return dfm.analyze_blow_molding_dfm(
        analysis if analysis is not None else _analysis(),
        material_id=material["material_id"],
        owner_id="owner-1",
        workspace_id="cad",
        actor_id=kwargs.pop("actor_id", "owner-1"),
        **kwargs,
    )


def test_blow_molding_dfm_reports_configurable_screening_findings(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis.update({
        "parison_wall_thickness_samples_mm": [1.0, 3.0],
        "final_wall_thickness_samples_mm": [1.0, 4.0],
        "pinch_off_review": False,
        "venting_review": False,
        "cooling_temperature_samples_c": [20, 40],
        "estimated_shrinkage_percent": 5,
        "warpage_measurements_mm": [0.2, 2.0],
    })
    result = _run(material, analysis)
    codes = {item["code"] for item in result["findings"]}
    assert {
        "PARISON_WALL_VARIATION", "FINAL_WALL_VARIATION",
        "PINCH_OFF_REVIEW", "VENTING_REVIEW",
        "COOLING_NON_UNIFORMITY", "SHRINKAGE_RISK", "WARPAGE_RISK",
    }.issubset(codes)
    assert result["status"] == "review_required"
    assert result["ruleset_version"] == "eva-blow-molding-dfm-0.1"
    assert result["advisory_only"] is True
    assert result["engineering_approval"] == "not_granted"
    assert result["solver_execution_performed"] is False
    events = materials.list_material_audit(
        material["material_id"], owner_id="owner-1", workspace_id="cad"
    )
    assert events[-1]["action"] == "dfm_analysis_completed"


def test_blow_molding_dfm_preliminary_pass_is_not_engineering_approval(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    result = _run(material)
    assert result["status"] == "preliminary_pass"
    assert result["findings"] == []
    assert result["engineering_approval"] == "not_granted"


def test_blow_molding_dfm_requires_approved_material_and_owner_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    pending = materials.register_material(
        name="Pending HDPE", family="thermoplastic", grade="HDPE",
        source_reference="test", properties={"density": {"value": 0.95, "unit": "g/cm3"}},
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    with pytest.raises(PermissionError, match="approved"):
        _run(pending)
    with pytest.raises(PermissionError, match="data owner"):
        _run(pending, actor_id="attacker")


@pytest.mark.parametrize("field,value", [
    ("pinch_off_review", "yes"),
    ("venting_review", 1),
    ("estimated_shrinkage_percent", True),
    ("parison_wall_thickness_samples_mm", []),
    ("cooling_temperature_samples_c", [20, float("nan")]),
])
def test_blow_molding_dfm_rejects_invalid_inputs(tmp_path, monkeypatch, field, value):
    material = _approved_material(tmp_path, monkeypatch)
    analysis = _analysis()
    analysis[field] = value
    with pytest.raises(ValueError):
        _run(material, analysis)


def test_blow_molding_dfm_rejects_unknown_or_invalid_rules(tmp_path, monkeypatch):
    material = _approved_material(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Unsupported DFM rule"):
        _run(material, rules={"unknown_rule": 1})
    with pytest.raises(ValueError, match="numeric"):
        _run(material, rules={"max_shrinkage_percent": True})


def test_blow_molding_dfm_api_is_authenticated_and_material_scoped(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    material = _approved_material(tmp_path, monkeypatch)
    request = routes.BlowMoldingDFMRequest(
        material_id=material["material_id"],
        workspace_id="cad",
        analysis=_analysis(),
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_analyze_blow_molding_dfm(request, user_id="anonymous")
    assert error.value.status_code == 401

    result = routes.engineering_analyze_blow_molding_dfm(
        request, user_id="owner-1"
    )
    assert result["ok"] is True
    assert result["dfm"]["status"] == "preliminary_pass"
    assert result["dfm"]["engineering_approval"] == "not_granted"
