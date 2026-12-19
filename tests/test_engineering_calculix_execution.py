import hashlib
import os
import shutil
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.data_governance import get_record, list_reconciliation_events, register_import
from src.engineering import calculix_execution, execution_adapters, execution_policy, tool_registry


_IMAGE = "registry.example/eva-calculix@sha256:" + "a" * 64


def _deck_text():
    return (
        "*HEADING\nEVA CalculiX fixture\n"
        "*NODE\n"
        "1, 0, 0, 0\n2, 10, 0, 0\n3, 0, 10, 0\n4, 0, 0, 10\n"
        "*NSET, NSET=NALL\n1, 2, 3, 4\n"
        "*ELEMENT, TYPE=C3D4, ELSET=EALL\n1, 1, 2, 3, 4\n"
        "*MATERIAL, NAME=EVA_MATERIAL\n*ELASTIC\n210000, 0.3\n"
        "*SOLID SECTION, ELSET=EALL, MATERIAL=EVA_MATERIAL\n"
        "*STEP\n*STATIC\n*BOUNDARY\n1, 1, 3, 0\n2, 2, 3, 0\n3, 3, 3, 0\n"
        "*CLOAD\n2, 1, 100\n"
        "*NODE PRINT, NSET=NALL\nU,RF\n*EL PRINT, ELSET=EALL\nS,E\n"
        "*NODE FILE\nU\n*EL FILE\nS,E\n*END STEP\n"
    )


@pytest.fixture
def governed_deck(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_SANDBOX_DIR", str(tmp_path / "sandbox"))
    path = tmp_path / "bracket.inp"
    path.write_text(_deck_text(), encoding="utf-8")
    record = register_import(
        path, source="engineering_generated:calculix_deck", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", classification="confidential",
    )
    from src.data_governance import set_permissions
    record = set_permissions(
        record["data_id"],
        permissions={"read": ["owner-1"], "write": ["owner-1"],
                     "execute": ["owner-1"], "delete": []},
        actor_id="owner-1",
    )
    return path, record


def _stage(governed_deck):
    _, record = governed_deck
    return calculix_execution.stage_calculix_job(
        record["data_id"], owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
    )


def _approve(governed_deck, staged, image=_IMAGE):
    _, record = governed_deck
    identity = calculix_execution.build_calculix_execution_identity(staged, image)
    return execution_policy.approve_execution(
        record["data_id"], tool_id="calculix", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", approved=True,
        execution_identity=identity,
    )


def _install_fake_docker(tmp_path, monkeypatch, image=_IMAGE):
    docker = tmp_path / "docker"
    docker.write_text("docker cli placeholder", encoding="utf-8")
    monkeypatch.setattr(
        tool_registry, "resolve_tool",
        lambda tool_id, **kwargs: {"tool_id": tool_id, "executable_path": str(docker.resolve())},
    )
    monkeypatch.setattr(
        calculix_execution.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=(image if args[0][-1] == "{{.Id}}" else json.dumps([image])),
            stderr="",
        ),
    )
    return docker


def _write_valid_outputs(output_dir):
    (output_dir / "model.dat").write_text(
        "EVA CalculiX analysis results\n"
        "forces (fx,fy,fz) for set NALL and time  0.1000000E+01\n"
        "\n"
        "         1  1.000000E+02  0.000000E+00  0.000000E+00\n"
        "         2 -1.000000E+02  0.000000E+00  0.000000E+00\n\n", encoding="utf-8"
    )
    (output_dir / "model.frd").write_text(
        "    1C\n -4  DISP        4    1\n"
        " -5  D1          1    2    1    0\n"
        " -5  D2          1    2    2    0\n"
        " -5  D3          1    2    3    0\n"
        " -5  ALL         1    2    0    0    1ALL\n"
        + "".join(
            f" -1{node_id:10d}" + "".join(f"{value:12.5E}" for value in vector) + "\n"
            for node_id, vector in ((1, (0.0, 0.0, 0.0, 0.0)), (2, (0.1, 0.2, 0.0, 0.2236)))
        )
        + " -3\n"
        + " -4  STRESS      6    1\n"
        + " -5  SXX         1    4    1    1\n"
        + " -5  SYY         1    4    2    2\n"
        + " -5  SZZ         1    4    3    3\n"
        + " -5  SXY         1    4    1    2\n"
        + " -5  SYZ         1    4    2    3\n"
        + " -5  SZX         1    4    3    1\n"
        + "".join(
            f" -1{node_id:10d}" + "".join(f"{value:12.5E}" for value in tensor) + "\n"
            for node_id, tensor in ((1, (10.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
                                    (2, (0.0, 0.0, 0.0, 0.0, 0.0, 5.0)))
        )
        + " -3\n9999\n", encoding="ascii"
    )
    (output_dir / "model.sta").write_text("STEP INC ATTEMPT COMPLETED\n", encoding="ascii")


def test_calculix_stage_preserves_governed_deck_hash_and_scope(governed_deck):
    path, record = governed_deck
    staged = _stage(governed_deck)
    staged_path = Path(staged["input_directory"]) / "model.inp"
    assert staged["status"] == "staged_not_executed"
    assert staged["deck_data_id"] == record["data_id"]
    assert staged["deck_sha256"] == record["sha256"]
    assert hashlib.sha256(staged_path.read_bytes()).hexdigest() == record["sha256"]
    assert staged_path.stat().st_mode & 0o777 == 0o400
    assert calculix_execution.load_staged_calculix_job(
        staged["job_id"], deck_data_id=record["data_id"],
        owner_id="owner-1", workspace_id="cad",
    ) == staged
    assert path.read_bytes() == staged_path.read_bytes()


def test_calculix_stage_rejects_wrong_owner_and_tampered_governed_deck(governed_deck):
    path, record = governed_deck
    with pytest.raises(PermissionError, match="authenticated data owner"):
        calculix_execution.stage_calculix_job(
            record["data_id"], owner_id="owner-1", workspace_id="cad", actor_id="operator",
        )
    path.write_text(_deck_text() + "** tampered\n", encoding="utf-8")
    with pytest.raises(PermissionError, match="SHA-256 changed"):
        calculix_execution.stage_calculix_job(
            record["data_id"], owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        )


def test_calculix_identity_is_bound_to_job_deck_and_pinned_image(governed_deck):
    staged = _stage(governed_deck)
    identity = calculix_execution.build_calculix_execution_identity(staged, _IMAGE)
    assert identity.startswith("eva-calculix-v1:")
    assert identity != calculix_execution.build_calculix_execution_identity(
        staged, "registry.example/eva-calculix@sha256:" + "b" * 64
    )
    with pytest.raises(ValueError, match="immutable sha256"):
        calculix_execution.build_calculix_execution_identity(staged, "latest")


def test_calculix_execution_identity_binds_every_approved_scope_field(governed_deck):
    staged = _stage(governed_deck)
    baseline = calculix_execution.build_calculix_execution_identity(staged, _IMAGE)
    for field, replacement in (
        ("job_id", "calculix-" + "2" * 32),
        ("deck_data_id", "different-data-id"),
        ("deck_sha256", "b" * 64),
        ("owner_id", "different-owner"),
        ("workspace_id", "different-workspace"),
    ):
        altered = dict(staged)
        altered[field] = replacement
        assert calculix_execution.build_calculix_execution_identity(
            altered, _IMAGE
        ) != baseline, field


def test_calculix_docker_argv_is_offline_hardened_and_shell_free(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    argv = calculix_execution.build_calculix_sandbox_argv(
        docker_executable=str(docker), image_digest=_IMAGE,
        output_directory=output, job_id="calculix-" + "1" * 32,
    )
    assert argv[0] == str(docker.resolve())
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert "--pids-limit=128" in argv
    assert "--memory=4g" in argv
    assert "--cpus=2" in argv
    assert "--pull=never" in argv
    assert "--user=1000:1000" in argv
    assert "--workdir=/output" in argv
    assert argv[-3:] == ["ccx", "-i", "model"]
    assert not any("docker.sock" in arg for arg in argv)


@pytest.mark.parametrize("image", [
    "registry.example/eva-calculix:latest",
    "registry.example/eva-calculix",
    "registry.example/eva-calculix@sha256:short",
    "sha256:" + "a" * 63,
])
def test_calculix_sandbox_rejects_mutable_or_invalid_image(tmp_path, image):
    docker = tmp_path / "docker"
    docker.write_text("stub", encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    with pytest.raises(ValueError, match="immutable sha256"):
        calculix_execution.build_calculix_sandbox_argv(
            docker_executable=str(docker), image_digest=image,
            output_directory=output, job_id="calculix-" + "1" * 32,
        )


def test_calculix_execution_consumes_approval_and_registers_validated_outputs(
    governed_deck, tmp_path, monkeypatch
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    docker = _install_fake_docker(tmp_path, monkeypatch)
    launch = {}

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            launch["argv"] = argv
            launch["kwargs"] = kwargs
            self.stdout = io.BytesIO(b"CalculiX solver output\nJob finished\n")
            cid_file = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--cidfile=")))
            cid_file.write_text("e" * 64, encoding="ascii")

        def wait(self, timeout):
            _write_valid_outputs(Path(staged["output_directory"]))
            return 0

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", FakeProcess)
    result = calculix_execution.run_calculix_job(
        staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
        deck_data_id=record["data_id"], owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
    )
    assert result["status"] == "completed"
    assert result["solver_execution_performed"] is True
    assert result["machine_started"] is False
    assert result["outputs"]["status"] == "validated"
    assert {Path(a["name"]).suffix for a in result["outputs"]["artifacts"]} == {
        ".dat", ".frd", ".sta", ".log",
    }
    assert result["outputs"]["completion_marker"] == "Job finished"
    assert Path(staged["output_directory"]).stat().st_mode & 0o777 == 0o700
    assert all(get_record(a["data_id"])["sha256"] == a["sha256"]
               for a in result["outputs"]["artifacts"])
    assert all(get_record(a["data_id"])["classification"] == record["classification"]
               for a in result["outputs"]["artifacts"])
    assert launch["kwargs"]["shell"] is False
    assert "--network=none" in launch["argv"]
    assert "--pull=never" in launch["argv"]
    assert "--cidfile=" + str(Path(staged["job_directory"]) / "container.cid") in launch["argv"]
    with pytest.raises(PermissionError, match="already consumed"):
        execution_policy.consume_execution_approval(
            approval["approval_id"], record["data_id"], tool_id="calculix",
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
            execution_identity=calculix_execution.build_calculix_execution_identity(staged, _IMAGE),
        )
    assert docker.is_file()


def test_calculix_wrong_local_image_identity_does_not_consume_approval(
    governed_deck, tmp_path, monkeypatch
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    docker = tmp_path / "docker"
    docker.write_text("placeholder", encoding="utf-8")
    monkeypatch.setattr(
        tool_registry, "resolve_tool",
        lambda tool_id, **kwargs: {"tool_id": tool_id, "executable_path": str(docker.resolve())},
    )
    monkeypatch.setattr(
        calculix_execution.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="[]", stderr=""),
    )
    with pytest.raises(PermissionError, match="RepoDigest differs"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )
    consumed = execution_policy.consume_execution_approval(
        approval["approval_id"], record["data_id"], tool_id="calculix",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        execution_identity=calculix_execution.build_calculix_execution_identity(staged, _IMAGE),
    )
    assert consumed["status"] == "consumed"


def test_calculix_deck_sha_tampering_does_not_consume_solver_approval(
    governed_deck, tmp_path, monkeypatch
):
    path, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    original_deck = path.read_bytes()
    path.write_text(path.read_text(encoding="utf-8") + "** tampered after approval\\n", encoding="utf-8")

    with pytest.raises(PermissionError, match="SHA-256 changed"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )

    # Restore the governed bytes so the policy-level token check can validate scope.
    # This proves the failed preflight left the approval unused.
    path.write_bytes(original_deck)
    # The failed preflight must not consume the one-use solver approval.
    consumed = execution_policy.consume_execution_approval(
        approval["approval_id"], record["data_id"], tool_id="calculix",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        execution_identity=calculix_execution.build_calculix_execution_identity(staged, _IMAGE),
    )
    assert consumed["status"] == "consumed"


def test_calculix_timeout_kills_container_and_preserves_failure_state(
    governed_deck, tmp_path, monkeypatch
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    docker = _install_fake_docker(tmp_path, monkeypatch)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps([_IMAGE]), stderr="")

    monkeypatch.setattr(calculix_execution.subprocess, "run", fake_run)

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = io.BytesIO(b"")
            cid = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--cidfile=")))
            cid.write_text("f" * 64, encoding="ascii")
            self.wait_calls = 0

        def wait(self, timeout):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise subprocess.TimeoutExpired("docker", timeout)
            return -9

        def kill(self):
            pass

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", FakeProcess)
    with pytest.raises(TimeoutError, match="exceeded"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=1,
        )
    assert len(calls) == 2
    assert calls[-1][1:3] == ["rm", "--force"]
    assert Path(staged["output_directory"]).stat().st_mode & 0o777 == 0o700
    assert docker.is_file()


def test_calculix_output_validator_parses_nodal_displacement_summary(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()

    result = calculix_execution._validate_calculix_outputs(output, digest)

    displacement = result["result_summary"]["displacement"]
    assert displacement["status"] == "parsed"
    assert displacement["node_count"] == 2
    assert displacement["maximum_displacement_node_id"] == 2
    assert displacement["maximum_displacement_magnitude"] == pytest.approx(0.2236068)
    assert result["result_summary"]["engineering_result_validation"] == "screening_not_certified"


def test_calculix_output_validator_parses_nodal_von_mises_stress(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()

    result = calculix_execution._validate_calculix_outputs(output, digest)
    stress = result["result_summary"]["stress"]

    assert stress["status"] == "parsed"
    assert stress["node_count"] == 2
    assert stress["maximum_von_mises_node_id"] == 1
    assert stress["maximum_von_mises_stress"] == pytest.approx(10.0)
    assert stress["stress_basis"] == "averaged_nodal"

    validation = result["result_summary"]["stress_validation"]
    assert validation["status"] == "validated_screening"
    assert validation["maximum_von_mises_stress"] == pytest.approx(10.0)
    assert validation["recomputed_von_mises_stress"] == pytest.approx(10.0)
    assert validation["assessment"] == "no_allowable_stress_provided"
    assert validation["engineering_result_validation"] == "screening_not_certified"
    assert validation["engineering_approval"] == "not_granted"
    assert result["result_summary"]["engineering_result_validation"] == "screening_not_certified"


def test_calculix_output_validator_rejects_unbalanced_force_resultant(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    (output / "model.dat").write_text(
        "forces (fx,fy,fz) for set NALL and time  0.1000000E+01\n"
        "         1  1.000000E+02  0.000000E+00  0.000000E+00\n"
        "         2 -9.000000E+01  0.000000E+00  0.000000E+00\n\n",
        encoding="ascii",
    )
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()
    with pytest.raises(ValueError, match="global equilibrium tolerance"):
        calculix_execution._validate_calculix_outputs(output, digest)


def test_calculix_output_validator_requires_rf_output(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    (output / "model.dat").write_text("EVA CalculiX analysis results\\n", encoding="ascii")
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()
    with pytest.raises(ValueError, match="missing nodal RF output"):
        calculix_execution._validate_calculix_outputs(output, digest)


def test_calculix_output_validator_rejects_frd_without_complete_stress_block(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    frd = output / "model.frd"
    content = frd.read_text(encoding="ascii")
    content = content[:content.index(" -4  STRESS")]
    frd.write_text(content + "9999\n", encoding="ascii")
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()

    with pytest.raises(ValueError, match="missing a complete nodal STRESS block"):
        calculix_execution._validate_calculix_outputs(output, digest)


def test_calculix_output_validator_rejects_frd_without_nodal_displacement_block(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    (output / "model.frd").write_text("    1C\n9999\n", encoding="ascii")
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()

    with pytest.raises(ValueError, match="missing a complete nodal DISP block"):
        calculix_execution._validate_calculix_outputs(output, digest)


def test_calculix_output_validator_rejects_missing_or_unexpected_files(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    digest = hashlib.sha256((output / "model.inp").read_bytes()).hexdigest()
    assert calculix_execution._validate_calculix_outputs(output, digest)["status"] == "validated"
    (output / "unexpected.txt").write_text("unexpected", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected output"):
        calculix_execution._validate_calculix_outputs(output, digest)


def test_calculix_output_validator_ignores_empty_optional_sidecars_only(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    (output / "model.12d").write_bytes(b"")
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()
    result = calculix_execution._validate_calculix_outputs(output, digest)
    assert result["status"] == "validated"
    assert "model.12d" not in {item["name"] for item in result["artifacts"]}

    (output / "model.dat").write_bytes(b"")
    with pytest.raises(ValueError, match="output is empty"):
        calculix_execution._validate_calculix_outputs(output, digest)


def test_calculix_output_validator_accepts_only_validated_spooles_sidecar(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    sidecar = output / "spooles.out"
    sidecar.write_text("SPOOLES solver completed\\n", encoding="utf-8")
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()
    result = calculix_execution._validate_calculix_outputs(output, digest)
    assert "spooles.out" in {item["name"] for item in result["artifacts"]}

    sidecar.write_text("FATAL solver error\\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SPOOLES log contains a fatal solver error"):
        calculix_execution._validate_calculix_outputs(output, digest)

    sidecar.unlink()
    (output / "untrusted.out").write_text("unexpected", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected output"):
        calculix_execution._validate_calculix_outputs(output, digest)


def test_calculix_output_validator_rejects_changed_input_and_missing_completion(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text("changed", encoding="utf-8")
    with pytest.raises(PermissionError, match="modified"):
        calculix_execution._validate_calculix_outputs(output, "0" * 64)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    (output / "model.dat").write_text("*ERROR solver failed", encoding="utf-8")
    with pytest.raises(ValueError, match="fatal solver error"):
        calculix_execution._validate_calculix_outputs(output, hashlib.sha256(_deck_text().encode()).hexdigest())


def test_calculix_outputs_reject_non_finite_solver_values_even_after_job_finished(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    (output / "model.inp").write_text(_deck_text(), encoding="utf-8")
    with (output / "model.frd").open("a", encoding="ascii") as handle:
        handle.write("NaN\\n")
    digest = hashlib.sha256(_deck_text().encode()).hexdigest()
    with pytest.raises(ValueError, match="non-finite numerical values"):
        calculix_execution._validate_calculix_outputs(output, digest)


def test_calculix_solver_log_requires_completion_and_finite_output(tmp_path):
    log = tmp_path / "solver.log"
    log.write_text(chr(10).join(["Job finished", "NaN", ""]), encoding="utf-8")
    with pytest.raises(ValueError, match="non-finite numerical values"):
        calculix_execution._validate_calculix_solver_log(log)
    log.write_text("Solver terminated without completion\\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Job finished marker"):
        calculix_execution._validate_calculix_solver_log(log)


def test_calculix_solver_log_reports_warnings_without_claiming_convergence(tmp_path):
    log = tmp_path / "solver.log"
    log.write_text("CalculiX warning: reduced time increment\\nJob finished\\n", encoding="utf-8")
    result = calculix_execution._validate_calculix_solver_log(log, return_code=0)
    assert result["solver_status"] == "completed_with_warnings"
    assert result["warning_count"] == 1
    assert result["convergence_claim"] == "not_established_by_stdout"


@pytest.mark.parametrize("message", [
    "THE ANALYSIS HAS NOT BEEN COMPLETED",
    "Too many increments",
    "No convergence",
    "Failed to converge",
])
def test_calculix_solver_log_rejects_incomplete_analysis_markers(tmp_path, message):
    log = tmp_path / "solver.log"
    log.write_text(message + "\\nJob finished\\n", encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete or unconverged"):
        calculix_execution._validate_calculix_solver_log(log)


def test_calculix_solver_log_rejects_nonzero_process_return_code(tmp_path):
    log = tmp_path / "solver.log"
    log.write_text("Job finished\\n", encoding="utf-8")
    with pytest.raises(ValueError, match="did not exit successfully"):
        calculix_execution._validate_calculix_solver_log(log, return_code=1)


def test_calculix_workflow_adapter_is_executable_but_never_machine_start():
    for job_type in ("fea_solve", "analysis"):
        adapter = execution_adapters.resolve_execution_adapter("calculix", job_type)
        assert adapter["handler_status"] == "implemented"
        assert adapter["handler_route"] == "/engineering/fea/calculix/execute"
        assert adapter["approval_model"] == "one_use_artifact_hash_and_pinned_image_identity"
        assert adapter["launch_allowed"] is False
        assert adapter["machine_start_allowed"] is False
        assert adapter["runtime_tools"] == ["docker"]
        assert adapter["runtime_tool_id"] == "docker"



@pytest.mark.skipif(
    not os.getenv("EVA_CALCULIX_E2E_IMAGE"),
    reason="real Docker E2E image is built only by the dedicated GitHub Actions job",
)
def test_real_calculix_docker_execution_end_to_end(governed_deck):
    image_id = os.environ["EVA_CALCULIX_E2E_IMAGE"]
    assert calculix_execution.execution_policy._IMAGE_ID.fullmatch(image_id)
    docker_path = shutil.which("docker")
    assert docker_path, "Docker CLI must be available for the real CalculiX E2E test"
    docker_path = os.path.realpath(docker_path)

    tool_registry.list_tools()
    tool_registry.validate_tool_installation(
        "docker", executable_path=docker_path, actor_id="owner-1",
        version="GitHub Actions Docker Engine",
    )
    tool_registry.set_tool_enabled(
        "docker", enabled=True, actor_id="owner-1", approved=True,
    )

    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged, image=image_id)
    result = calculix_execution.run_calculix_job(
        staged, image_digest=image_id, approval_id=approval["approval_id"],
        deck_data_id=record["data_id"], owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1", timeout_seconds=180,
    )

    assert result["status"] == "completed"
    assert result["execution_performed"] is True
    assert result["solver_execution_performed"] is True
    assert result["machine_started"] is False
    assert result["return_code"] == 0
    assert result["outputs"]["completion_marker"] == "Job finished"
    assert {Path(item["name"]).suffix for item in result["outputs"]["artifacts"]} >= {
        ".dat", ".frd", ".sta", ".log",
    }
    assert all(item["classification"] == record["classification"]
               for item in result["outputs"]["artifacts"])
    assert all(get_record(item["data_id"])["sha256"] == item["sha256"]
               for item in result["outputs"]["artifacts"])

    cid_file = Path(staged["job_directory"]) / "container.cid"
    assert cid_file.is_file()
    container_id = cid_file.read_text(encoding="ascii").strip()
    inspect = subprocess.run(
        [docker_path, "inspect", container_id],
        shell=False, check=False, capture_output=True, text=True, timeout=15,
    )
    assert inspect.returncode != 0, "CalculiX container must be removed after execution"

def test_calculix_execution_api_requires_authentication(governed_deck):
    from fastapi import HTTPException
    from src.engineering import routes

    _, record = governed_deck
    request = routes.CalculixExecuteRequest(
        job_id="calculix-" + "1" * 32, deck_data_id=record["data_id"],
        workspace_id="cad", image_digest=_IMAGE, approval_id="EVA-EXEC-test",
        timeout_seconds=10,
    )
    with pytest.raises(HTTPException) as exc:
        routes.engineering_execute_calculix_job(request, user_id="anonymous")
    assert exc.value.status_code == 401



def test_generated_calculix_deck_requires_separate_one_use_execute_permission(
    governed_deck, tmp_path, monkeypatch
):
    from src.data_governance import set_permissions

    _, record = governed_deck
    set_permissions(
        record["data_id"],
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": [], "delete": []},
        actor_id="owner-1",
    )
    with pytest.raises(PermissionError, match="Execute permission"):
        _stage(governed_deck)

    approval = calculix_execution.approve_calculix_execution_permission(
        record["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", approved=True,
    )
    result = calculix_execution.grant_approved_calculix_execution_permission(
        approval["approval_id"], record["data_id"], owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1",
    )
    assert result["execute_permission_granted"] is True
    assert result["solver_execution_performed"] is False
    assert result["permissions"]["execute"] == ["owner-1"]
    assert result["permissions"]["read"] == ["owner-1"]
    assert result["permissions"]["write"] == ["owner-1"]
    staged = _stage(governed_deck)
    assert staged["status"] == "staged_not_executed"
    # Replay is rejected even if the post-grant ACL check detects the
    # already-present execute permission before the consumed-token lookup.
    with pytest.raises((PermissionError, ValueError), match="already consumed|already has execute permission"):
        calculix_execution.grant_approved_calculix_execution_permission(
            approval["approval_id"], record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )


def test_calculix_execute_permission_approval_rejects_deck_tampering(
    governed_deck,
):
    path, record = governed_deck
    from src.data_governance import set_permissions

    set_permissions(
        record["data_id"],
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": [], "delete": []},
        actor_id="owner-1",
    )
    approval = calculix_execution.approve_calculix_execution_permission(
        record["data_id"], owner_id="owner-1", workspace_id="cad",
        actor_id="owner-1", approved=True,
    )
    path.write_text(path.read_text(encoding="utf-8") + "** tampered\n", encoding="utf-8")
    with pytest.raises(PermissionError, match="SHA-256 changed"):
        calculix_execution.grant_approved_calculix_execution_permission(
            approval["approval_id"], record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )


def test_calculix_execute_permission_api_is_authenticated_and_does_not_run_solver(
    governed_deck,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.auth_dependency import get_user_id
    from src.data_governance import set_permissions
    from src.engineering.routes import router

    _, record = governed_deck
    set_permissions(
        record["data_id"],
        permissions={"read": ["owner-1"], "write": ["owner-1"], "execute": [], "delete": []},
        actor_id="owner-1",
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_user_id] = lambda: "owner-1"
    with TestClient(app) as client:
        approved = client.post("/engineering/fea/calculix/execute-permission/approve", json={
            "deck_data_id": record["data_id"], "workspace_id": "cad", "approved": True,
        })
        assert approved.status_code == 200, approved.text
        granted = client.post("/engineering/fea/calculix/execute-permission/grant", json={
            "deck_data_id": record["data_id"], "workspace_id": "cad",
            "approval_id": approved.json()["approval"]["approval_id"],
        })
        assert granted.status_code == 200, granted.text
        assert granted.json()["result"]["solver_execution_performed"] is False
        assert granted.json()["result"]["execute_permission_granted"] is True


def test_calculix_execute_permission_api_rejects_missing_authentication():
    from fastapi import FastAPI
    from src.engineering.routes import router
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.post("/engineering/fea/calculix/execute-permission/approve", json={
            "deck_data_id": "missing", "workspace_id": "cad", "approved": True,
        })
    assert response.status_code == 401



@pytest.mark.parametrize("tamper_kind", ["staged_input", "persisted_manifest"])
def test_calculix_staging_tampering_does_not_consume_solver_approval(
    governed_deck, tmp_path, monkeypatch, tamper_kind,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)

    if tamper_kind == "staged_input":
        target = Path(staged["input_directory"]) / "model.inp"
        expected_error = "Staged CalculiX input changed"
        original = target.read_bytes()
        target.chmod(0o600)
        target.write_bytes(original + b"** tampered\\n")
    else:
        target = Path(staged["job_directory"]) / "staged_job.json"
        expected_error = "manifest differs"
        original = target.read_bytes()
        target.chmod(0o600)
        persisted = json.loads(original.decode("utf-8"))
        persisted["status"] = "tampered"
        target.write_text(json.dumps(persisted, sort_keys=True), encoding="utf-8")

    with pytest.raises(PermissionError, match=expected_error):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )

    # Restore the exact staged artifact and prove preflight did not consume approval.
    target.write_bytes(original)
    target.chmod(0o400)
    consumed = execution_policy.consume_execution_approval(
        approval["approval_id"], record["data_id"], tool_id="calculix",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        execution_identity=calculix_execution.build_calculix_execution_identity(staged, _IMAGE),
    )
    assert consumed["status"] == "consumed"


@pytest.mark.parametrize("tamper_kind", ["staged_input_symlink", "output_directory_symlink"])
def test_calculix_staging_symlinks_are_rejected_without_consuming_solver_approval(
    governed_deck, tmp_path, tamper_kind,
):
    source_path, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    job_root = Path(staged["job_directory"])
    input_path = Path(staged["input_directory"]) / "model.inp"
    output_path = Path(staged["output_directory"])

    if tamper_kind == "staged_input_symlink":
        original = input_path.read_bytes()
        input_path.unlink()
        input_path.symlink_to(source_path)
        expected_error = "Staged CalculiX input changed"
    else:
        saved_output = job_root / "output_saved"
        output_path.rename(saved_output)
        alternate_output = tmp_path / "alternate-output"
        alternate_output.mkdir()
        output_path.symlink_to(alternate_output, target_is_directory=True)
        expected_error = "staging directories cannot be symlinks"

    try:
        with pytest.raises(PermissionError, match=expected_error):
            calculix_execution.run_calculix_job(
                staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
                deck_data_id=record["data_id"], owner_id="owner-1",
                workspace_id="cad", actor_id="owner-1",
            )
    finally:
        if tamper_kind == "staged_input_symlink":
            input_path.unlink()
            input_path.write_bytes(original)
            input_path.chmod(0o400)
        else:
            output_path.unlink()
            saved_output.rename(output_path)

    consumed = execution_policy.consume_execution_approval(
        approval["approval_id"], record["data_id"], tool_id="calculix",
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1",
        execution_identity=calculix_execution.build_calculix_execution_identity(staged, _IMAGE),
    )
    assert consumed["status"] == "consumed"


def test_calculix_result_tampering_during_governance_registration_is_rejected(
    governed_deck, tmp_path, monkeypatch,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    real_register_import = calculix_execution.register_import
    registered = []

    def register_then_tamper(path, **kwargs):
        imported = real_register_import(path, **kwargs)
        registered.append((Path(path), imported))
        Path(path).write_bytes(Path(path).read_bytes() + b"tampered-after-register")
        return imported

    monkeypatch.setattr(calculix_execution, "register_import", register_then_tamper)

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = io.BytesIO(b"CalculiX solver output\\nJob finished\\n")
            cid_file = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--cidfile=")))
            cid_file.write_text("d" * 64, encoding="ascii")

        def wait(self, timeout):
            _write_valid_outputs(Path(staged["output_directory"]))
            return 0

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", FakeProcess)
    with pytest.raises(PermissionError, match="changed during governance registration"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
        )
    assert registered
    artifact_path, imported = registered[0]
    assert hashlib.sha256(artifact_path.read_bytes()).hexdigest() != imported["sha256"]
    reconciliation = list_reconciliation_events(
        owner_id="owner-1", workspace_id="cad", data_id=imported["data_id"],
    )
    assert len(reconciliation) == 1
    assert reconciliation[0]["action"] == "calculix_partial_result_registration"
    assert reconciliation[0]["details"]["registered_data_ids"] == [imported["data_id"]]
    assert reconciliation[0]["details"]["recovery_required"] is True




def test_calculix_later_result_registration_failure_records_partial_artifacts(
    governed_deck, tmp_path, monkeypatch,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    real_register_import = calculix_execution.register_import
    registered = []
    calls = 0

    def fail_on_second_registration(path, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected later artifact registration failure")
        imported = real_register_import(path, **kwargs)
        registered.append(imported)
        return imported

    monkeypatch.setattr(calculix_execution, "register_import", fail_on_second_registration)

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = io.BytesIO(b"CalculiX solver output\\nJob finished\\n")
            cid_file = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--cidfile=")))
            cid_file.write_text("f" * 64, encoding="ascii")

        def wait(self, timeout):
            _write_valid_outputs(Path(staged["output_directory"]))
            return 0

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", FakeProcess)

    with pytest.raises(RuntimeError, match="injected later artifact registration failure"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
        )

    assert calls == 2
    assert len(registered) == 1
    reconciliation = list_reconciliation_events(
        owner_id="owner-1", workspace_id="cad", data_id=registered[0]["data_id"],
    )
    assert len(reconciliation) == 1
    assert reconciliation[0]["action"] == "calculix_partial_result_registration"
    assert reconciliation[0]["details"]["registered_data_ids"] == [registered[0]["data_id"]]
    assert reconciliation[0]["details"]["recovery_required"] is True

def test_calculix_log_overflow_kills_container_and_locks_output_directory(
    governed_deck, tmp_path, monkeypatch,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    docker = _install_fake_docker(tmp_path, monkeypatch)
    monkeypatch.setattr(calculix_execution, "_MAX_SOLVER_LOG_BYTES", 32)
    docker_calls = []

    def fake_run(argv, **kwargs):
        docker_calls.append(argv)
        if argv[1:3] == ["image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps([_IMAGE]), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(calculix_execution.subprocess, "run", fake_run)

    process_instances = []

    class NoisyProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = io.BytesIO(b"x" * 4096)
            cid_file = Path(next(
                arg.split("=", 1)[1] for arg in argv if arg.startswith("--cidfile=")
            ))
            cid_file.write_text("e" * 64, encoding="ascii")
            self.killed = False
            process_instances.append(self)

        def wait(self, timeout):
            return 0

        def kill(self):
            self.killed = True

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", NoisyProcess)

    with pytest.raises(ValueError, match="solver log exceeded the 10 MiB limit"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
        )

    log_path = Path(staged["job_directory"]) / "solver.log"
    assert log_path.stat().st_size <= 32
    assert len(process_instances) == 1 and process_instances[0].killed
    assert any(call[1:3] == ["rm", "--force"] for call in docker_calls)
    assert Path(staged["output_directory"]).stat().st_mode & 0o777 == 0o700


def test_calculix_solver_output_capture_failure_locks_output_directory(
    governed_deck, tmp_path, monkeypatch,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    docker_calls = []

    def fake_run(argv, **kwargs):
        docker_calls.append(argv)
        if argv[1:3] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps([_IMAGE]), stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(calculix_execution.subprocess, "run", fake_run)

    class BrokenStream:
        def read(self, size):
            raise OSError("simulated solver output read failure")

        def close(self):
            pass

    process_instances = []

    class BrokenCaptureProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = BrokenStream()
            self.killed = False
            process_instances.append(self)
            cid_file = Path(next(
                arg.split("=", 1)[1] for arg in argv if arg.startswith("--cidfile=")
            ))
            cid_file.write_text("f" * 64, encoding="ascii")

        def wait(self, timeout):
            return 0

        def kill(self):
            self.killed = True

    monkeypatch.setattr(
        calculix_execution.subprocess, "Popen", BrokenCaptureProcess,
    )

    with pytest.raises(RuntimeError, match="solver output capture failed"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
        )

    assert len(process_instances) == 1 and process_instances[0].killed
    assert any(call[1:3] == ["rm", "--force"] for call in docker_calls)
    assert Path(staged["output_directory"]).stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    ("container_id", "cleanup_outcome"),
    [
        ("invalid-container-id", "not_called"),
        ("a" * 64, "nonzero"),
        ("b" * 64, "timeout"),
    ],
)
def test_calculix_container_cleanup_failures_are_reported(
    tmp_path, monkeypatch, container_id, cleanup_outcome,
):
    docker = tmp_path / "docker"
    docker.write_text("docker stub", encoding="utf-8")
    cid_file = tmp_path / "container.cid"
    cid_file.write_text(container_id, encoding="ascii")
    cleanup_calls = []

    class FakeProcess:
        killed = False

        def kill(self):
            self.killed = True

        def wait(self, timeout):
            return -9

    process = FakeProcess()

    def fake_run(argv, **kwargs):
        cleanup_calls.append((argv, kwargs))
        if cleanup_outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(calculix_execution.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="container cleanup failed|invalid container ID"):
        calculix_execution._stop_calculix_container(
            process, docker, cid_file, "test cleanup",
        )

    assert process.killed
    if cleanup_outcome == "not_called":
        assert cleanup_calls == []
    else:
        assert len(cleanup_calls) == 1
        assert cleanup_calls[0][0][1:3] == ["rm", "--force"]


def test_calculix_stuck_stdout_capture_is_closed_and_joined_after_cleanup(
    governed_deck, tmp_path, monkeypatch,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    docker_calls = []

    def fake_run(argv, **kwargs):
        docker_calls.append(argv)
        if argv[1:3] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps([_IMAGE]), stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(calculix_execution.subprocess, "run", fake_run)

    class FakeStream:
        closed = False

        def read(self, size):
            raise AssertionError("The simulated stuck reader must not run")

        def close(self):
            self.closed = True

    stream = FakeStream()
    processes = []

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = stream
            self.killed = False
            self.wait_calls = 0
            processes.append(self)
            cid_file = Path(next(
                item.split("=", 1)[1] for item in argv if item.startswith("--cidfile=")
            ))
            cid_file.write_text("c" * 64, encoding="ascii")

        def wait(self, timeout):
            self.wait_calls += 1
            return 0

        def kill(self):
            self.killed = True

    class StuckThread:
        def __init__(self, target, daemon):
            self.alive = True
            self.join_calls = 0

        def start(self):
            pass

        def join(self, timeout):
            self.join_calls += 1
            if self.join_calls >= 2:
                self.alive = False

        def is_alive(self):
            return self.alive

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(calculix_execution.threading, "Thread", StuckThread)

    with pytest.raises(RuntimeError, match="solver log capture did not finish"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
        )

    assert len(processes) == 1 and processes[0].killed
    assert stream.closed
    assert any(call[1:3] == ["rm", "--force"] for call in docker_calls)
    assert Path(staged["output_directory"]).stat().st_mode & 0o777 == 0o700


def test_calculix_timeout_reports_container_cleanup_timeout_and_locks_output(
    governed_deck, tmp_path, monkeypatch,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    cleanup_calls = []

    def fake_run(argv, **kwargs):
        if argv[1:3] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps([_IMAGE]), stderr="",
            )
        cleanup_calls.append(argv)
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(calculix_execution.subprocess, "run", fake_run)
    processes = []

    class TimedOutProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = io.BytesIO(b"")
            self.wait_calls = 0
            self.killed = False
            processes.append(self)
            cid = Path(next(
                item.split("=", 1)[1] for item in argv if item.startswith("--cidfile=")
            ))
            cid.write_text("a" * 64, encoding="ascii")

        def wait(self, timeout):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise subprocess.TimeoutExpired("docker", timeout)
            return -9

        def kill(self):
            self.killed = True

    monkeypatch.setattr(
        calculix_execution.subprocess, "Popen", TimedOutProcess,
    )

    with pytest.raises(RuntimeError, match="container cleanup failed"):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=1,
        )

    assert len(processes) == 1 and processes[0].killed
    assert len(cleanup_calls) == 1
    assert cleanup_calls[0][1:3] == ["rm", "--force"]
    assert Path(staged["output_directory"]).stat().st_mode & 0o777 == 0o700



def test_calculix_timeout_rejects_stdout_reader_that_survives_cleanup(
    governed_deck, tmp_path, monkeypatch,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    docker_calls = []

    def fake_run(argv, **kwargs):
        docker_calls.append(argv)
        if argv[1:3] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps([_IMAGE]), stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(calculix_execution.subprocess, "run", fake_run)

    class FakeStream:
        closed = False

        def read(self, size):
            raise AssertionError("The simulated stuck reader must not run")

        def close(self):
            self.closed = True

    stream = FakeStream()
    processes = []

    class TimedOutProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = stream
            self.wait_calls = 0
            self.killed = False
            processes.append(self)
            cid_file = Path(next(
                item.split("=", 1)[1] for item in argv if item.startswith("--cidfile=")
            ))
            cid_file.write_text("d" * 64, encoding="ascii")

        def wait(self, timeout):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise subprocess.TimeoutExpired("docker", timeout)
            return -9

        def kill(self):
            self.killed = True

    class StuckThread:
        def __init__(self, target, daemon):
            self.alive = True
            self.join_calls = 0

        def start(self):
            pass

        def join(self, timeout):
            self.join_calls += 1

        def is_alive(self):
            return self.alive

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", TimedOutProcess)
    monkeypatch.setattr(calculix_execution.threading, "Thread", StuckThread)

    with pytest.raises(
        RuntimeError, match="solver log capture did not stop after timeout cleanup"
    ):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=1,
        )

    assert len(processes) == 1 and processes[0].killed
    assert stream.closed
    assert any(call[1:3] == ["rm", "--force"] for call in docker_calls)
    assert Path(staged["output_directory"]).stat().st_mode & 0o777 == 0o700

@pytest.mark.parametrize("audit_target", ["reconciliation", "governance"])
def test_calculix_audit_write_failure_is_reported_without_masking_registration_error(
    governed_deck, tmp_path, monkeypatch, audit_target,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    real_register_import = calculix_execution.register_import
    calls = 0

    def fail_on_second_registration(path, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("original artifact registration failure")
        return real_register_import(path, **kwargs)

    monkeypatch.setattr(calculix_execution, "register_import", fail_on_second_registration)

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            self.stdout = io.BytesIO(b"CalculiX solver output\\nJob finished\\n")
            cid_file = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--cidfile=")))
            cid_file.write_text("9" * 64, encoding="ascii")

        def wait(self, timeout):
            _write_valid_outputs(Path(staged["output_directory"]))
            return 0

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", FakeProcess)

    if audit_target == "reconciliation":
        def fail_reconciliation_audit(*args, **kwargs):
            raise OSError("injected reconciliation database failure")

        monkeypatch.setattr(
            calculix_execution, "record_reconciliation_event",
            fail_reconciliation_audit,
        )
    else:
        real_governance_audit = calculix_execution.record_governance_event

        def fail_failure_governance_audit(data_id, action, **kwargs):
            if action == "calculix_execution_failed":
                raise OSError("injected governance audit database failure")
            return real_governance_audit(data_id, action, **kwargs)

        monkeypatch.setattr(
            calculix_execution, "record_governance_event",
            fail_failure_governance_audit,
        )

    with pytest.raises(RuntimeError, match="original artifact registration failure") as caught:
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
        )

    assert calls == 2
    notes = getattr(caught.value, "__notes__", [])
    assert len(notes) == 1
    assert audit_target in notes[0] or (
        audit_target == "reconciliation" and "reconciliation audit failed" in notes[0]
    )
    assert "injected" in notes[0]


def test_calculix_started_audit_failure_is_recorded_as_execution_failure(
    governed_deck, tmp_path, monkeypatch,
):
    _, record = governed_deck
    staged = _stage(governed_deck)
    approval = _approve(governed_deck, staged)
    _install_fake_docker(tmp_path, monkeypatch)
    real_governance_audit = calculix_execution.record_governance_event
    audit_actions = []

    def fail_started_audit(data_id, action, **kwargs):
        audit_actions.append(action)
        if action == "calculix_execution_started":
            raise OSError("injected execution-start audit database failure")
        return real_governance_audit(data_id, action, **kwargs)

    monkeypatch.setattr(
        calculix_execution, "record_governance_event", fail_started_audit,
    )

    def unexpected_solver_start(*args, **kwargs):
        raise AssertionError("Solver must not start when the start audit fails")

    monkeypatch.setattr(
        calculix_execution.subprocess, "Popen", unexpected_solver_start,
    )

    with pytest.raises(
        OSError, match="injected execution-start audit database failure",
    ):
        calculix_execution.run_calculix_job(
            staged, image_digest=_IMAGE, approval_id=approval["approval_id"],
            deck_data_id=record["data_id"], owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1", timeout_seconds=30,
        )

    assert audit_actions == [
        "calculix_execution_started", "calculix_execution_failed",
    ]


def test_calculix_api_execute_consumes_approval_and_rejects_replay(
    governed_deck, tmp_path, monkeypatch,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.engineering import routes

    _, record = governed_deck
    _install_fake_docker(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_user_id] = lambda: "owner-1"
    client = TestClient(app)

    stage_response = client.post(
        "/engineering/fea/calculix/stage",
        json={"deck_data_id": record["data_id"], "workspace_id": "cad"},
    )
    assert stage_response.status_code == 200, stage_response.text
    staged = stage_response.json()["staged_job"]
    assert stage_response.json()["solver_execution_performed"] is False

    approval_response = client.post(
        "/engineering/fea/calculix/approve",
        json={
            "job_id": staged["job_id"],
            "deck_data_id": record["data_id"],
            "workspace_id": "cad",
            "image_digest": _IMAGE,
            "approved": True,
        },
    )
    assert approval_response.status_code == 200, approval_response.text
    approval = approval_response.json()["approval"]
    assert approval_response.json()["solver_execution_performed"] is False

    launches = []

    class FakeProcess:
        def __init__(self, argv, **kwargs):
            launches.append(argv)
            self.stdout = io.BytesIO(b"CalculiX solver output\\nJob finished\\n")
            cid_file = Path(next(
                arg.split("=", 1)[1] for arg in argv if arg.startswith("--cidfile=")
            ))
            cid_file.write_text("e" * 64, encoding="ascii")

        def wait(self, timeout):
            _write_valid_outputs(Path(staged["output_directory"]))
            return 0

    monkeypatch.setattr(calculix_execution.subprocess, "Popen", FakeProcess)

    execute_payload = {
        "job_id": staged["job_id"],
        "deck_data_id": record["data_id"],
        "workspace_id": "cad",
        "image_digest": _IMAGE,
        "approval_id": approval["approval_id"],
        "timeout_seconds": 30,
    }
    first = client.post("/engineering/fea/calculix/execute", json=execute_payload)
    assert first.status_code == 200, first.text
    assert first.json()["result"]["status"] == "completed"
    assert first.json()["result"]["solver_execution_performed"] is True
    assert first.json()["machine_started"] is False
    assert len(launches) == 1

    # The endpoint validates an empty output directory before consuming approval.
    # Reset only this isolated test job's outputs so replay reaches the one-use gate.
    shutil.rmtree(staged["output_directory"])
    Path(staged["output_directory"]).mkdir(mode=0o700)
    (Path(staged["job_directory"]) / "container.cid").unlink(missing_ok=True)

    replay = client.post("/engineering/fea/calculix/execute", json=execute_payload)
    assert replay.status_code == 403, replay.text
    assert len(launches) == 1


def _write_modal_outputs(output_dir):
    (output_dir / "model.dat").write_text(
        " CalculiX modal report\n"
        " E I G E N V A L U E O U T P U T\n"
        " header 1\nheader 2\nheader 3\nheader 4\nheader 5\n"
        " 1 1.0E+04 1.0E+02 1.5915E+01 0.0E+00\n"
        " 2 4.0E+04 2.0E+02 3.1831E+01 0.0E+00\n\n",
        encoding="ascii",
    )
    def block(scale):
        lines = [" -4  DISP        4    1", " -5  D1          1    2    1    0",
                 " -5  D2          1    2    2    0", " -5  D3          1    2    3    0"]
        for node_id in range(1, 5):
            lines.append(
                f" -1{node_id:10d}{0.0:12.5E}{scale * node_id:12.5E}{0.0:12.5E}"
            )
        lines.append(" -3")
        return "\n".join(lines) + "\n"
    (output_dir / "model.frd").write_text(
        "    1C\n" + block(0.01) + block(0.02) + "9999\n", encoding="ascii"
    )
    (output_dir / "model.eig").write_bytes(b"CalculiX binary eigenmode storage")


def test_calculix_modal_output_validator_parses_dat_frd_and_eig_without_sta(tmp_path):
    output = tmp_path / "modal-output"
    output.mkdir()
    deck_text = "*HEADING\nmodal fixture\n"
    (output / "model.inp").write_text(deck_text, encoding="ascii")
    digest = hashlib.sha256(deck_text.encode("ascii")).hexdigest()
    _write_modal_outputs(output)

    result = calculix_execution._validate_calculix_outputs(
        output, digest, analysis_type="modal_frequency", requested_modes=2,
    )
    summary = result["result_summary"]
    assert result["status"] == "validated"
    assert summary["frequencies"]["mode_count"] == 2
    assert summary["mode_shapes"]["mode_count"] == 2
    assert summary["engineering_result_validation"] == "parsed_not_certified"
    assert {Path(item["name"]).suffix for item in result["artifacts"]} == {
        ".dat", ".frd", ".eig",
    }


def test_calculix_modal_output_validator_requires_eig_storage_file(tmp_path):
    output = tmp_path / "modal-output"
    output.mkdir()
    deck_text = "*HEADING\nmodal fixture\n"
    (output / "model.inp").write_text(deck_text, encoding="ascii")
    digest = hashlib.sha256(deck_text.encode("ascii")).hexdigest()
    _write_modal_outputs(output)
    (output / "model.eig").unlink()

    with pytest.raises(ValueError, match="non-empty .dat, .frd and .eig"):
        calculix_execution._validate_calculix_outputs(
            output, digest, analysis_type="modal_frequency",
        )


def test_calculix_output_validator_includes_approved_allowable_stress_screening(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    _write_valid_outputs(output)
    deck_text = _deck_text()
    (output / "model.inp").write_text(deck_text, encoding="utf-8")
    digest = hashlib.sha256(deck_text.encode()).hexdigest()

    material = {
        "material_id": "mat-approved-1",
        "properties": {
            "yield_strength": {"value": 250, "unit": "MPa"},
            "allowable_stress": {"value": 20, "unit": "MPa"},
        },
    }

    result = calculix_execution._validate_calculix_outputs(
        output, digest, material_record=material,
    )
    summary = result["result_summary"]

    assert summary["material_safety"]["factor_of_safety"] == pytest.approx(25.0)
    assert summary["material_allowable_stress"]["status"] == "assessed_screening"
    assert summary["material_allowable_stress"]["allowable_stress_mpa"] == 20.0
    assert summary["material_allowable_stress"]["factor_of_safety_against_allowable"] == pytest.approx(2.0)
    assert summary["material_allowable_stress"]["design_acceptance"] == "not_granted"
    assert summary["material_allowable_stress"]["engineering_approval"] == "not_granted"
