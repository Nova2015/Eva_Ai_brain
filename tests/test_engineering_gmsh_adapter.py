from pathlib import Path

import pytest

from src.data_governance import get_record, list_audit_events, register_import
from src.engineering import gmsh_adapter


def _register_step(tmp_path, monkeypatch):
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    step = tmp_path / "part.step"
    step.write_text(
        "ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('fixture'),'2;1');\nENDSEC;\n"
        "DATA;\n#1=(SI_UNIT(.MILLI.,.METRE.));\n#2=CARTESIAN_POINT('',(0.,0.,0.));\nENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    record = register_import(
        step, source="test", owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1",
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": ["owner-1"], "delete": []},
    )
    return step, record


def test_gmsh_script_requires_governed_step_and_creates_reviewable_script(tmp_path, monkeypatch):
    _, record = _register_step(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    manifest = gmsh_adapter.build_gmsh_mesh_script(
        data_id=record["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", mesh_size_min_mm=0.5, mesh_size_max_mm=2.0,
        algorithm_3d=10, element_order=1, approved=True,
    )
    script = Path(manifest["script_path"]).read_text(encoding="utf-8")
    assert manifest["status"] == "prepared_for_review"
    assert manifest["mesh_generation_performed"] is False
    assert manifest["source_data_id"] == record["data_id"]
    governed_script = get_record(manifest["script_data_id"])
    assert governed_script["owner_id"] == "owner-1"
    assert governed_script["workspace_id"] == "cad"
    assert governed_script["sha256"] == manifest["sha256"]
    assert governed_script["classification"] == "confidential"
    assert "SetFactory(" in script
    assert "Merge " in script
    assert "Mesh.MshFileVersion = 2.2;" in script
    assert "Mesh 3;" in script
    assert manifest["mesh_output_path"].endswith(".msh")
    events = list_audit_events(record["data_id"])
    assert events[-1]["action"] == "gmsh_mesh_script_prepared"


def test_gmsh_script_rejects_missing_approval_and_execute_permission(tmp_path, monkeypatch):
    _, record = _register_step(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    args = dict(
        data_id=record["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", mesh_size_min_mm=0.5, mesh_size_max_mm=2.0,
        approved=True,
    )
    with pytest.raises(PermissionError, match="Explicit approval"):
        gmsh_adapter.build_gmsh_mesh_script(**dict(args, approved=False))

    with pytest.raises(PermissionError, match="Execute permission"):
        gmsh_adapter.build_gmsh_mesh_script(**dict(args, workspace_id="other-workspace"))


def test_gmsh_script_rejects_changed_source_hash_and_bad_mesh_settings(tmp_path, monkeypatch):
    step, record = _register_step(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    args = dict(
        data_id=record["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", mesh_size_min_mm=0.5, mesh_size_max_mm=2.0,
        approved=True,
    )
    step.write_text(step.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        gmsh_adapter.build_gmsh_mesh_script(**args)

    step, record = _register_step(tmp_path / "second", monkeypatch)
    with pytest.raises(ValueError, match="cannot exceed"):
        gmsh_adapter.build_gmsh_mesh_script(
            **dict(args, data_id=record["data_id"], mesh_size_min_mm=3, mesh_size_max_mm=2)
        )
    with pytest.raises(ValueError, match="Unsupported 3D mesh algorithm"):
        gmsh_adapter.build_gmsh_mesh_script(
            **dict(args, data_id=record["data_id"], algorithm_3d=10.0)
        )


def test_gmsh_mesh_script_api_is_authenticated_and_never_runs_gmsh(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    _, record = _register_step(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    request = routes.GmshMeshScriptRequest(
        data_id=record["data_id"], workspace_id="cad",
        mesh_size_min_mm=0.5, mesh_size_max_mm=2.0, approved=True,
    )
    with pytest.raises(HTTPException) as error:
        routes.engineering_build_gmsh_mesh_script(request, user_id="anonymous")
    assert error.value.status_code == 401

    result = routes.engineering_build_gmsh_mesh_script(request, user_id="owner-1")
    assert result["mesh_script"]["status"] == "prepared_for_review"
    assert result["mesh_generation_performed"] is False
    assert result["solver_execution_performed"] is False




def test_gmsh_http_api_stages_approves_executes_and_rejects_replay(
    tmp_path, monkeypatch,
):
    import io
    import json
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.engineering import execution_policy, routes, tool_registry

    _, record = _register_step(tmp_path, monkeypatch)
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_user_id] = lambda: "owner-1"
    client = TestClient(app)

    script_response = client.post(
        "/engineering/mesh/gmsh/script",
        json={
            "data_id": record["data_id"], "workspace_id": "cad",
            "mesh_size_min_mm": 0.5, "mesh_size_max_mm": 2.0,
            "approved": True,
        },
    )
    assert script_response.status_code == 200, script_response.text
    script = script_response.json()["mesh_script"]
    assert script_response.json()["mesh_generation_performed"] is False

    stage_response = client.post(
        "/engineering/mesh/gmsh/stage",
        json={
            "script_data_id": script["script_data_id"],
            "source_data_id": record["data_id"], "workspace_id": "cad",
        },
    )
    assert stage_response.status_code == 200, stage_response.text
    staged = stage_response.json()["staged_job"]
    assert stage_response.json()["execution_performed"] is False

    image = "registry.example/eva-gmsh@sha256:" + "d" * 64
    approval_response = client.post(
        "/engineering/mesh/gmsh/approve",
        json={
            "job_id": staged["job_id"],
            "script_data_id": script["script_data_id"],
            "source_data_id": record["data_id"],
            "workspace_id": "cad", "image_digest": image, "approved": True,
        },
    )
    assert approval_response.status_code == 200, approval_response.text
    approval = approval_response.json()["approval"]
    assert approval_response.json()["execution_performed"] is False

    docker = tmp_path / "docker"
    docker.write_text("docker cli placeholder", encoding="utf-8")
    monkeypatch.setattr(
        tool_registry, "resolve_tool",
        lambda tool_id, **kwargs: {"tool_id": tool_id, "executable_path": str(docker.resolve())},
    )
    monkeypatch.setattr(
        execution_policy.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=(image if args[0][-1] == "{{.Id}}" else json.dumps([image])),
            stderr="",
        ),
    )
    mesh_text = (
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n4\n1 0 0 0\n2 1 0 0\n3 0 1 0\n4 0 0 1\n$EndNodes\n"
        "$Elements\n1\n1 4 2 0 1 1 2 3 4\n$EndElements\n"
    )
    launches = []

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            launches.append(argv)
            self.stdout = io.BytesIO(b"gmsh stdout")
            self.stderr = io.BytesIO(b"")
            self.returncode = 0
            cid = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--cidfile=")))
            cid.write_text("e" * 64, encoding="ascii")
            output_dir = Path(staged["output_directory"])
            (output_dir / "mesh.msh").write_text(mesh_text, encoding="ascii")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(execution_policy.subprocess, "Popen", FakeProcess)
    payload = {
        "job_id": staged["job_id"],
        "script_data_id": script["script_data_id"],
        "source_data_id": record["data_id"],
        "workspace_id": "cad", "image_digest": image,
        "approval_id": approval["approval_id"], "timeout_seconds": 30,
    }
    first = client.post("/engineering/mesh/gmsh/execute", json=payload)
    assert first.status_code == 200, first.text
    assert first.json()["result"]["status"] == "completed"
    assert first.json()["result"]["mesh_generation_performed"] is True
    assert first.json()["machine_started"] is False
    assert len(launches) == 1

    import shutil
    shutil.rmtree(staged["output_directory"])
    Path(staged["output_directory"]).mkdir(mode=0o700)
    (Path(staged["job_directory"]) / "container.cid").unlink(missing_ok=True)

    replay = client.post("/engineering/mesh/gmsh/execute", json=payload)
    assert replay.status_code == 403, replay.text
    assert len(launches) == 1

def test_gmsh_api_rejects_boolean_mesh_sizes_and_coerced_approval_values():
    from pydantic import ValidationError
    from src.engineering import routes

    with pytest.raises(ValidationError):
        routes.GmshMeshScriptRequest(
            data_id="EVA-DATA-1", workspace_id="cad",
            mesh_size_min_mm=True, mesh_size_max_mm=2.0, approved=True,
        )
    with pytest.raises(ValidationError):
        routes.GmshMeshScriptRequest(
            data_id="EVA-DATA-1", workspace_id="cad",
            mesh_size_min_mm=0.5, mesh_size_max_mm=2.0, approved="true",
        )
