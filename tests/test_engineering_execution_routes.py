from pathlib import Path

import pytest
from fastapi import HTTPException

from src.data_governance import register_import
from src.engineering import execution_policy, gmsh_adapter, routes


def _prepare_governed_gmsh_job(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "prepared"))
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX_DIR", str(tmp_path / "sandbox"))

    step = tmp_path / "part.step"
    step.write_text(
        "ISO-10303-21;\nHEADER;\n"
        "FILE_DESCRIPTION(('fixture'),'2;1');\nENDSEC;\n"
        "DATA;\n#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    source = register_import(
        step, source="test:step", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1",
        classification="confidential",
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": ["owner-1"], "delete": []},
    )
    script = gmsh_adapter.build_gmsh_mesh_script(
        data_id=source["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", mesh_size_min_mm=0.5, mesh_size_max_mm=2.0,
        approved=True,
    )
    return source, script


def test_gmsh_stage_route_requires_authentication_and_only_stages(tmp_path, monkeypatch):
    source, script = _prepare_governed_gmsh_job(tmp_path, monkeypatch)
    request = routes.GmshStageRequest(
        script_data_id=script["script_data_id"],
        source_data_id=source["data_id"], workspace_id="cad",
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_stage_gmsh_job(request, user_id="anonymous")
    assert error.value.status_code == 401

    result = routes.engineering_stage_gmsh_job(request, user_id="owner-1")
    assert result["ok"] is True
    assert result["staged_job"]["status"] == "staged_not_executed"
    assert result["execution_performed"] is False
    assert Path(result["staged_job"]["job_directory"]).is_dir()


def test_persisted_gmsh_stage_manifest_is_server_resolved_and_owner_scoped(
    tmp_path, monkeypatch
):
    source, script = _prepare_governed_gmsh_job(tmp_path, monkeypatch)
    staged = execution_policy.stage_gmsh_job(
        script["script_data_id"], source["data_id"],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
    )
    resolved = execution_policy.load_staged_gmsh_job(
        staged["job_id"], owner_id="owner-1", workspace_id="cad",
        script_data_id=script["script_data_id"], source_data_id=source["data_id"],
    )
    assert resolved["job_id"] == staged["job_id"]
    assert resolved["staged_geo_sha256"] == staged["staged_geo_sha256"]
    assert resolved["owner_id"] == "owner-1"

    with pytest.raises(PermissionError, match="scope"):
        execution_policy.load_staged_gmsh_job(
            staged["job_id"], owner_id="other-user", workspace_id="cad",
            script_data_id=script["script_data_id"], source_data_id=source["data_id"],
        )


def test_gmsh_approval_route_binds_one_time_approval_to_staged_identity(monkeypatch):
    staged = {
        "job_id": "gmsh-" + "a" * 32,
        "script_data_id": "script-data",
        "source_data_id": "source-data",
        "staged_geo_sha256": "a" * 64,
        "staged_step_sha256": "b" * 64,
    }
    monkeypatch.setattr(
        routes.execution_policy, "load_staged_gmsh_job",
        lambda *args, **kwargs: staged,
    )
    monkeypatch.setattr(
        routes.execution_policy, "build_gmsh_execution_identity",
        lambda job, image: "identity-bound-to-stage-and-image",
    )
    calls = {}

    def approve(*args, **kwargs):
        calls.update(kwargs)
        return {"approval_id": "EVA-EXEC-ONE", "status": "approved_once"}

    monkeypatch.setattr(routes.execution_policy, "approve_execution", approve)
    request = routes.GmshExecutionApprovalRequest(
        job_id=staged["job_id"], script_data_id="script-data",
        source_data_id="source-data", workspace_id="cad",
        image_digest="registry.example/gmsh@sha256:" + "c" * 64,
        approved=True,
    )
    result = routes.engineering_approve_gmsh_execution(request, user_id="owner-1")
    assert result["approval"]["status"] == "approved_once"
    assert result["execution_performed"] is False
    assert calls["tool_id"] == "gmsh"
    assert calls["execution_identity"] == "identity-bound-to-stage-and-image"


def test_gmsh_execute_route_resolves_manifest_and_calls_governed_runner(monkeypatch):
    staged = {"job_id": "gmsh-" + "a" * 32}
    monkeypatch.setattr(
        routes.execution_policy, "load_staged_gmsh_job",
        lambda *args, **kwargs: staged,
    )
    calls = {}

    def run(job, **kwargs):
        calls.update(kwargs)
        return {
            "job_id": job["job_id"], "status": "completed",
            "execution_performed": True, "mesh_generation_performed": True,
        }

    monkeypatch.setattr(routes.execution_policy, "run_gmsh_job", run)
    request = routes.GmshExecuteRequest(
        job_id=staged["job_id"], script_data_id="script-data",
        source_data_id="source-data", workspace_id="cad",
        image_digest="registry.example/gmsh@sha256:" + "c" * 64,
        approval_id="EVA-EXEC-ONE", timeout_seconds=120,
    )
    result = routes.engineering_execute_gmsh_job(request, user_id="owner-1")
    assert result["result"]["mesh_generation_performed"] is True
    assert result["machine_started"] is False
    assert calls["approval_id"] == "EVA-EXEC-ONE"
    assert calls["timeout_seconds"] == 120



def test_execution_approval_revoke_route_requires_authentication_and_revokes(
    monkeypatch,
):
    calls = {}

    def revoke(approval_id, **kwargs):
        calls["approval_id"] = approval_id
        calls.update(kwargs)
        return {"approval_id": approval_id, "status": "revoked"}

    monkeypatch.setattr(routes.execution_policy, "revoke_execution_approval", revoke)
    request = routes.ExecutionApprovalRevokeRequest(workspace_id="cad")

    with pytest.raises(HTTPException) as error:
        routes.engineering_revoke_execution_approval(
            "EVA-EXEC-ONE", request, user_id="anonymous"
        )
    assert error.value.status_code == 401
    assert calls == {}

    result = routes.engineering_revoke_execution_approval(
        "EVA-EXEC-ONE", request, user_id="owner-1"
    )
    assert result == {
        "ok": True,
        "approval": {"approval_id": "EVA-EXEC-ONE", "status": "revoked"},
    }
    assert calls == {
        "approval_id": "EVA-EXEC-ONE",
        "owner_id": "owner-1",
        "workspace_id": "cad",
        "actor_id": "owner-1",
    }


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (KeyError("missing"), 404),
        (PermissionError("forbidden"), 403),
        (ValueError("invalid"), 400),
    ],
)
def test_execution_approval_revoke_route_maps_policy_errors(
    monkeypatch, failure, expected_status
):
    def revoke(*args, **kwargs):
        raise failure

    monkeypatch.setattr(routes.execution_policy, "revoke_execution_approval", revoke)
    request = routes.ExecutionApprovalRevokeRequest(workspace_id="cad")
    with pytest.raises(HTTPException) as error:
        routes.engineering_revoke_execution_approval(
            "EVA-EXEC-ONE", request, user_id="owner-1"
        )
    assert error.value.status_code == expected_status
