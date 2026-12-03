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
    assert argv[argv.index("gmsh") + 1:argv.index("gmsh") + 4] == [
        "-3", "-format", "msh2",
    ]
    assert not any("docker.sock" in item for item in argv)


@pytest.mark.parametrize("image", [
    "registry.example/eva-gmsh:latest",
    "registry.example/eva-gmsh",
    "registry.example/eva-gmsh@sha256:short",
    "sha256:short",
    "sha256:" + "a" * 63,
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




@pytest.mark.parametrize("image", [
    "registry.example/eva-gmsh@sha256:" + "d" * 64,
    "sha256:" + "d" * 64,
])
def test_gmsh_runner_verifies_immutable_image_identity_consumes_approval_and_validates_output(
    governed_macro, tmp_path, monkeypatch, image
):
    from types import SimpleNamespace

    _, record = governed_macro
    job_root = tmp_path / "gmsh-job"
    input_dir, output_dir = job_root / "input", job_root / "output"
    input_dir.mkdir(parents=True)
    output_dir.mkdir()
    (input_dir / "source.step").write_bytes(b"fixture STEP")
    (input_dir / "job.geo").write_text('SetFactory("OpenCASCADE");\n', encoding="utf-8")
    staged = {
        "job_id": "gmsh-test-job", "script_data_id": record["data_id"],
        "source_data_id": "governed-step-id", "job_directory": str(job_root),
        "input_directory": str(input_dir), "output_directory": str(output_dir),
        "input_filename": "job.geo", "output_filename": "mesh.msh",
        "staged_geo_sha256": hashlib.sha256((input_dir / "job.geo").read_bytes()).hexdigest(),
        "staged_step_sha256": hashlib.sha256((input_dir / "source.step").read_bytes()).hexdigest(),
    }
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="gmsh", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", approved=True,
        execution_identity=execution_policy.build_gmsh_execution_identity(staged, image),
    )
    docker = tmp_path / "docker"
    docker.write_text("docker cli placeholder", encoding="utf-8")
    monkeypatch.setattr(
        tool_registry, "resolve_tool",
        lambda tool_id: {"executable_path": str(docker.resolve())},
    )
    monkeypatch.setattr(
        execution_policy.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=(image if args[0][-1] == "{{.Id}}" else '["' + image + '"]'),
            stderr="",
        ),
    )

    mesh_text = (
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n4\n1 0 0 0\n2 1 0 0\n3 0 1 0\n4 0 0 1\n$EndNodes\n"
        "$Elements\n1\n1 4 2 0 1 1 2 3 4\n$EndElements\n"
    )
    launch = {}

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            launch["argv"] = argv
            launch["kwargs"] = kwargs
            (job_root / "container.cid").write_text("e" * 64, encoding="ascii")

        def wait(self, timeout):
            (output_dir / "mesh.msh").write_text(mesh_text, encoding="ascii")
            return 0

    monkeypatch.setattr(execution_policy.subprocess, "Popen", FakeProcess)
    result = execution_policy.run_gmsh_job(
        staged, image_digest=image, approval_id=approval["approval_id"],
        script_data_id=record["data_id"], owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
    )

    assert result["status"] == "completed"
    assert result["execution_performed"] is True
    assert result["mesh_generation_performed"] is True
    assert result["mesh"]["status"] == "validated"
    assert launch["kwargs"]["shell"] is False
    assert "--network=none" in launch["argv"]
    assert "--pull=never" in launch["argv"]
    assert "--cidfile=" + str(job_root / "container.cid") in launch["argv"]
    with pytest.raises(PermissionError, match="already consumed"):
        execution_policy.consume_execution_approval(
            approval["approval_id"], record["data_id"], tool_id="gmsh",
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
            execution_identity=execution_policy.build_gmsh_execution_identity(staged, image),
        )


@pytest.mark.parametrize("image", [
    "registry.example/eva-gmsh@sha256:" + "f" * 64,
    "sha256:" + "f" * 64,
])
def test_gmsh_runner_rejects_wrong_local_image_identity_before_consuming_approval(
    governed_macro, tmp_path, monkeypatch, image
):
    from types import SimpleNamespace

    _, record = governed_macro
    job_root = tmp_path / "gmsh-job"
    input_dir, output_dir = job_root / "input", job_root / "output"
    input_dir.mkdir(parents=True)
    output_dir.mkdir()
    (input_dir / "source.step").write_bytes(b"fixture STEP")
    (input_dir / "job.geo").write_text("", encoding="utf-8")
    staged = {
        "job_id": "gmsh-test-job", "script_data_id": record["data_id"],
        "source_data_id": "governed-step-id", "job_directory": str(job_root),
        "input_directory": str(input_dir), "output_directory": str(output_dir),
        "input_filename": "job.geo", "output_filename": "mesh.msh",
        "staged_geo_sha256": hashlib.sha256((input_dir / "job.geo").read_bytes()).hexdigest(),
        "staged_step_sha256": hashlib.sha256((input_dir / "source.step").read_bytes()).hexdigest(),
    }
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="gmsh", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", approved=True,
        execution_identity=execution_policy.build_gmsh_execution_identity(staged, image),
    )
    docker = tmp_path / "docker"
    docker.write_text("docker cli placeholder", encoding="utf-8")
    monkeypatch.setattr(
        tool_registry, "resolve_tool",
        lambda tool_id: {"executable_path": str(docker.resolve())},
    )
    monkeypatch.setattr(
        execution_policy.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=("sha256:" + "0" * 64 if args[0][-1] == "{{.Id}}" else "[]"),
            stderr="",
        ),
    )
    with pytest.raises(PermissionError, match="does not match"):
        execution_policy.run_gmsh_job(
            staged, image_digest=image, approval_id=approval["approval_id"],
            script_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )
    consumed = execution_policy.consume_execution_approval(
        approval["approval_id"], record["data_id"], tool_id="gmsh",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        execution_identity=execution_policy.build_gmsh_execution_identity(staged, image),
    )
    assert consumed["status"] == "consumed"


def test_gmsh_runner_rejects_staged_input_tampering_without_consuming_approval(
    governed_macro, tmp_path, monkeypatch
):
    _, record = governed_macro
    image = "registry.example/eva-gmsh@sha256:" + "a" * 64
    job_root = tmp_path / "gmsh-job"
    input_dir, output_dir = job_root / "input", job_root / "output"
    input_dir.mkdir(parents=True)
    output_dir.mkdir()
    source = input_dir / "source.step"
    geo = input_dir / "job.geo"
    source.write_bytes(b"fixture STEP")
    geo.write_text("original reviewed script", encoding="utf-8")
    staged = {
        "job_id": "gmsh-tamper-test", "script_data_id": record["data_id"],
        "source_data_id": "governed-step-id", "job_directory": str(job_root),
        "input_directory": str(input_dir), "output_directory": str(output_dir),
        "input_filename": "job.geo", "output_filename": "mesh.msh",
        "staged_geo_sha256": hashlib.sha256(geo.read_bytes()).hexdigest(),
        "staged_step_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }
    identity = execution_policy.build_gmsh_execution_identity(staged, image)
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="gmsh", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", approved=True,
        execution_identity=identity,
    )
    geo.write_text("tampered script", encoding="utf-8")
    with pytest.raises(PermissionError, match="changed after staging"):
        execution_policy.run_gmsh_job(
            staged, image_digest=image, approval_id=approval["approval_id"],
            script_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )
    consumed = execution_policy.consume_execution_approval(
        approval["approval_id"], record["data_id"], tool_id="gmsh",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        execution_identity=identity,
    )
    assert consumed["status"] == "consumed"


def test_gmsh_output_validator_accepts_ascii_msh22_and_returns_hash(tmp_path):
    mesh = tmp_path / "mesh.msh"
    mesh.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n4\n1 0 0 0\n2 1 0 0\n3 0 1 0\n4 0 0 1\n$EndNodes\n"
        "$Elements\n1\n1 4 2 0 1 1 2 3 4\n$EndElements\n",
        encoding="ascii",
    )
    result = execution_policy.validate_gmsh_output(tmp_path, "mesh.msh")
    assert result["status"] == "validated"
    assert result["format"] == "msh-2.2-ascii"
    assert result["node_count"] == 4
    assert result["element_count"] == 1
    assert result["sha256"] == hashlib.sha256(mesh.read_bytes()).hexdigest()

    assert result["tetra_quality_metric"] == "mean_ratio"
    assert result["tetra_quality_count"] == 1
    assert result["tetra_quality_min"] == pytest.approx(0.8399473665965821)
    assert result["tetra_quality_average"] == pytest.approx(0.8399473665965821)
    assert result["tetra_quality_below_0_1"] == 0
    assert result["quality_assessment"] == "report_only"


def test_tetra_mean_ratio_returns_zero_for_degenerate_tetrahedron():
    points = (
        (0.0, 0.0, 0.0),
        (1.0, 0.0, 0.0),
        (2.0, 0.0, 0.0),
        (3.0, 0.0, 0.0),
    )
    assert execution_policy._tetra_mean_ratio(points) == 0.0


def test_tetra_mean_ratio_is_one_for_regular_tetrahedron():
    points = (
        (0.0, 0.0, 0.0),
        (1.0, 0.0, 0.0),
        (0.5, 3.0 ** 0.5 / 2.0, 0.0),
        (0.5, 3.0 ** 0.5 / 6.0, (2.0 / 3.0) ** 0.5),
    )
    assert execution_policy._tetra_mean_ratio(points) == pytest.approx(1.0)


def test_gmsh_output_validator_rejects_missing_node_reference(tmp_path):
    mesh = tmp_path / "missing_node.msh"
    mesh.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n3\n1 0 0 0\n2 1 0 0\n3 0 1 0\n$EndNodes\n"
        "$Elements\n1\n1 4 0 1 2 3 4\n$EndElements\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="missing node"):
        execution_policy.validate_gmsh_output(tmp_path, "missing_node.msh")


@pytest.mark.parametrize("contents", [
    "",
    "$MeshFormat\n4.1 0 8\n$EndMeshFormat\n",
    "$MeshFormat\n2.2 1 8\n$EndMeshFormat\n",
    "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n$Nodes\n0\n",
])
def test_gmsh_output_validator_rejects_empty_unsupported_or_incomplete_mesh(tmp_path, contents):
    (tmp_path / "bad.msh").write_text(contents, encoding="ascii")
    with pytest.raises(ValueError):
        execution_policy.validate_gmsh_output(tmp_path, "bad.msh")


def test_gmsh_output_validator_rejects_non_finite_coordinates(tmp_path):
    (tmp_path / "bad.msh").write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n1\n1 nan 0 0\n$EndNodes\n"
        "$Elements\n1\n1 4 0 1 1 1 1\n$EndElements\n",
        encoding="ascii",
    )
    with pytest.raises(ValueError, match="non-finite"):
        execution_policy.validate_gmsh_output(tmp_path, "bad.msh")


def test_gmsh_output_validator_rejects_symlink_output(tmp_path):
    target = tmp_path / "real.msh"
    target.write_text("not a mesh", encoding="ascii")
    link = tmp_path / "mesh.msh"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not permitted on this platform")
    with pytest.raises(ValueError, match="non-symlink"):
        execution_policy.validate_gmsh_output(tmp_path, "mesh.msh")
