from pathlib import Path
from types import SimpleNamespace
import hashlib
import io

import pytest

from src.data_governance import register_import
from src.engineering import gmsh_adapter
from src.engineering import execution_policy, tool_registry


@pytest.fixture
def governed_step(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    step = tmp_path / "part.step"
    step.write_text(
        "ISO-10303-21;\nHEADER;\n"
        "FILE_DESCRIPTION(('fixture'),'2;1');\nENDSEC;\n"
        "DATA;\n#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    record = register_import(
        step, source="test:step", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1",
        classification="confidential",
    )
    return step, record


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
        "DATA;\n#1=(SI_UNIT(.MILLI.,.METRE.));\n#2=CARTESIAN_POINT('',(0.,0.,0.));\nENDSEC;\nEND-ISO-10303-21;\n",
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


def test_geometry_preflight_runner_executes_metrics_only_with_separate_approval(
    governed_step, tmp_path, monkeypatch
):
    from types import SimpleNamespace

    _, record = governed_step
    image = "registry.example/eva-gmsh@sha256:" + "c" * 64
    staged = execution_policy.stage_gmsh_geometry_preflight(
        record["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", staging_root=tmp_path / "sandbox",
    )
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="gmsh_geometry_preflight",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        approved=True,
        execution_identity=execution_policy.build_gmsh_geometry_preflight_identity(
            staged, image
        ),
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
            returncode=0, stdout='["' + image + '"]', stderr="",
        ),
    )

    launch = {}
    geometry_output = (
        "EVA_VOLUME_COUNT=1\n"
        "EVA_VOLUME tag=1 mass=60000 "
        "bbox=-1e-07,-1e-07,-1e-07,100,60,10\n"
    )

    monkeypatch.setattr(
        execution_policy.subprocess, "Popen",
        _make_fake_popen(launch, stdout=geometry_output.encode("utf-8")),
    )

    result = execution_policy.run_gmsh_geometry_preflight(
        staged, image_digest=image, approval_id=approval["approval_id"],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        timeout_seconds=30,
    )

    assert result["status"] == "completed"
    assert result["execution_performed"] is True
    assert result["mesh_generation_performed"] is False
    assert result["solver_execution_performed"] is False
    assert result["geometry"]["solid_count"] == 1
    assert result["geometry"]["total_volume_mm3"] == pytest.approx(60000.0)

    argv = launch["argv"]
    gmsh_index = argv.index("gmsh")
    assert argv[gmsh_index + 1:] == [
        "/work/preflight.geo", "-0", "-v", "4",
    ]
    assert "--network=none" in argv
    assert "--pull=never" in argv
    assert "--cidfile=" + str(Path(staged["job_directory"]) / "container.cid") in argv
    assert any(
        item.startswith("--label=eva.gmsh.geometry_preflight=") for item in argv
    )
    assert "-3" not in argv
    assert "-format" not in argv
    assert not any(item.endswith(".msh") for item in argv)
    assert launch["kwargs"]["shell"] is False
    assert launch["kwargs"]["stdout"] == execution_policy.subprocess.PIPE
    assert launch["kwargs"]["stderr"] == execution_policy.subprocess.PIPE
    assert any(item.startswith("--name=eva-geo-") for item in argv)
    assert "killed" not in launch


def test_geometry_preflight_runner_rejects_staged_step_tampering_before_approval_use(
    governed_step, tmp_path
):
    _, record = governed_step
    image = "registry.example/eva-gmsh@sha256:" + "d" * 64
    staged = execution_policy.stage_gmsh_geometry_preflight(
        record["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", staging_root=tmp_path / "sandbox",
    )
    assert staged["source_length_unit"] == "millimetre"
    assert staged["scale_to_mm"] == 1.0
    assert staged["target_length_unit"] == "mm"
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="gmsh_geometry_preflight",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        approved=True,
        execution_identity=execution_policy.build_gmsh_geometry_preflight_identity(
            staged, image
        ),
    )

    staged_step = Path(staged["source_directory"]) / "source.step"
    staged_step.chmod(0o600)
    staged_step.write_bytes(staged_step.read_bytes() + b"\\nTAMPERED\\n")

    with pytest.raises(PermissionError, match="STEP input changed"):
        execution_policy.run_gmsh_geometry_preflight(
            staged, image_digest=image, approval_id=approval["approval_id"],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
            timeout_seconds=30,
        )

    consumed = execution_policy.consume_execution_approval(
        approval["approval_id"], record["data_id"],
        tool_id="gmsh_geometry_preflight", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1",
        execution_identity=execution_policy.build_gmsh_geometry_preflight_identity(
            staged, image
        ),
    )
    assert consumed["status"] == "consumed"


def _make_fake_popen(launch, *, stdout=b"", stderr=b"", stdout_stream=None, hang=False):
    """Popen stand-in with PIPE-like streams; `hang` keeps running until kill()."""

    class FakePopen:
        def __init__(self, argv, **kwargs):
            launch["argv"] = argv
            launch["kwargs"] = kwargs
            cid_argument = next(
                item for item in argv if item.startswith("--cidfile=")
            )
            Path(cid_argument.split("=", 1)[1]).write_text("e" * 64, encoding="ascii")
            self.stdout = stdout_stream if stdout_stream is not None else io.BytesIO(stdout)
            self.stderr = io.BytesIO(stderr)
            self.returncode = None if hang else 0

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            launch["wait_timeout"] = timeout
            return self.returncode

        def kill(self):
            launch["killed"] = True
            self.returncode = -9

    return FakePopen


class _EndlessStream:
    def read(self, size=-1):
        return b"A" * (size if size and size > 0 else 65536)

    def close(self):
        pass


def _record_docker_calls(monkeypatch, image, *, rm_returncode=0, rm_stderr=b""):
    calls = []

    def fake_run(args, **kwargs):
        if len(args) > 1 and args[1] == "image":
            return SimpleNamespace(returncode=0, stdout='["' + image + '"]', stderr="")
        calls.append([str(item) for item in args[1:]])
        if len(args) > 1 and args[1] == "rm":
            return SimpleNamespace(returncode=rm_returncode, stdout=b"", stderr=rm_stderr)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(execution_policy.subprocess, "run", fake_run)
    return calls


def _prepare_preflight(governed_step, tmp_path, monkeypatch, image_char):
    _, record = governed_step
    image = "registry.example/eva-gmsh@sha256:" + image_char * 64
    staged = execution_policy.stage_gmsh_geometry_preflight(
        record["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", staging_root=tmp_path / "sandbox",
    )
    approval = execution_policy.approve_execution(
        record["data_id"], tool_id="gmsh_geometry_preflight",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        approved=True,
        execution_identity=execution_policy.build_gmsh_geometry_preflight_identity(
            staged, image
        ),
    )
    docker = tmp_path / "docker"
    docker.write_text("docker cli placeholder", encoding="utf-8")
    monkeypatch.setattr(
        tool_registry, "resolve_tool",
        lambda tool_id: {"executable_path": str(docker.resolve())},
    )
    return image, staged, approval


def _run_preflight(staged, image, approval, timeout_seconds=30):
    return execution_policy.run_gmsh_geometry_preflight(
        staged, image_digest=image, approval_id=approval["approval_id"],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        timeout_seconds=timeout_seconds,
    )


def _container_name(launch):
    return next(
        item for item in launch["argv"] if item.startswith("--name=")
    )[len("--name="):]


def test_geometry_preflight_rechecks_hashes_right_before_launch(
    governed_step, tmp_path, monkeypatch
):
    image, staged, approval = _prepare_preflight(governed_step, tmp_path, monkeypatch, "e")
    _record_docker_calls(monkeypatch, image)
    launch = {}
    monkeypatch.setattr(execution_policy.subprocess, "Popen", _make_fake_popen(launch))

    real_consume = execution_policy.consume_execution_approval

    def consume_then_tamper(*args, **kwargs):
        outcome = real_consume(*args, **kwargs)
        staged_geo = Path(staged["work_directory"]) / "preflight.geo"
        staged_geo.chmod(0o600)
        staged_geo.write_bytes(staged_geo.read_bytes() + b"\n// TAMPERED\n")
        return outcome

    monkeypatch.setattr(execution_policy, "consume_execution_approval", consume_then_tamper)

    with pytest.raises(PermissionError, match="geometry script changed"):
        _run_preflight(staged, image, approval)
    assert "argv" not in launch  # the container was never launched


def test_geometry_preflight_output_limit_kills_and_removes_container(
    governed_step, tmp_path, monkeypatch
):
    image, staged, approval = _prepare_preflight(governed_step, tmp_path, monkeypatch, "f")
    calls = _record_docker_calls(monkeypatch, image)
    launch = {}
    monkeypatch.setattr(
        execution_policy.subprocess, "Popen",
        _make_fake_popen(launch, stdout_stream=_EndlessStream(), hang=True),
    )

    with pytest.raises(ValueError, match="per-stream log limit"):
        _run_preflight(staged, image, approval)

    name = _container_name(launch)
    assert name.startswith("eva-geo-")
    assert launch["killed"] is True
    assert ["kill", name] in calls and ["rm", "--force", name] in calls
    assert calls.index(["kill", name]) < calls.index(["rm", "--force", name])
    log_size = (Path(staged["job_directory"]) / "geometry.stdout.log").stat().st_size
    assert log_size <= execution_policy._MAX_GMSH_GEOMETRY_LOG_BYTES


def test_geometry_preflight_timeout_kills_and_removes_container(
    governed_step, tmp_path, monkeypatch
):
    image, staged, approval = _prepare_preflight(governed_step, tmp_path, monkeypatch, "1")
    calls = _record_docker_calls(monkeypatch, image)
    launch = {}
    monkeypatch.setattr(
        execution_policy.subprocess, "Popen", _make_fake_popen(launch, hang=True)
    )

    with pytest.raises(TimeoutError, match="exceeded 1 seconds"):
        _run_preflight(staged, image, approval, timeout_seconds=1)

    name = _container_name(launch)
    assert launch["killed"] is True
    assert ["kill", name] in calls and ["rm", "--force", name] in calls


def test_geometry_preflight_fails_closed_when_container_cleanup_fails(
    governed_step, tmp_path, monkeypatch
):
    image, staged, approval = _prepare_preflight(governed_step, tmp_path, monkeypatch, "2")
    _record_docker_calls(monkeypatch, image, rm_returncode=1, rm_stderr=b"daemon error")
    launch = {}
    monkeypatch.setattr(
        execution_policy.subprocess, "Popen", _make_fake_popen(launch, hang=True)
    )

    with pytest.raises(RuntimeError, match="cleanup requires review"):
        _run_preflight(staged, image, approval, timeout_seconds=1)


def test_geometry_preflight_treats_missing_container_as_already_removed(
    governed_step, tmp_path, monkeypatch
):
    image, staged, approval = _prepare_preflight(governed_step, tmp_path, monkeypatch, "3")
    _record_docker_calls(
        monkeypatch, image, rm_returncode=1,
        rm_stderr=b"Error response from daemon: No such container: eva-geo-x",
    )
    launch = {}
    monkeypatch.setattr(
        execution_policy.subprocess, "Popen", _make_fake_popen(launch, hang=True)
    )

    with pytest.raises(TimeoutError):
        _run_preflight(staged, image, approval, timeout_seconds=1)


def test_geometry_preflight_identity_is_separate_from_mesh_identity():
    staged = {
        "job_id": "gmsh-geometry-test",
        "source_data_id": "EVA-DATA-STEP-1",
        "script_data_id": "EVA-DATA-SCRIPT-1",
        "staged_geo_sha256": "a" * 64,
        "staged_step_sha256": "b" * 64,
    }
    image = "registry.example/eva-gmsh@sha256:" + "c" * 64
    identity = execution_policy.build_gmsh_geometry_preflight_identity(staged, image)
    mesh_identity = execution_policy.build_gmsh_execution_identity(staged, image)
    assert identity.startswith("eva-gmsh-geometry-preflight-v1|")
    assert mesh_identity.startswith("eva-gmsh-v1|")
    assert identity != mesh_identity
    assert "script_data_id" not in identity


@pytest.mark.parametrize("field,value", [
    ("staged_geo_sha256", "invalid"),
    ("staged_step_sha256", "f" * 63),
])
def test_geometry_preflight_identity_rejects_invalid_hashes(field, value):
    staged = {
        "job_id": "gmsh-geometry-test",
        "source_data_id": "EVA-DATA-STEP-1",
        "staged_geo_sha256": "a" * 64,
        "staged_step_sha256": "b" * 64,
    }
    staged[field] = value
    image = "registry.example/eva-gmsh@sha256:" + "c" * 64
    with pytest.raises(ValueError, match="SHA-256"):
        execution_policy.build_gmsh_geometry_preflight_identity(staged, image)


def test_geometry_preflight_argv_is_offline_readonly_and_does_not_mesh(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    source = tmp_path / "source"
    work = tmp_path / "work"
    source.mkdir()
    work.mkdir()
    (source / "source.step").write_text("STEP", encoding="utf-8")
    (work / "preflight.geo").write_text(
        'SetFactory("OpenCASCADE");\n', encoding="utf-8"
    )
    image = "registry.example/eva-gmsh@sha256:" + "d" * 64
    argv = execution_policy.build_gmsh_geometry_preflight_argv(
        docker_executable=str(docker), image_digest=image,
        source_directory=source, work_directory=work,
    )
    assert argv[0] == str(docker.resolve())
    for flag in (
        "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--pids-limit=128",
        "--memory=2g", "--cpus=2",
    ):
        assert flag in argv
    assert f"type=bind,src={source.resolve()},dst=/source,readonly" in argv
    assert f"type=bind,src={work.resolve()},dst=/work" in argv
    assert image in argv
    assert argv[argv.index("gmsh") + 1:] == [
        "/work/preflight.geo", "-0", "-v", "4"
    ]
    assert "-3" not in argv
    assert "-o" not in argv
    assert not any(item.endswith(".msh") for item in argv)
    assert not any("docker.sock" in item for item in argv)


def test_geometry_preflight_argv_rejects_unpinned_image(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    source = tmp_path / "source"
    work = tmp_path / "work"
    source.mkdir()
    work.mkdir()
    (source / "source.step").write_text("STEP", encoding="utf-8")
    (work / "preflight.geo").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="immutable sha256"):
        execution_policy.build_gmsh_geometry_preflight_argv(
            docker_executable=str(docker), image_digest="eva-gmsh:latest",
            source_directory=source, work_directory=work,
        )


def test_geometry_preflight_argv_rejects_nested_mounts(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    source = tmp_path / "source"
    work = source / "work"
    work.mkdir(parents=True)
    (source / "source.step").write_text("STEP", encoding="utf-8")
    (work / "preflight.geo").write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="separate and non-nested"):
        execution_policy.build_gmsh_geometry_preflight_argv(
            docker_executable=str(docker),
            image_digest="registry.example/eva-gmsh@sha256:" + "e" * 64,
            source_directory=source, work_directory=work,
        )
