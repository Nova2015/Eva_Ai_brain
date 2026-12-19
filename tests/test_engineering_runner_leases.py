from concurrent.futures import ThreadPoolExecutor
import hashlib
from datetime import datetime, timedelta, timezone
import pytest

from src.engineering import job_manager, runner_leases, tool_registry


def _queued_job(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    tool_registry.list_tools()
    executable = tmp_path / "freecad-stub.exe"
    executable.write_text("local executable placeholder", encoding="utf-8")
    tool_registry.validate_tool_installation(
        "freecad", executable_path=str(executable), actor_id="owner-1"
    )
    tool_registry.set_tool_enabled(
        "freecad", enabled=True, actor_id="owner-1", approved=True,
        license_confirmed=False,
    )
    return job_manager.create_job(
        job_type="analysis", tool_id="freecad", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-a", actor_id="owner-1",
        input_manifest={"operation": "geometry_check"}, requires_approval=False,
    )


def _claim(job, runner="runner-a", machine="machine-a"):
    return runner_leases.claim_runner_job(
        job["job_id"], owner_id="owner-1", workspace_id="cad",
        machine_id=machine, runner_id=runner, actor_id=runner,
    )


def _verified_output(tmp_path, job, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    artifact_root = tmp_path / "artifacts"
    monkeypatch.setenv("EVA_ENGINEERING_ARTIFACT_ROOT", str(artifact_root))
    artifact_dir = artifact_root / job["job_id"]
    artifact_dir.mkdir(parents=True)
    artifact = artifact_dir / "mesh.msh"
    artifact.write_bytes(b"verified runner output")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    return {"artifacts": [{"name": artifact.name, "sha256": digest}]}, artifact_dir


def test_runner_claim_issues_one_time_token_and_does_not_expose_hash(tmp_path, monkeypatch):
    job = _queued_job(tmp_path, monkeypatch)
    claimed = _claim(job)
    assert claimed["job"]["status"] == "running"
    assert claimed["lease_token"]
    assert claimed["lease_generation"] == 1
    registered_tool = tool_registry.get_tool("freecad")
    assert claimed["tool_identity"]["tool_id"] == "freecad"
    assert claimed["tool_identity"]["executable_sha256"] == registered_tool["executable_sha256"]
    assert claimed["tool_identity"]["machine_start_allowed"] is False
    assert claimed["execution_adapter"]["adapter_id"] == "freecad_analysis"
    assert claimed["execution_adapter"]["implementation_status"] == "implemented"
    assert claimed["execution_adapter"]["launch_allowed"] is False
    assert claimed["execution_performed"] is False
    assert claimed["machine_started"] is False
    assert claimed["job"]["dependency_artifacts"] == []
    assert "lease_token" not in claimed["job"]
    assert "lease_token_hash" not in claimed["job"]
    assert claimed["lease_token"] not in str(
        job_manager.list_job_events(job["job_id"], owner_id="owner-1", workspace_id="cad")
    )


def test_runner_claim_rejects_wrong_machine_and_second_claim(tmp_path, monkeypatch):
    job = _queued_job(tmp_path, monkeypatch)
    with pytest.raises(PermissionError, match="automatic machine failover is disabled"):
        _claim(job, machine="machine-b")
    _claim(job)
    with pytest.raises(ValueError, match="cannot be claimed"):
        _claim(job, runner="runner-b")


def test_runner_lease_token_and_runner_identity_are_required_for_heartbeat(tmp_path, monkeypatch):
    job = _queued_job(tmp_path, monkeypatch)
    claimed = _claim(job)
    args = dict(
        owner_id="owner-1", workspace_id="cad", machine_id="machine-a",
        runner_id="runner-a", actor_id="runner-a",
    )
    with pytest.raises(PermissionError, match="identity or token is invalid"):
        runner_leases.heartbeat_runner_job(
            job["job_id"], **args, lease_token="wrong-token"
        )
    with pytest.raises(PermissionError, match="identity or token is invalid"):
        runner_leases.heartbeat_runner_job(
            job["job_id"], **{**args, "runner_id": "runner-b"},
            lease_token=claimed["lease_token"],
        )
    renewed = runner_leases.heartbeat_runner_job(
        job["job_id"], **args, lease_token=claimed["lease_token"], lease_seconds=120,
    )
    assert renewed["lease_generation"] == 1
    assert renewed["lease_expires_at"] > claimed["lease_expires_at"]


def test_expired_lease_rejects_heartbeat_and_recovers_only_same_machine(tmp_path, monkeypatch):
    job = _queued_job(tmp_path, monkeypatch)
    claimed = _claim(job)
    expired = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    with job_manager._connect() as conn:
        conn.execute(
            "UPDATE engineering_runner_leases SET lease_expires_at=? WHERE job_id=?",
            (expired, job["job_id"]),
        )

    heartbeat_args = dict(
        owner_id="owner-1", workspace_id="cad", machine_id="machine-a",
        runner_id="runner-a", actor_id="runner-a", lease_token=claimed["lease_token"],
    )
    with pytest.raises(PermissionError, match="expired"):
        runner_leases.heartbeat_runner_job(job["job_id"], **heartbeat_args)

    with pytest.raises(PermissionError, match="automatic machine failover is disabled"):
        runner_leases.recover_expired_runner_job(
            job["job_id"], owner_id="owner-1", workspace_id="cad",
            machine_id="machine-b", actor_id="owner-1",
        )
    recovered = runner_leases.recover_expired_runner_job(
        job["job_id"], owner_id="owner-1", workspace_id="cad",
        machine_id="machine-a", actor_id="owner-1",
    )
    assert recovered["status"] == "queued"
    reclaimed = _claim(job, runner="runner-a")
    assert reclaimed["lease_generation"] == 2
    assert reclaimed["lease_token"] != claimed["lease_token"]


def test_concurrent_runner_claim_has_exactly_one_winner(tmp_path, monkeypatch):
    job = _queued_job(tmp_path, monkeypatch)

    def attempt(runner):
        try:
            return _claim(job, runner=runner)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["runner-a", "runner-b"]))
    winners = [item for item in results if item is not None]
    assert len(winners) == 1
    assert winners[0]["job"]["status"] == "running"


def test_runner_completion_requires_active_matching_lease_and_consumes_it(
    tmp_path, monkeypatch
):
    job = _queued_job(tmp_path, monkeypatch)
    output_manifest, verify_dir = _verified_output(tmp_path, job, monkeypatch)
    claimed = _claim(job)
    args = dict(
        owner_id="owner-1", workspace_id="cad", machine_id="machine-a",
        runner_id="runner-a", actor_id="owner-1",
        output_manifest=output_manifest, verify_dir=verify_dir,
    )
    with pytest.raises(PermissionError, match="identity or token is invalid"):
        runner_leases.complete_runner_job(
            job["job_id"], **args, lease_token="wrong-token"
        )
    with pytest.raises(PermissionError, match="identity or token is invalid"):
        runner_leases.complete_runner_job(
            job["job_id"], **{**args, "runner_id": "runner-b"},
            lease_token=claimed["lease_token"],
        )

    completed = runner_leases.complete_runner_job(
        job["job_id"], **args, lease_token=claimed["lease_token"]
    )
    assert completed["status"] == "succeeded"
    with job_manager._connect() as conn:
        lease = conn.execute(
            "SELECT runner_id, lease_token_hash, lease_expires_at "
            "FROM engineering_runner_leases WHERE job_id=?",
            (job["job_id"],),
        ).fetchone()
    assert lease["runner_id"] is None
    assert lease["lease_token_hash"] is None
    assert lease["lease_expires_at"] is None
    with pytest.raises(PermissionError, match="No active runner lease"):
        runner_leases.complete_runner_job(
            job["job_id"], **args, lease_token=claimed["lease_token"]
        )


def test_runner_completion_rejects_expired_lease(tmp_path, monkeypatch):
    job = _queued_job(tmp_path, monkeypatch)
    output_manifest, verify_dir = _verified_output(tmp_path, job, monkeypatch)
    claimed = _claim(job)
    expired = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    with job_manager._connect() as conn:
        conn.execute(
            "UPDATE engineering_runner_leases SET lease_expires_at=? WHERE job_id=?",
            (expired, job["job_id"]),
        )
    with pytest.raises(PermissionError, match="expired"):
        runner_leases.complete_runner_job(
            job["job_id"], owner_id="owner-1", workspace_id="cad",
            machine_id="machine-a", runner_id="runner-a",
            lease_token=claimed["lease_token"], actor_id="owner-1",
            output_manifest=output_manifest, verify_dir=verify_dir,
        )

def test_runner_completion_rejects_artifact_directory_outside_server_root(tmp_path, monkeypatch):
    job = _queued_job(tmp_path, monkeypatch)
    output_manifest, trusted_dir = _verified_output(tmp_path, job, monkeypatch)
    claimed = _claim(job)
    untrusted_dir = tmp_path / "attacker-controlled"
    untrusted_dir.mkdir()
    (untrusted_dir / "mesh.msh").write_bytes((trusted_dir / "mesh.msh").read_bytes())

    with pytest.raises(PermissionError, match="server-configured job artifact location"):
        runner_leases.complete_runner_job(
            job["job_id"], owner_id="owner-1", workspace_id="cad",
            machine_id="machine-a", runner_id="runner-a",
            lease_token=claimed["lease_token"], actor_id="owner-1",
            output_manifest=output_manifest, verify_dir=untrusted_dir,
        )

def test_calculix_runner_lease_uses_docker_runtime_tool(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    tool_registry.list_tools()
    docker = tmp_path / "docker.exe"
    docker.write_text("Docker CLI placeholder", encoding="utf-8")
    tool_registry.validate_tool_installation(
        "docker", executable_path=str(docker), actor_id="owner-1"
    )
    tool_registry.set_tool_enabled(
        "docker", enabled=True, actor_id="owner-1", approved=True
    )
    job = job_manager.create_job(
        job_type="fea_solve", tool_id="calculix", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-a", actor_id="owner-1",
        input_manifest={"model": "bracket"}, requires_approval=False,
    )
    claimed = _claim(job)
    assert claimed["execution_adapter"]["handler_status"] == "implemented"
    assert claimed["tool_identity"]["tool_id"] == "docker"
    assert claimed["tool_identity"]["requested_tool_id"] == "calculix"
    assert claimed["tool_identity"]["machine_start_allowed"] is False
    assert claimed["execution_performed"] is False
    assert claimed["machine_started"] is False


def test_runner_claim_rejects_planning_only_adapter_before_tool_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    tool_registry.list_tools()
    blender = tmp_path / "blender.exe"
    blender.write_text("Blender executable placeholder", encoding="utf-8")
    tool_registry.validate_tool_installation(
        "blender", executable_path=str(blender), actor_id="owner-1"
    )
    tool_registry.set_tool_enabled(
        "blender", enabled=True, actor_id="owner-1", approved=True
    )
    job = job_manager.create_job(
        job_type="visualization", tool_id="blender", owner_id="owner-1",
        workspace_id="cad", machine_id="machine-a", actor_id="owner-1",
        input_manifest={"model": "bracket"}, requires_approval=False,
    )
    with pytest.raises(PermissionError, match="No executable adapter handler"):
        _claim(job)
    current = job_manager.get_job(
        job["job_id"], owner_id="owner-1", workspace_id="cad"
    )
    assert current["status"] == "queued"
    events = job_manager.list_job_events(
        job["job_id"], owner_id="owner-1", workspace_id="cad"
    )
    assert [event["action"] for event in events] == ["job_created"]