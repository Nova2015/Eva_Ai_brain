import pytest

from src.engineering import manufacturing_problem_diagnosis as diagnosis


def _run(process_id, defect_code, evidence, actor_id="owner-1", refuted=None):
    return diagnosis.diagnose_manufacturing_problem(
        process_id=process_id,
        defect_code=defect_code,
        observed_evidence=evidence,
        refuted_evidence=[] if refuted is None else refuted,
        workspace_id="plant-a",
        owner_id="owner-1",
        actor_id=actor_id,
    )


def test_catalog_exposes_all_six_manufacturing_processes():
    catalog = diagnosis.list_diagnosis_catalog()
    process_ids = {item["process_id"] for item in catalog["processes"]}
    assert process_ids == {
        "injection_molding",
        "blow_molding",
        "thermoforming",
        "compression_molding",
        "rim_rtm",
        "cnc_machining",
    }
    assert all(item["defects"] for item in catalog["processes"])


def test_injection_short_shot_ranks_only_evidence_supported_candidates():
    result = _run(
        "injection_molding",
        "short_shot",
        [
            "gate_or_runner_restriction_seen",
            "defect_at_last_to_fill_region",
            "flow_path_geometry_changed",
        ],
    )
    assert result["status"] == "evidence_supported_candidates"
    assert result["root_cause_confirmed"] is False
    assert result["possible_causes"][0]["cause_id"] == "restricted_flow_path"
    assert result["possible_causes"][0]["support_level"] == "stronger_evidence_match"
    assert result["execution_performed"] is False
    assert result["engineering_approval"] == "not_granted"


def test_cnc_chatter_returns_checks_actions_and_sources():
    result = _run(
        "cnc_machining",
        "chatter",
        ["tool_overhang_exceeds_tooling_guidance", "workholding_movement_seen"],
    )
    candidate = result["possible_causes"][0]
    assert candidate["cause_id"] == "tool_overhang_or_rigidity"
    assert candidate["diagnostic_checks"]
    assert candidate["corrective_actions"]
    assert candidate["preventive_actions"]
    assert candidate["sources"][0]["organization"] == "Haas Automation"


def test_partial_evidence_does_not_claim_a_root_cause():
    result = _run(
        "thermoforming",
        "webbing",
        ["sheet_temperature_above_validated_window"],
    )
    assert result["root_cause_confirmed"] is False
    assert result["possible_causes"][0]["support_level"] == "partial_evidence_match"
    assert "before selecting a corrective action" in result["next_step"]


def test_empty_evidence_returns_unranked_candidates():
    result = _run("cnc_machining", "chatter", [])
    assert result["status"] == "insufficient_evidence"
    assert all(
        item["support_level"] == "no_matching_evidence"
        for item in result["possible_causes"]
    )


def test_unknown_evidence_is_rejected():
    with pytest.raises(ValueError, match="Unsupported evidence"):
        _run("cnc_machining", "chatter", ["increase_rpm"])


def test_refuting_evidence_demotes_a_partially_supported_candidate():
    result = _run(
        "cnc_machining",
        "chatter",
        ["tool_overhang_exceeds_tooling_guidance", "workholding_movement_seen"],
        refuted=["fixture_or_machine_rigidity_issue_measured"],
    )
    candidate = result["possible_causes"][0]
    assert candidate["cause_id"] == "tool_overhang_or_rigidity"
    assert candidate["support_level"] == "mixed_evidence"
    assert candidate["evidence_match_count"] == 2
    assert candidate["evidence_refuted_count"] == 1
    assert result["evidence_conflicts_detected"] is True
    assert result["root_cause_confirmed"] is False
    assert "Resolve the listed evidence conflicts" in result["next_step"]


def test_only_refuting_evidence_reports_conflicts_not_insufficient_data():
    result = _run(
        "cnc_machining",
        "chatter",
        [],
        refuted=["cutting_edge_damage_seen"],
    )
    assert result["status"] == "evidence_conflicts_detected"
    contradicted = next(
        item for item in result["possible_causes"]
        if item["cause_id"] == "tool_wear_or_damage"
    )
    assert contradicted["support_level"] == "contradicted_by_evidence"
    assert contradicted["refuted_evidence"] == ["cutting_edge_damage_seen"]
    assert result["root_cause_confirmed"] is False


def test_observation_cannot_be_both_positive_and_refuting():
    with pytest.raises(ValueError, match="both observed and refuted"):
        _run("cnc_machining", "chatter", ["tool_wear_visible"], refuted=["tool_wear_visible"])


def test_unknown_refuting_evidence_is_rejected():
    with pytest.raises(ValueError, match="Unsupported evidence"):
        _run("cnc_machining", "chatter", [], refuted=["unknown_measurement"])


def test_duplicate_evidence_is_rejected():
    with pytest.raises(ValueError, match="duplicates"):
        _run("cnc_machining", "chatter", ["tool_wear_visible", "tool_wear_visible"])


def test_unknown_process_and_defect_are_rejected():
    with pytest.raises(KeyError, match="process"):
        _run("welding", "porosity", ["unknown"])
    with pytest.raises(KeyError, match="Defect"):
        _run("cnc_machining", "short_shot", ["unknown"])


def test_diagnosis_requires_authenticated_owner():
    with pytest.raises(PermissionError, match="data owner"):
        _run("cnc_machining", "chatter", ["tool_wear_visible"], actor_id="other-user")


def test_catalog_is_read_only_and_can_be_filtered():
    catalog = diagnosis.list_diagnosis_catalog("rim_rtm")
    assert [item["process_id"] for item in catalog["processes"]] == ["rim_rtm"]
    catalog["processes"][0]["label"] = "tampered"
    fresh = diagnosis.list_diagnosis_catalog("rim_rtm")
    assert fresh["processes"][0]["label"] == "RIM / RTM"


def test_no_matching_evidence_returns_insufficient_evidence():
    result = _run(
        "cnc_machining",
        "chatter",
        [],
    )
    assert result["status"] == "insufficient_evidence"
    assert result["root_cause_confirmed"] is False
    assert all(
        item["support_level"] == "no_matching_evidence"
        for item in result["possible_causes"]
    )


def test_api_requires_authentication_and_returns_advisory_diagnosis():
    from fastapi import HTTPException
    from src.engineering import routes

    request = routes.ManufacturingProblemDiagnosisRequest(
        process_id="cnc_machining",
        defect_code="chatter",
        workspace_id="plant-a",
        observed_evidence=["tool_wear_visible"],
        refuted_evidence=[],
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_diagnose_manufacturing_problem(
            request, user_id="anonymous"
        )
    assert error.value.status_code == 401

    response = routes.engineering_diagnose_manufacturing_problem(
        request, user_id="owner-1"
    )
    assert response["ok"] is True
    assert response["diagnosis"]["root_cause_confirmed"] is False
    conflict_request = routes.ManufacturingProblemDiagnosisRequest(
        process_id="cnc_machining",
        defect_code="chatter",
        workspace_id="plant-a",
        observed_evidence=[],
        refuted_evidence=["cutting_edge_damage_seen"],
    )
    conflict_response = routes.engineering_diagnose_manufacturing_problem(
        conflict_request, user_id="owner-1"
    )
    assert conflict_response["diagnosis"]["status"] == "evidence_conflicts_detected"
