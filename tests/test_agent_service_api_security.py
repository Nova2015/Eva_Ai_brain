"""Route-level authorization tests for EVA Agent API handlers.

The handlers are called directly so these checks exercise the API's ownership
logic without requiring a running model or starting background agent workers.
"""
import json
import os
import threading
from pathlib import Path

# agent_service validates these settings during import.
os.environ["AGENT_WORKSPACE"] = str(Path(__file__).resolve().parents[1])
os.environ["AGENT_API_KEYS_JSON"] = json.dumps(
    {"alice": "alice-test-secret", "bob": "bob-test-secret"}
)
os.environ.pop("AGENT_API_KEY", None)
os.environ["EVA_LOCAL_ONLY"] = "1"
os.environ["EVA_LOCAL_GUARD_MODE"] = "block"
os.environ["EVA_LOCAL_ALLOW_LAN"] = "0"

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from src import agent_service as service
from src.deep_learning.registry import DeepLearningRegistry


@pytest.fixture
def registry(tmp_path, monkeypatch):
    store = DeepLearningRegistry(tmp_path / "agent-api-security.sqlite3")
    monkeypatch.setattr(service, "_get_agent_registry", lambda: store)
    monkeypatch.setattr(service, "jobs", {})
    monkeypatch.setattr(service, "FAILED_JOB_STATUSES", {})
    yield store
    store.close()


def _create_owned_job(registry, *, job_id="owned-job", owner="alice", status="done"):
    registry.create_agent_job(
        job_id, "inspect project", str(Path(__file__).resolve().parents[1]),
        owner_actor_id=owner,
    )
    registry.update_agent_job(job_id, status=status)


def _assert_not_found(call, *args):
    with pytest.raises(HTTPException) as error:
        call(*args)
    assert error.value.status_code == 404


def test_status_route_hides_foreign_actor_jobs(registry):
    _create_owned_job(registry)

    _assert_not_found(service.status, "owned-job", "bob")
    assert service.status("owned-job", "alice")["status"] == "done"


def test_approval_route_rejects_foreign_actor_before_persisting(registry):
    _create_owned_job(registry, status="waiting_approval")
    service.jobs["owned-job"] = {
        "status": "waiting_approval",
        "owner_actor_id": "alice",
        "approval_lock": threading.Lock(),
        "event": threading.Event(),
        "approved": False,
    }

    _assert_not_found(service.approve, "owned-job", True, "bob")
    job = registry.get_agent_job("owned-job", owner_actor_id="alice")
    assert job["status"] == "waiting_approval"
    assert job["approved"] is None
    assert registry.list_agent_approval_events("owned-job") == []

    assert service.approve("owned-job", True, "alice") == {"ok": True}
    assert registry.get_agent_job(
        "owned-job", owner_actor_id="alice"
    )["approved"] is True


@pytest.mark.parametrize(
    "route",
    [service.approval_audit, service.permission_denials],
)
def test_audit_routes_hide_foreign_actor_jobs(registry, route):
    _create_owned_job(registry)
    _assert_not_found(route, "owned-job", "bob")


def test_audit_routes_return_only_owner_scoped_job_events(registry):
    _create_owned_job(registry)
    registry.append_agent_approval_event(
        "owned-job", decision=True, actor_id="alice"
    )
    approval = service.approval_audit("owned-job", "alice")
    assert len(approval["events"]) == 1
    assert approval["events"][0]["actor_id"] == "alice"

    registry.append_agent_permission_denial(
        "owned-job", actor_id="alice",
        required_permissions=["delete"], missing_permissions=["delete"],
    )
    denials = service.permission_denials("owned-job", "alice")
    assert len(denials["events"]) == 1
    assert denials["events"][0]["actor_id"] == "alice"

def test_http_routes_enforce_api_key_authentication_and_owner_isolation(registry):
    _create_owned_job(registry)
    client = TestClient(service.app)

    assert client.get("/agent/status/owned-job").status_code == 401
    assert client.get(
        "/agent/status/owned-job",
        headers={"X-Agent-Key": "not-a-valid-key"},
    ).status_code == 401

    foreign = client.get(
        "/agent/status/owned-job",
        headers={"X-Agent-Key": "bob-test-secret"},
    )
    assert foreign.status_code == 404

    owner = client.get(
        "/agent/status/owned-job",
        headers={"X-Agent-Key": "alice-test-secret"},
    )
    assert owner.status_code == 200
    assert owner.json()["status"] == "done"


def test_http_approval_route_authenticates_and_records_owner_decision(registry):
    _create_owned_job(registry, status="waiting_approval")
    service.jobs["owned-job"] = {
        "status": "waiting_approval",
        "owner_actor_id": "alice",
        "approval_lock": threading.Lock(),
        "event": threading.Event(),
        "approved": False,
        "pending": [{"tool": "file_editor"}],
        "counts": {},
        "log": [],
    }
    client = TestClient(service.app)

    foreign = client.post(
        "/agent/approve/owned-job?ok=true",
        headers={"X-Agent-Key": "bob-test-secret"},
    )
    assert foreign.status_code == 404
    assert registry.get_agent_job(
        "owned-job", owner_actor_id="alice"
    )["approved"] is None
    assert registry.list_agent_approval_events("owned-job") == []

    owner = client.post(
        "/agent/approve/owned-job?ok=true",
        headers={"X-Agent-Key": "alice-test-secret"},
    )
    assert owner.status_code == 200
    assert owner.json() == {"ok": True}
    assert registry.get_agent_job(
        "owned-job", owner_actor_id="alice"
    )["approved"] is True
    events = registry.list_agent_approval_events("owned-job")
    assert len(events) == 1
    assert events[0]["actor_id"] == "alice"

def test_file_operation_audit_route_is_owner_scoped_and_metadata_only(registry):
    _create_owned_job(registry)
    registry.append_agent_file_operation_audit(
        "owned-job", actor_id="alice", operation="delete",
        backup_id="a" * 32, sha256="b" * 64, outcome="attempted",
    )
    client = TestClient(service.app)

    assert client.get(
        "/agent/file-operation-audit/owned-job",
        headers={"X-Agent-Key": "bob-test-secret"},
    ).status_code == 404
    assert client.get(
        "/agent/file-operation-audit/owned-job"
    ).status_code == 401

    owner = client.get(
        "/agent/file-operation-audit/owned-job",
        headers={"X-Agent-Key": "alice-test-secret"},
    )
    assert owner.status_code == 200
    events = owner.json()["events"]
    assert len(events) == 1
    assert events[0]["actor_id"] == "alice"
    assert events[0]["operation"] == "delete"
    assert events[0]["outcome"] == "attempted"
    assert "path" not in events[0]
    assert "content" not in events[0]


def test_diff_route_hides_foreign_actor_workspace(registry, monkeypatch):
    _create_owned_job(registry)
    workspace = str(Path(__file__).resolve().parents[1])
    service.jobs["owned-job"] = {
        "status": "done",
        "owner_actor_id": "alice",
        "workspace": workspace,
        "workspace_identity": service._workspace_identity(workspace),
    }
    client = TestClient(service.app)

    foreign = client.get(
        "/agent/diff/owned-job",
        headers={"X-Agent-Key": "bob-test-secret"},
    )
    assert foreign.status_code == 404

    class GitResult:
        returncode = 0
        stdout = " M src/example.py"

    calls = []
    monkeypatch.setattr(
        service.subprocess, "run",
        lambda args, **kwargs: calls.append(args) or GitResult(),
    )
    owner = client.get(
        "/agent/diff/owned-job",
        headers={"X-Agent-Key": "alice-test-secret"},
    )
    assert owner.status_code == 200
    assert owner.json() == {
        "status": " M src/example.py",
        "diff": " M src/example.py",
    }
    assert len(calls) == 2



def test_agent_worker_stops_before_sdk_start_when_workspace_is_replaced(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    job = {
        "workspace": str(workspace),
        "workspace_identity": service._workspace_identity(str(workspace)),
        "owner_actor_id": "alice",
        "status": "running",
        "pending": [],
        "approved": False,
        "counts": {},
        "log": [],
    }
    workspace.rename(tmp_path / "original-workspace")
    workspace.mkdir()

    persisted = []
    monkeypatch.setattr(service, "jobs", {"replaced-job": job})
    monkeypatch.setattr(
        service, "_persist_agent_job", lambda job_id: persisted.append(job_id)
    )

    def unexpected_llm_start(*args, **kwargs):
        pytest.fail("OpenHands LLM must not start for a replaced workspace")

    monkeypatch.setattr(service, "EVAGPUReservedLLM", unexpected_llm_start)
    service.run_agent("replaced-job", "inspect project")

    assert job["status"] == "error: RuntimeError"
    assert persisted == ["replaced-job"]


def test_agent_worker_rejects_workspace_parent_directory_replacement(tmp_path):
    parent = tmp_path / "parent"
    workspace = parent / "workspace"
    workspace.mkdir(parents=True)
    job = {
        "workspace": str(workspace),
        "workspace_identity": service._workspace_identity(str(workspace)),
    }

    parent.rename(tmp_path / "original-parent")
    (parent / "workspace").mkdir(parents=True)

    with pytest.raises(RuntimeError, match="workspace identity changed"):
        service._assert_job_workspace_identity(job)


def test_agent_worker_rejects_workspace_directory_replacement(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    job = {
        "workspace": str(workspace),
        "workspace_identity": service._workspace_identity(str(workspace)),
    }

    workspace.rename(tmp_path / "original-workspace")
    workspace.mkdir()

    with pytest.raises(RuntimeError, match="workspace identity changed"):
        service._assert_job_workspace_identity(job)


def test_diff_route_rejects_workspace_directory_replacement(registry, monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    original_identity = service._workspace_identity(str(workspace))
    service.jobs["replaced-job"] = {
        "status": "done",
        "owner_actor_id": "alice",
        "workspace": str(workspace),
        "workspace_identity": original_identity,
    }

    class GitResult:
        returncode = 0
        stdout = "sensitive replacement diff"

    def replace_before_git(args, **kwargs):
        moved = tmp_path / "original-workspace"
        workspace.rename(moved)
        workspace.mkdir()
        return GitResult()

    monkeypatch.setattr(service.subprocess, "run", replace_before_git)
    with pytest.raises(HTTPException) as error:
        service.diff("replaced-job", "alice")
    assert error.value.status_code == 409

def test_http_run_route_persists_authenticated_owner_and_rejects_workspace_escape(
    registry, monkeypatch, tmp_path
):
    class DeferredThread:
        def __init__(self, *, target, args, daemon):
            self.target = target
            self.args = args
            self.daemon = daemon
            assert daemon is True

        def start(self):
            # Keep the HTTP test deterministic; the worker is not executed.
            return None

    monkeypatch.setattr(service.threading, "Thread", DeferredThread)
    client = TestClient(service.app)
    workspace = str(Path(__file__).resolve().parents[1])

    unauthenticated = client.post(
        "/agent/run", json={"task": "inspect", "workspace": workspace}
    )
    assert unauthenticated.status_code == 401

    escaped = client.post(
        "/agent/run",
        json={"task": "inspect", "workspace": str(tmp_path)},
        headers={"X-Agent-Key": "alice-test-secret"},
    )
    assert escaped.status_code == 403

    started = client.post(
        "/agent/run",
        json={"task": "inspect the workspace", "workspace": workspace},
        headers={"X-Agent-Key": "bob-test-secret"},
    )
    assert started.status_code == 200
    job_id = started.json()["job_id"]
    persisted = registry.get_agent_job(job_id, owner_actor_id="bob")
    assert persisted is not None
    assert persisted["owner_actor_id"] == "bob"
    assert registry.get_agent_job(job_id, owner_actor_id="alice") is None
    assert service.jobs[job_id]["owner_actor_id"] == "bob"



def test_actor_api_keys_must_be_unique_from_each_other_and_legacy_key():
    service._validate_agent_api_key_uniqueness(
        {"alice": "alice-secret", "bob": "bob-secret"}, "legacy-secret"
    )
    with pytest.raises(RuntimeError, match="unique API key"):
        service._validate_agent_api_key_uniqueness(
            {"alice": "same-secret", "bob": "same-secret"}, ""
        )
    with pytest.raises(RuntimeError, match="must differ"):
        service._validate_agent_api_key_uniqueness(
            {"alice": "shared-secret"}, "shared-secret"
        )
    with pytest.raises(RuntimeError, match="is reserved"):
        service._validate_agent_api_key_uniqueness(
            {"legacy_shared_agent_api_key": "actor-secret"}, "legacy-secret"
        )


def test_status_route_does_not_expose_raw_tool_action_arguments(registry):
    _create_owned_job(registry, status="waiting_approval")
    service.jobs["owned-job"] = {
        "status": "waiting_approval",
        "owner_actor_id": "alice",
        "pending": [{
            "tool": "file_editor",
            "required_permissions": ["write"],
            "missing_permissions": [],
        }],
        "counts": {},
        "log": [],
    }
    client = TestClient(service.app)
    response = client.get(
        "/agent/status/owned-job",
        headers={"X-Agent-Key": "alice-test-secret"},
    )
    assert response.status_code == 200
    pending = response.json()["pending"][0]
    assert pending["tool"] == "file_editor"
    assert "summary" not in pending
    assert "action" not in pending
    assert "content" not in pending

@pytest.mark.parametrize("start_error", [RuntimeError, OSError])
def test_http_run_route_cleans_up_when_worker_thread_cannot_start(
    registry, monkeypatch, start_error
):
    class FailingThread:
        def __init__(self, *, target, args, daemon):
            self.args = args

        def start(self):
            raise start_error("worker could not start")

    monkeypatch.setattr(service.threading, "Thread", FailingThread)
    created_job_ids = []
    create_job = registry.create_agent_job

    def record_created_job(job_id, *args, **kwargs):
        created_job_ids.append(job_id)
        return create_job(job_id, *args, **kwargs)

    monkeypatch.setattr(registry, "create_agent_job", record_created_job)
    client = TestClient(service.app)
    response = client.post(
        "/agent/run",
        json={
            "task": "inspect the workspace",
            "workspace": str(Path(__file__).resolve().parents[1]),
        },
        headers={"X-Agent-Key": "alice-test-secret"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Unable to start agent worker"
    assert service.jobs == {}
    assert len(service.FAILED_JOB_STATUSES) == 1
    failed_job_id = next(iter(service.FAILED_JOB_STATUSES))
    assert service.FAILED_JOB_STATUSES[failed_job_id]["status"] == "error: worker_start_failed"
    assert len(created_job_ids) == 1
    persisted = registry.get_agent_job(
        created_job_ids[0], owner_actor_id="alice"
    )
    assert persisted is not None
    assert persisted["status"] == "error"
    assert persisted["error_code"] == "worker_start_failed"


def test_http_run_route_preserves_503_when_worker_failure_status_cannot_persist(
    registry, monkeypatch
):
    class FailingThread:
        def __init__(self, *, target, args, daemon):
            pass

        def start(self):
            raise OSError("worker could not start")

    monkeypatch.setattr(service.threading, "Thread", FailingThread)
    monkeypatch.setattr(
        service, "_persist_agent_job",
        lambda job_id: (_ for _ in ()).throw(RuntimeError("registry unavailable")),
    )
    client = TestClient(service.app)
    response = client.post(
        "/agent/run",
        json={
            "task": "inspect the workspace",
            "workspace": str(Path(__file__).resolve().parents[1]),
        },
        headers={"X-Agent-Key": "alice-test-secret"},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Unable to start agent worker"
    assert service.jobs == {}
    assert len(service.FAILED_JOB_STATUSES) == 1
    failed_job_id = next(iter(service.FAILED_JOB_STATUSES))
    assert service.FAILED_JOB_STATUSES[failed_job_id]["status"] == "error: worker_start_failed"

