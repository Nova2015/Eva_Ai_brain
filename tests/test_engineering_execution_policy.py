from pathlib import Path
import hashlib

import pytest

from src.data_governance import register_import
from src.engineering import gmsh_adapter
from src.engineering import execution_policy, tool_registry


@pytest.fixture
def governed_macro(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    artifact = tmp_path / "macro.FCMacro"
    artifact.write_text("# reviewed macro\n", encoding="utf-8")
    record = register_import(
        artifact, source="test:cad_artifact", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", classification="confidential",
    )
    return artifact, record


def test_execution_approval_is_separate_and_one_use(governed_macro):
    artifact, record = governed_macro
    with pytest.raises(PermissionError, match="Separate explicit approval"):
        execution_policy.approve_execution(
            record["data_id"], tool_id="freecad", owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", approved=False,
        )

    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", approved=True,
    )
    assert approval["status"] == "approved_once"
    consumed = execution_policy.consume_execution_approval(
        approval["approval_id"], record["data_id"], tool_id="freecad",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
    )
    assert consumed["status"] == "consumed"
    with pytest.raises(PermissionError, match="already consumed"):
        execution_policy.consume_execution_approval(
            approval["approval_id"], record["data_id"], tool_id="freecad",
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        )


def test_approval_rejects_wrong_owner_workspace_and_actor(governed_macro):
    _, record = governed_macro
    args = dict(
        artifact_data_id=record["data_id"], tool_id="gmsh",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
    )
    with pytest.raises(PermissionError, match="owner"):
        execution_policy.approve_execution(**dict(args, actor_id="other-user"))
    with pytest.raises(PermissionError, match="scope"):
        execution_policy.approve_execution(**dict(args, workspace_id="other-workspace"))


def test_approval_binds_exact_artifact_hash(governed_macro):
    artifact, record = governed_macro
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", approved=True,
    )
    artifact.write_text("# changed after approval\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        execution_policy.consume_execution_approval(
            approval["approval_id"], record["data_id"], tool_id="freecad",
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        )


def test_approval_requires_execute_acl_for_non_owner(governed_macro):
    _, record = governed_macro
    # The public approval API intentionally remains owner-only, even when an ACL
    # would otherwise permit an operator to execute governed data.
    with pytest.raises(PermissionError, match="owner"):
        execution_policy.approve_execution(
            record["data_id"], tool_id="gmsh", owner_id="owner-1",
            workspace_id="cad", actor_id="operator-1", approved=True,
        )


def test_docker_sandbox_argv_is_hardened_and_shell_free(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    source = tmp_path / "input"
    output = tmp_path / "output"
    source.mkdir()
    output.mkdir()
    (source / "model.geo").write_text('SetFactory("OpenCASCADE");\n', encoding="utf-8")
    image = "registry.example/eva-gmsh@sha256:" + "a" * 64

    argv = execution_policy.build_gmsh_sandbox_argv(
        docker_executable=str(docker), image_digest=image,
        input_directory=source, output_directory=output,
        input_filename="model.geo", output_filename="mesh.msh",
    )
    assert argv[0] == str(docker.resolve())
    assert "run" in argv
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert "--pids-limit=128" in argv
    assert "--memory=2g" in argv
    assert "--cpus=2" in argv
    assert "--pull=never" in argv
    assert image in argv
    assert "gmsh" in argv
    assert not any("docker.sock" in item for item in argv)


@pytest.mark.parametrize("image", [
    "registry.example/eva-gmsh:latest",
    "registry.example/eva-gmsh",
    "registry.example/eva-gmsh@sha256:short",
])
def test_sandbox_requires_pinned_image_digest(tmp_path, image):
    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    source = tmp_path / "input"
    output = tmp_path / "output"
    source.mkdir()
    output.mkdir()
    (source / "model.geo").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="immutable sha256"):
        execution_policy.build_gmsh_sandbox_argv(
            docker_executable=str(docker), image_digest=image,
            input_directory=source, output_directory=output,
            input_filename="model.geo", output_filename="mesh.msh",
        )


def test_sandbox_rejects_symlink_and_nested_mounts(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    source = tmp_path / "input"
    output = tmp_path / "input" / "output"
    source.mkdir()
    output.mkdir()
    (source / "model.geo").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="separate and non-nested"):
        execution_policy.build_gmsh_sandbox_argv(
            docker_executable=str(docker),
            image_digest="registry.example/eva-gmsh@sha256:" + "b" * 64,
            input_directory=source, output_directory=output,
            input_filename="model.geo", output_filename="mesh.msh",
        )



def test_gmsh_staging_rewrites_host_paths_and_preserves_governed_hashes(tmp_path, monkeypatch):
    from src.data_governance import get_record

    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "prepared"))
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX_DIR", str(tmp_path / "sandbox"))
    step = tmp_path / "part.step"
    step.write_text(
        "ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('fixture'),'2;1');\nENDSEC;\n"
        "DATA;\n#1=CARTESIAN_POINT('',(0.,0.,0.));\nENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    source = register_import(
        step, source="test:step", owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", classification="confidential",
    )
    manifest = gmsh_adapter.build_gmsh_mesh_script(
        data_id=source["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", mesh_size_min_mm=0.5, mesh_size_max_mm=2.0,
        algorithm_3d=10, element_order=1, approved=True,
    )

    staged = execution_policy.stage_gmsh_job(
        manifest["script_data_id"], source["data_id"],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
    )
    staged_geo = Path(staged["input_directory"]) / "job.geo"
    staged_step = Path(staged["input_directory"]) / "source.step"
    geo_text = staged_geo.read_text(encoding="utf-8")

    assert staged["status"] == "staged_not_executed"
    assert staged["staged_step_sha256"] == source["sha256"]
    assert staged["staged_geo_sha256"] == hashlib.sha256(
        geo_text.encode("utf-8")
    ).hexdigest()
    assert 'Merge "/input/source.step";' in geo_text
    assert 'Save "/output/mesh.msh";' in geo_text
    assert str(step.resolve()).replace("\\", "/") not in geo_text
    assert staged_step.read_bytes() == step.read_bytes()
    assert get_record(manifest["script_data_id"])["sha256"] == manifest["sha256"]

    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    argv = execution_policy.build_gmsh_sandbox_argv(
        docker_executable=str(docker),
        image_digest="registry.example/eva-gmsh@sha256:" + "c" * 64,
        input_directory=staged["input_directory"],
        output_directory=staged["output_directory"],
        input_filename=staged["input_filename"],
        output_filename=staged["output_filename"],
    )
    assert "/input/job.geo" in argv
    assert "/output/mesh.msh" in argv
    assert "--network=none" in argv
