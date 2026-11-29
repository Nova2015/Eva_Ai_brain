import hashlib
import json
from datetime import datetime, timezone

import pytest

from src import agent_delete_tool as delete_tool
from src import agent_file_audit


class _FakeStorage:
    files = {}
    source_deleted = False
    corrupt_backup = False

    def __init__(self, root, create_missing=False):
        self.root = str(root)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def file_identity(self, path):
        assert path == "models/part.step"
        return ("device", 123)

    def read_bytes(self, path, max_bytes):
        if self.root.endswith("workspace"):
            return b"verified CAD data"
        value = self.files[path]
        if self.corrupt_backup:
            return value + b"tampered"
        return value

    def ensure_directory_tree(self, path):
        assert path == "audit"

    def atomic_write(self, path, payload, replace=False):
        assert replace is False
        self.files[path] = payload

    def delete_file(self, path, expected_identity, expected_sha256=None):
        assert path == "models/part.step"
        assert expected_identity == ("device", 123)
        assert expected_sha256 == hashlib.sha256(b"verified CAD data").hexdigest()
        type(self).source_deleted = True


@pytest.fixture(autouse=True)
def reset_fake_storage(monkeypatch):
    _FakeStorage.files = {}
    _FakeStorage.source_deleted = False
    _FakeStorage.corrupt_backup = False
    monkeypatch.setattr(delete_tool, "SecureStorageDirectory", _FakeStorage)


def test_delete_creates_and_verifies_backup_before_identity_checked_delete(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backup = tmp_path / "private-backups"
    backup.mkdir()
    registry_events = []
    monkeypatch.setattr(agent_file_audit, "_append_registry_audit", lambda **event: registry_events.append(event))
    executor = delete_tool.EVADeleteFileExecutor(str(workspace), str(backup), job_id="job-delete-test", actor_id="alice")

    result = executor(delete_tool.EVADeleteFileAction(path="models/part.step"))

    assert result.deleted is True
    assert result.sha256 == hashlib.sha256(b"verified CAD data").hexdigest()
    assert _FakeStorage.source_deleted is True
    assert any(path.endswith(".backup") for path in _FakeStorage.files)
    manifest_path = next(path for path in _FakeStorage.files if path.endswith(".json"))
    manifest = json.loads(_FakeStorage.files[manifest_path])
    assert manifest["created_by_job_id"] == "job-delete-test"
    assert manifest["created_by_actor_id"] == "alice"
    assert sum(path.startswith("audit/") for path in _FakeStorage.files) == 2
    assert [(event["outcome"], event["job_id"], event["actor_id"]) for event in registry_events] == [
        ("attempted", "job-delete-test", "alice"),
        ("completed", "job-delete-test", "alice"),
    ]




def test_delete_keeps_local_completed_audit_if_registry_completion_write_fails(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "private-backups"
    workspace.mkdir()
    backup.mkdir()

    def fail_completed(**event):
        if event["outcome"] == "completed":
            raise RuntimeError("completion registry unavailable")

    monkeypatch.setattr(agent_file_audit, "_append_registry_audit", fail_completed)
    executor = delete_tool.EVADeleteFileExecutor(
        str(workspace), str(backup), job_id="job-delete-completion-failure", actor_id="alice"
    )

    with pytest.raises(RuntimeError, match="completion registry unavailable"):
        executor(delete_tool.EVADeleteFileAction(path="models/part.step"))

    assert _FakeStorage.source_deleted is True
    audit_events = [value for path, value in _FakeStorage.files.items() if path.startswith("audit/")]
    assert len(audit_events) == 2
    assert any(b'"outcome": "attempted"' in value for value in audit_events)
    assert any(b'"outcome": "completed"' in value for value in audit_events)


def test_delete_persists_authenticated_audit_to_real_registry(tmp_path, monkeypatch):
    from src.deep_learning.registry import DeepLearningRegistry

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backup = tmp_path / "private-backups"
    backup.mkdir()
    registry = DeepLearningRegistry(tmp_path / "agent-delete-audit.sqlite3")
    registry.create_agent_job(
        "job-delete-integration", "delete CAD file", str(workspace),
        owner_actor_id="alice",
    )
    monkeypatch.setattr(
        agent_file_audit,
        "_append_registry_audit",
        lambda **event: registry.append_agent_file_operation_audit(
            event["job_id"], actor_id=event["actor_id"],
            operation=event["operation"], backup_id=event["backup_id"],
            sha256=event["sha256"], outcome=event["outcome"],
        ),
    )
    executor = delete_tool.EVADeleteFileExecutor(
        str(workspace), str(backup),
        job_id="job-delete-integration", actor_id="alice",
    )

    result = executor(delete_tool.EVADeleteFileAction(path="models/part.step"))

    assert result.deleted is True
    events = registry.list_agent_file_operation_audit(
        "job-delete-integration", owner_actor_id="alice"
    )
    assert [(event["outcome"], event["actor_id"], event["sha256"]) for event in events] == [
        ("attempted", "alice", result.sha256),
        ("completed", "alice", result.sha256),
    ]
    assert registry.list_agent_file_operation_audit(
        "job-delete-integration", owner_actor_id="mallory"
    ) == []
    registry.close()

def test_backup_verification_failure_never_deletes_source(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backup = tmp_path / "private-backups"
    backup.mkdir()
    _FakeStorage.corrupt_backup = True
    executor = delete_tool.EVADeleteFileExecutor(str(workspace), str(backup), job_id="job-delete-test", actor_id="alice")

    with pytest.raises(RuntimeError, match="Backup verification failed"):
        executor(delete_tool.EVADeleteFileAction(path="models/part.step"))

    assert _FakeStorage.source_deleted is False


@pytest.mark.parametrize("path", [
    "../secret.txt",
    "/absolute/file.txt",
    "models\\\\part.step",
    "models//part.step",
    "models/./part.step",
    "",
])
def test_delete_rejects_absolute_traversal_and_nonportable_paths(tmp_path, path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backup = tmp_path / "private-backups"
    backup.mkdir()
    executor = delete_tool.EVADeleteFileExecutor(str(workspace), str(backup), job_id="job-delete-test", actor_id="alice")

    with pytest.raises(ValueError, match="safe workspace-relative|traversal"):
        executor(delete_tool.EVADeleteFileAction(path=path))


def test_delete_tool_requires_explicit_protected_roots(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.delenv("EVA_AGENT_DELETE_ROOT", raising=False)
    monkeypatch.delenv("EVA_AGENT_DELETE_BACKUP_ROOT", raising=False)

    class Workspace:
        working_dir = str(workspace)

    class State:
        workspace = Workspace()

    with pytest.raises(RuntimeError, match="disabled"):
        delete_tool.EVADeleteFileTool.create(State(), job_id="job-delete-test", actor_id="alice")

def test_delete_tool_factory_binds_only_server_owned_audit_context(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "private-backups"
    workspace.mkdir()
    backup.mkdir()
    monkeypatch.setenv("EVA_AGENT_DELETE_ROOT", str(workspace))
    monkeypatch.setenv("EVA_AGENT_DELETE_BACKUP_ROOT", str(backup))

    class Workspace:
        working_dir = str(workspace)

    class State:
        workspace = Workspace()

    with pytest.raises(ValueError, match="server-supplied"):
        delete_tool.EVADeleteFileTool.create(State())
    with pytest.raises(ValueError, match="server-supplied"):
        delete_tool.EVADeleteFileTool.create(
            State(), job_id="job-1", actor_id="alice", user_supplied_actor="mallory"
        )

    tools = delete_tool.EVADeleteFileTool.create(
        State(), job_id="job-1", actor_id="alice"
    )
    assert len(tools) == 1
    assert tools[0].executor.job_id == "job-1"
    assert tools[0].executor.actor_id == "alice"

def test_delete_fails_closed_when_attempted_registry_audit_cannot_persist(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "private-backups"
    workspace.mkdir()
    backup.mkdir()

    def unavailable_registry(**event):
        raise RuntimeError("audit registry unavailable")

    monkeypatch.setattr(agent_file_audit, "_append_registry_audit", unavailable_registry)
    executor = delete_tool.EVADeleteFileExecutor(
        str(workspace), str(backup), job_id="job-delete-audit-failure", actor_id="alice"
    )

    with pytest.raises(RuntimeError, match="audit registry unavailable"):
        executor(delete_tool.EVADeleteFileAction(path="models/part.step"))

    assert _FakeStorage.source_deleted is False
    audit_events = [value for path, value in _FakeStorage.files.items() if path.startswith("audit/")]
    assert len(audit_events) == 1
    assert b'"outcome": "attempted"' in audit_events[0]



def test_delete_fails_closed_when_local_attempted_audit_cannot_be_written(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "private-backups"
    workspace.mkdir()
    backup.mkdir()
    original_write = _FakeStorage.atomic_write

    def fail_local_audit(self, path, payload, replace=False):
        if self.root == str(backup) and path.startswith("audit/"):
            raise OSError("local audit storage unavailable")
        return original_write(self, path, payload, replace=replace)

    monkeypatch.setattr(_FakeStorage, "atomic_write", fail_local_audit)
    monkeypatch.setattr(
        agent_file_audit,
        "_append_registry_audit",
        lambda **event: pytest.fail("registry must not be called when local audit fails"),
    )
    executor = delete_tool.EVADeleteFileExecutor(
        str(workspace), str(backup),
        job_id="job-delete-local-audit-failure", actor_id="alice",
    )

    with pytest.raises(OSError, match="local audit storage unavailable"):
        executor(delete_tool.EVADeleteFileAction(path="models/part.step"))

    assert _FakeStorage.source_deleted is False
    assert any(path.endswith(".backup") for path in _FakeStorage.files)
    assert any(path.endswith(".json") for path in _FakeStorage.files)



def test_delete_preserves_source_and_verified_backup_when_content_changes_before_unlink(
    tmp_path, monkeypatch
):
    from src.deep_learning.secure_fs import IdentityMismatchError

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backup = tmp_path / "private-backups"
    backup.mkdir()

    def reject_changed_content(self, path, expected_identity, expected_sha256=None):
        assert path == "models/part.step"
        assert expected_sha256 == hashlib.sha256(b"verified CAD data").hexdigest()
        raise IdentityMismatchError("File content changed after backup; deletion refused.")

    monkeypatch.setattr(_FakeStorage, "delete_file", reject_changed_content)
    monkeypatch.setattr(
        agent_file_audit,
        "_append_registry_audit",
        lambda **event: None,
    )
    executor = delete_tool.EVADeleteFileExecutor(
        str(workspace), str(backup),
        job_id="job-delete-content-race", actor_id="alice",
    )

    with pytest.raises(IdentityMismatchError, match="content changed after backup"):
        executor(delete_tool.EVADeleteFileAction(path="models/part.step"))

    assert _FakeStorage.source_deleted is False
    assert any(path.endswith(".backup") for path in _FakeStorage.files)
    assert any(path.endswith(".json") for path in _FakeStorage.files)
