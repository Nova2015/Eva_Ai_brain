from pathlib import Path
import hashlib

import pytest

from src.engineering import job_manager, runner_leases, tool_registry


def _enable_tool(tmp_path, monkeypatch, tool_id="freecad"):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    tool_registry.list_tools()
    executable = tmp_path / f"{tool_id}-stub.exe"
    executable.write_text("local executable placeholder", encoding="utf-8")
    tool_registry.validate_tool_installation(
        tool_id, executable_path=str(executable), actor_id="owner-1"
    )
    tool_registry.set_tool_enabled(
        tool_id, enabled=True, actor_id="owner-1", approved=True,
        license_confirmed=(tool_id == "catia"),
    )


def test_engineering_job_requires_enabled_validated_tool_and_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    tool_registry.list_tools()
    with pytest.raises(PermissionError, match="not enabled"):
        job_manager.create_job(
            job_type="cad_modify", tool_id="freecad", owner_id="owner-1",
            workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
            input_manifest={"part": "door-trim"},
        )

    _enable_tool(tmp_path, monkeypatch)
    job = job_manager.create_job(
        job_type="cad_modify", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={"part": "door-trim", "operation": "add_rib"},
        requires_approval=False,
    )
    assert job["status"] == "pending_approval"
    assert job["approval_required"] is True

    with pytest.raises(ValueError, match="cannot be claimed"):
        runner_leases.claim_runner_job(
            job["job_id"],
            owner_id="owner-1",
            workspace_id="cad",
            machine_id="machine-b",
            runner_id="runner-1",
            actor_id="worker-1",
        )

    approved = job_manager.approve_job(
        job["job_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="reviewer-1", approved=True,
    )
    assert approved["status"] == "queued"
    assert approved["approved_by"] == "reviewer-1"

    claimed = runner_leases.claim_runner_job(
        job["job_id"],
        owner_id="owner-1",
        workspace_id="cad",
        machine_id="machine-b",
        runner_id="runner-1",
        actor_id="worker-1",
    )
    assert claimed["job"]["status"] == "running"
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    artifact_root = tmp_path / "artifacts"
    monkeypatch.setenv("EVA_ENGINEERING_ARTIFACT_ROOT", str(artifact_root))
    artifact_dir = artifact_root / job["job_id"]
    artifact_dir.mkdir(parents=True)
    artifact = artifact_dir / "model.step"
    artifact.write_bytes(b"verified model output")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    completed = runner_leases.complete_runner_job(
        job["job_id"],
        owner_id="owner-1",
        workspace_id="cad",
        machine_id="machine-b",
        runner_id="runner-1",
        lease_token=claimed["lease_token"],
        actor_id="worker-1",
        output_manifest={
            "artifacts": [{"name": "model.step", "sha256": digest}],
            "results": {"result": "model_updated"},
        },
        verify_dir=artifact_dir,
    )
    assert completed["status"] == "succeeded"
    assert completed["output_manifest"]["results"]["result"] == "model_updated"
    assert completed["output_manifest"]["artifacts"][0]["data_id"].startswith("EVA-DATA-")


def test_job_is_bound_to_selected_machine_no_automatic_failover(tmp_path, monkeypatch):
    _enable_tool(tmp_path, monkeypatch)
    job = job_manager.create_job(
        job_type="fea_solve", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-a", actor_id="owner-1",
        input_manifest={"model": "bracket.step"}, requires_approval=False,
    )
    with pytest.raises(PermissionError, match="automatic machine failover is disabled"):
        runner_leases.claim_runner_job(
            job["job_id"],
            owner_id="owner-1",
            workspace_id="cad",
            machine_id="machine-b",
            runner_id="runner-1",
            actor_id="worker-1",
        )
    assert job_manager.get_job(
        job["job_id"], owner_id="owner-1", workspace_id="cad"
    )["status"] == "queued"


def test_machine_start_jobs_are_rejected_and_machine_operations_need_approval(tmp_path, monkeypatch):
    _enable_tool(tmp_path, monkeypatch)
    with pytest.raises(PermissionError, match="does not automatically start CNC machines"):
        job_manager.create_job(
            job_type="machine_start", tool_id="freecad", owner_id="owner-1",
            workspace_id="cad", machine_id="cnc-1", actor_id="owner-1",
            input_manifest={"program": "part.nc"},
        )

    job = job_manager.create_job(
        job_type="machine_operation", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="cnc-1", actor_id="owner-1",
        input_manifest={"program": "part.nc"}, requires_approval=False,
    )
    assert job["status"] == "pending_approval"


def test_job_events_are_append_only_and_scope_isolation_is_enforced(tmp_path, monkeypatch):
    import sqlite3

    db_path = tmp_path / "engineering.db"
    _enable_tool(tmp_path, monkeypatch)
    job = job_manager.create_job(
        job_type="analysis", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={"analysis": "geometry_check"}, requires_approval=False,
    )
    assert job_manager.get_job(
        job["job_id"], owner_id="other-user", workspace_id="cad"
    ) is None
    events = job_manager.list_job_events(
        job["job_id"], owner_id="owner-1", workspace_id="cad"
    )
    assert events[0]["action"] == "job_created"

    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "UPDATE engineering_job_events SET action='tampered' WHERE job_id=?",
                (job["job_id"],),
            )
    finally:
        conn.close()


def test_job_creation_requires_execute_permission_for_governed_data(tmp_path, monkeypatch):
    from src.data_governance import register_import, set_permissions

    _enable_tool(tmp_path, monkeypatch)
    source = tmp_path / "governed.txt"
    source.write_text("governed engineering input", encoding="utf-8")
    record = register_import(
        source, source="test", owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1",
    )
    set_permissions(
        record["data_id"],
        {"read": ["owner-1", "reviewer-1"], "write": ["owner-1"],
         "execute": [], "delete": []},
        actor_id="owner-1",
    )
    with pytest.raises(PermissionError, match="Execute permission"):
        job_manager.create_job(
            job_type="fea_solve", tool_id="freecad", owner_id="reviewer-1",
            workspace_id="cad", machine_id="machine-b", actor_id="reviewer-1",
            data_id=record["data_id"], input_manifest={"data_id": record["data_id"]},
            requires_approval=False,
        )


def test_engineering_job_api_is_authenticated_and_never_executes_tools(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    _enable_tool(tmp_path, monkeypatch)
    with pytest.raises(HTTPException) as error:
        routes.engineering_list_jobs(workspace_id="cad", user_id="anonymous")
    assert error.value.status_code == 401

    created = routes.engineering_create_job(
        routes.EngineeringJobRequest(
            job_type="cad_modify", tool_id="freecad", workspace_id="cad",
            machine_id="machine-b", input_manifest={"operation": "create_boss"},
        ),
        user_id="owner-1",
    )
    job_id = created["job"]["job_id"]
    assert created["job"]["status"] == "pending_approval"
    assert created["execution_performed"] is False

    approved = routes.engineering_approve_job(
        job_id, workspace_id="cad",
        req=routes.JobApprovalRequest(approved=True), user_id="owner-1",
    )
    assert approved["job"]["status"] == "queued"

    with pytest.raises(HTTPException) as wrong_machine:
        routes.engineering_claim_job(
            job_id, workspace_id="cad",
            req=routes.JobClaimRequest(machine_id="machine-a", runner_id="runner-1"), user_id="owner-1",
        )
    assert wrong_machine.value.status_code == 403

    claimed = routes.engineering_claim_job(
        job_id, workspace_id="cad",
        req=routes.JobClaimRequest(machine_id="machine-b", runner_id="runner-1"), user_id="owner-1",
    )
    assert claimed["job"]["status"] == "running"
    assert claimed["execution_performed"] is False
    assert claimed["machine_started"] is False
    assert claimed["machine_failover"] is False



def test_job_creation_cannot_assign_another_user_as_owner(tmp_path, monkeypatch):
    _enable_tool(tmp_path, monkeypatch)
    with pytest.raises(PermissionError, match="authenticated owner"):
        job_manager.create_job(
            job_type="analysis", tool_id="freecad", owner_id="owner-1",
            workspace_id="cad", machine_id="machine-b", actor_id="attacker",
            input_manifest={"operation": "geometry_check"}, requires_approval=False,
        )
    assert job_manager.list_jobs(owner_id="owner-1", workspace_id="cad") == []


def test_engineering_analysis_requires_approved_material_record(tmp_path, monkeypatch):
    from src.engineering import materials

    _enable_tool(tmp_path, monkeypatch)
    material = materials.register_material(
        name="Test ABS", family="thermoplastic", grade="ABS-TEST",
        source_reference="local://test-fixture/abs",
        properties={
            "density": {"value": 1.04, "unit": "g/cm3"},
            "elastic_modulus": {"value": 2100, "unit": "MPa"},
        },
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        reviewer_id="reviewer-1",
    )
    with pytest.raises(PermissionError, match="Only independently reviewed"):
        job_manager.create_job(
            job_type="fea_solve", tool_id="freecad", owner_id="owner-1",
            workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
            input_manifest={"material_id": material["material_id"]},
            requires_approval=False,
        )

    materials.approve_material(
        material["material_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="reviewer-1", approved=True,
    )
    job = job_manager.create_job(
        job_type="fea_solve", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={"material_id": material["material_id"]},
        requires_approval=False,
    )
    assert job["status"] == "queued"



def test_job_creation_rejects_malformed_workflow_metadata_and_classification(tmp_path, monkeypatch):
    _enable_tool(tmp_path, monkeypatch)
    base = dict(
        job_type="analysis", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={"operation": "geometry_check"}, requires_approval=False,
    )
    with pytest.raises(ValueError, match="depends_on must be a list"):
        job_manager.create_job(**base, depends_on=())
    with pytest.raises(ValueError, match="workflow_id must be a non-empty string"):
        job_manager.create_job(**base, workflow_id=42)
    with pytest.raises(ValueError, match="step_id must be a non-empty string"):
        job_manager.create_job(**base, workflow_id="workflow-1", step_id=42)
    with pytest.raises(ValueError, match="unsupported data classification"):
        job_manager.create_job(**base, classification=[])
    with pytest.raises(ValueError, match="material_id must be a non-empty string"):
        job_manager.create_job(**dict(base, input_manifest={"material_id": []}))


def test_job_creation_blocks_case_insensitive_machine_start(tmp_path, monkeypatch):
    _enable_tool(tmp_path, monkeypatch)
    with pytest.raises(PermissionError, match="does not automatically start"):
        job_manager.create_job(
            job_type="Machine_Start", tool_id="freecad", owner_id="owner-1",
            workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
            input_manifest={}, requires_approval=True,
        )



def test_engineering_job_cannot_downgrade_governed_source_classification(tmp_path, monkeypatch):
    from src.data_governance import register_import

    _enable_tool(tmp_path, monkeypatch)
    source = tmp_path / "sensitive-input.txt"
    source.write_text("sensitive engineering input", encoding="utf-8")
    record = register_import(
        source, source="test", owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", classification="restricted",
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": ["owner-1"], "delete": []},
    )
    base = dict(
        job_type="fea_solve", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={"data_id": record["data_id"]}, data_id=record["data_id"],
        requires_approval=False,
    )
    with pytest.raises(PermissionError, match="cannot be lower"):
        job_manager.create_job(**base, classification="private")
    allowed = job_manager.create_job(**base, classification="restricted")
    assert allowed["classification"] == "restricted"

def test_job_completion_validates_artifacts_and_verifies_sha256(tmp_path, monkeypatch):
    _enable_tool(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    job = job_manager.create_job(
        job_type="analysis", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={"operation": "mesh_validation"}, requires_approval=False,
    )
    artifact_root = tmp_path / "artifacts"
    artifact_dir = artifact_root / job["job_id"]
    artifact_dir.mkdir(parents=True)
    monkeypatch.setenv("EVA_ENGINEERING_ARTIFACT_ROOT", str(artifact_root))
    claimed = runner_leases.claim_runner_job(
        job["job_id"],
        owner_id="owner-1",
        workspace_id="cad",
        machine_id="machine-b",
        runner_id="runner-1",
        actor_id="worker-1",
    )

    with pytest.raises(ValueError, match="non-empty list"):
        runner_leases.complete_runner_job(
            job["job_id"],
            owner_id="owner-1",
            workspace_id="cad",
            machine_id="machine-b",
            runner_id="runner-1",
            lease_token=claimed["lease_token"],
            actor_id="worker-1",
            output_manifest={},
            verify_dir=artifact_dir,
        )

    artifact = artifact_dir / "mesh.msh"
    artifact.write_bytes(b"verified mesh bytes")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    manifest = {"artifacts": [{"name": "mesh.msh", "sha256": digest}]}

    with pytest.raises(ValueError, match="hash mismatch"):
        runner_leases.complete_runner_job(
            job["job_id"],
            owner_id="owner-1",
            workspace_id="cad",
            machine_id="machine-b",
            runner_id="runner-1",
            lease_token=claimed["lease_token"],
            actor_id="worker-1",
            output_manifest={"artifacts": [{"name": "mesh.msh", "sha256": "a" * 64}]},
            verify_dir=artifact_dir,
        )

    completed = runner_leases.complete_runner_job(
        job["job_id"],
        owner_id="owner-1",
        workspace_id="cad",
        machine_id="machine-b",
        runner_id="runner-1",
        lease_token=claimed["lease_token"],
        actor_id="worker-1",
        output_manifest=manifest,
        verify_dir=artifact_dir,
    )
    assert completed["status"] == "succeeded"


def test_job_completion_rejects_unsafe_artifact_names(tmp_path, monkeypatch):
    _enable_tool(tmp_path, monkeypatch)
    job = job_manager.create_job(
        job_type="analysis", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={}, requires_approval=False,
    )
    artifact_root = tmp_path / "artifacts"
    artifact_dir = artifact_root / job["job_id"]
    artifact_dir.mkdir(parents=True)
    monkeypatch.setenv("EVA_ENGINEERING_ARTIFACT_ROOT", str(artifact_root))
    claimed = runner_leases.claim_runner_job(
        job["job_id"],
        owner_id="owner-1",
        workspace_id="cad",
        machine_id="machine-b",
        runner_id="runner-1",
        actor_id="worker-1",
    )
    with pytest.raises(ValueError, match="unsafe"):
        runner_leases.complete_runner_job(
            job["job_id"],
            owner_id="owner-1",
            workspace_id="cad",
            machine_id="machine-b",
            runner_id="runner-1",
            lease_token=claimed["lease_token"],
            actor_id="worker-1",
            output_manifest={
                "artifacts": [{"name": "../escape.msh", "sha256": "a" * 64}]
            },
            verify_dir=artifact_dir,
        )


def test_resolve_job_artifact_dir_is_scoped_and_server_configured(tmp_path, monkeypatch):
    _enable_tool(tmp_path, monkeypatch)
    job = job_manager.create_job(
        job_type="analysis", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={}, requires_approval=False,
    )
    root = tmp_path / "artifacts"
    artifact_dir = root / job["job_id"]
    artifact_dir.mkdir(parents=True)
    monkeypatch.setenv("EVA_ENGINEERING_ARTIFACT_ROOT", str(root))
    assert job_manager.resolve_job_artifact_dir(
        job["job_id"], owner_id="owner-1", workspace_id="cad"
    ) == artifact_dir.resolve()
    with pytest.raises(KeyError):
        job_manager.resolve_job_artifact_dir(
            job["job_id"], owner_id="other-user", workspace_id="cad"
        )



def test_legacy_job_claim_and_completion_are_disabled():
    with pytest.raises(PermissionError, match="Direct job claiming is disabled"):
        job_manager.claim_job(
            "job-1",
            owner_id="owner-1",
            workspace_id="cad",
            machine_id="machine-a",
            actor_id="runner-a",
        )

    with pytest.raises(PermissionError, match="Direct job completion is disabled"):
        job_manager.complete_job(
            "job-1",
            owner_id="owner-1",
            workspace_id="cad",
            actor_id="runner-a",
            output_manifest={"artifacts": []},
        )

def test_verified_job_outputs_are_registered_as_governed_data_ids(tmp_path, monkeypatch):
    from src.data_governance import get_record, list_audit_events

    _enable_tool(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    job = job_manager.create_job(
        job_type="analysis", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-b", actor_id="owner-1",
        input_manifest={"operation": "mesh_validation"},
        classification="private", requires_approval=False,
    )
    artifact_root = tmp_path / "artifacts"
    artifact_dir = artifact_root / job["job_id"]
    artifact_dir.mkdir(parents=True)
    artifact = artifact_dir / "mesh.msh"
    artifact.write_bytes(b"verified engineering mesh")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    monkeypatch.setenv("EVA_ENGINEERING_ARTIFACT_ROOT", str(artifact_root))

    claimed = runner_leases.claim_runner_job(
        job["job_id"], owner_id="owner-1", workspace_id="cad",
        machine_id="machine-b", runner_id="runner-1", actor_id="owner-1",
    )
    completed = runner_leases.complete_runner_job(
        job["job_id"], owner_id="owner-1", workspace_id="cad",
        machine_id="machine-b", runner_id="runner-1",
        lease_token=claimed["lease_token"], actor_id="owner-1",
        output_manifest={"artifacts": [{"name": "mesh.msh", "sha256": digest}]},
        verify_dir=job_manager.resolve_job_artifact_dir(
            job["job_id"], owner_id="owner-1", workspace_id="cad"
        ),
    )

    output_artifact = completed["output_manifest"]["artifacts"][0]
    assert output_artifact["sha256"] == digest
    assert output_artifact["data_id"].startswith("EVA-DATA-")
    assert output_artifact["classification"] == "confidential"
    record = get_record(output_artifact["data_id"])
    assert record["owner_id"] == "owner-1"
    assert record["workspace_id"] == "cad"
    assert record["sha256"] == digest
    assert record["classification"] == "confidential"
    events = list_audit_events(output_artifact["data_id"])
    assert events[0]["action"] == "import_registered"
    job_events = job_manager.list_job_events(
        job["job_id"], owner_id="owner-1", workspace_id="cad"
    )
    completion_event = next(event for event in job_events if event["action"] == "job_completed")
    assert output_artifact["data_id"] in completion_event["details"]["artifact_data_ids"]

def test_engineering_job_completion_api_returns_governed_output_data_ids(tmp_path, monkeypatch):
    from src.data_governance import get_record
    from src.engineering import routes

    _enable_tool(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    created = routes.engineering_create_job(
        routes.EngineeringJobRequest(
            job_type="analysis", tool_id="freecad", workspace_id="cad",
            machine_id="machine-b", input_manifest={"operation": "mesh_check"},
            classification="internal", requires_approval=False,
        ),
        user_id="owner-1",
    )
    job_id = created["job"]["job_id"]
    claimed = routes.engineering_claim_job(
        job_id, workspace_id="cad",
        req=routes.JobClaimRequest(machine_id="machine-b", runner_id="runner-api"),
        user_id="owner-1",
    )
    artifact_root = tmp_path / "api-artifacts"
    artifact_dir = artifact_root / job_id
    artifact_dir.mkdir(parents=True)
    artifact = artifact_dir / "mesh.msh"
    artifact.write_bytes(b"api verified mesh")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    monkeypatch.setenv("EVA_ENGINEERING_ARTIFACT_ROOT", str(artifact_root))

    response = routes.engineering_complete_job(
        job_id, workspace_id="cad",
        req=routes.JobCompletionRequest(
            machine_id="machine-b", runner_id="runner-api",
            lease_token=claimed["lease_token"],
            output_manifest={"artifacts": [{"name": "mesh.msh", "sha256": digest}]},
        ),
        user_id="owner-1",
    )
    assert response["job"]["status"] == "succeeded"
    data_id = response["job"]["output_manifest"]["artifacts"][0]["data_id"]
    assert get_record(data_id)["sha256"] == digest

def test_data_governance_rejects_caller_supplied_hash_or_size_mismatch(tmp_path, monkeypatch):
    from src.data_governance import list_records, register_import

    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    source = tmp_path / "output.bin"
    payload = b"trusted bytes must match the recorded digest"
    source.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    with pytest.raises(ValueError, match="does not match the current file bytes"):
        register_import(
            source, source="test", owner_id="owner-1", workspace_id="cad",
            actor_id="owner-1", content_sha256="0" * 64,
            content_size_bytes=len(payload),
        )
    with pytest.raises(ValueError, match="does not match the current file bytes"):
        register_import(
            source, source="test", owner_id="owner-1", workspace_id="cad",
            actor_id="owner-1", content_sha256=digest,
            content_size_bytes=len(payload) + 1,
        )
    with pytest.raises(ValueError, match="must be provided together"):
        register_import(
            source, source="test", owner_id="owner-1", workspace_id="cad",
            actor_id="owner-1", content_sha256=digest,
        )
    assert list_records(owner_id="owner-1", workspace_id="cad") == []
