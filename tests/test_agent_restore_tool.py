import hashlib
import json

import pytest

from src import agent_restore_tool as restore_tool
from src import agent_file_audit


class _FakeStorage:
    files = {}

    def __init__(self, root, create_missing=False):
        self.root = str(root)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read_bytes(self, path, max_bytes):
        value = self.files[(self.root, path)]
        if len(value) > max_bytes:
            raise ValueError("too large")
        return value

    def ensure_directory_tree(self, path):
        self.files[(self.root, "DIR:" + path)] = b""

    def atomic_write(self, path, payload, replace=False):
        assert replace is False
        key = (self.root, path)
        if key in self.files:
            raise FileExistsError(path)
        self.files[key] = payload


@pytest.fixture(autouse=True)
def reset_storage(monkeypatch):
    _FakeStorage.files = {}
    monkeypatch.setattr(restore_tool, "SecureStorageDirectory", _FakeStorage)


def _prepare_backup(backup_root, backup_id="a" * 32, path="cad/part.step", payload=b"STEP model"):
    digest = hashlib.sha256(payload).hexdigest()
    manifest = {
        "backup_id": backup_id,
        "relative_path": path,
        "sha256": digest,
        "size_bytes": len(payload),
        "created_at": "2026-11-29T12:00:00+00:00",
        "created_by_job_id": "job-delete-source",
        "created_by_actor_id": "alice",
    }
    _FakeStorage.files[(str(backup_root), backup_id + ".json")] = json.dumps(manifest).encode()
    _FakeStorage.files[(str(backup_root), backup_id + ".backup")] = payload
    return digest


def test_restore_verifies_backup_and_atomically_creates_original_path(tmp_path, monkeypatch):
    registry_events = []
    monkeypatch.setattr(agent_file_audit, "_append_registry_audit", lambda **event: registry_events.append(event))
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "a" * 32
    digest = _prepare_backup(backup)
    executor = restore_tool.EVARestoreFileExecutor(str(workspace), str(backup), job_id="job-restore-test", actor_id="alice")

    result = executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))

    assert result.restored is True
    assert result.path == "cad/part.step"
    assert result.sha256 == digest
    assert _FakeStorage.files[(str(workspace), "cad/part.step")] == b"STEP model"
    assert _FakeStorage.files[(str(workspace), "DIR:cad")] == b""
    assert sum(key[1].startswith("audit/") for key in _FakeStorage.files if key[0] == str(backup)) == 2
    assert [(event["outcome"], event["job_id"], event["actor_id"]) for event in registry_events] == [
        ("attempted", "job-restore-test", "alice"),
        ("completed", "job-restore-test", "alice"),
    ]




def test_restore_keeps_local_completed_audit_if_registry_completion_write_fails(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "9" * 32
    _prepare_backup(backup, backup_id)

    def fail_completed(**event):
        if event["outcome"] == "completed":
            raise RuntimeError("completion registry unavailable")

    monkeypatch.setattr(agent_file_audit, "_append_registry_audit", fail_completed)
    executor = restore_tool.EVARestoreFileExecutor(
        str(workspace), str(backup),
        job_id="job-restore-completion-failure", actor_id="alice",
    )

    with pytest.raises(RuntimeError, match="completion registry unavailable"):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))

    assert _FakeStorage.files[(str(workspace), "cad/part.step")] == b"STEP model"
    audit_events = [
        value for (root, path), value in _FakeStorage.files.items()
        if root == str(backup) and path.startswith("audit/")
    ]
    assert len(audit_events) == 2
    assert any(b'"outcome": "attempted"' in value for value in audit_events)
    assert any(b'"outcome": "completed"' in value for value in audit_events)


def test_restore_persists_authenticated_audit_to_real_registry(tmp_path, monkeypatch):
    from src.deep_learning.registry import DeepLearningRegistry

    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    registry = DeepLearningRegistry(tmp_path / "agent-audit.sqlite3")
    registry.create_agent_job(
        "job-restore-integration", "restore CAD file", str(workspace),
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
    backup_id = "e" * 32
    digest = _prepare_backup(backup, backup_id)
    executor = restore_tool.EVARestoreFileExecutor(
        str(workspace), str(backup),
        job_id="job-restore-integration", actor_id="alice",
    )

    result = executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))

    assert result.restored is True
    events = registry.list_agent_file_operation_audit(
        "job-restore-integration", owner_actor_id="alice"
    )
    assert [(event["outcome"], event["actor_id"], event["sha256"]) for event in events] == [
        ("attempted", "alice", digest),
        ("completed", "alice", digest),
    ]
    assert registry.list_agent_file_operation_audit(
        "job-restore-integration", owner_actor_id="mallory"
    ) == []
    registry.close()

def test_restore_never_overwrites_existing_destination(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_file_audit, "_append_registry_audit", lambda **event: None)
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "b" * 32
    _prepare_backup(backup, backup_id)
    _FakeStorage.files[(str(workspace), "cad/part.step")] = b"user's newer file"
    executor = restore_tool.EVARestoreFileExecutor(str(workspace), str(backup), job_id="job-restore-test", actor_id="alice")

    with pytest.raises(FileExistsError):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))

    assert _FakeStorage.files[(str(workspace), "cad/part.step")] == b"user's newer file"


@pytest.mark.parametrize("backup_id", ["../secret", "A" * 32, "", "g" * 32])
def test_restore_rejects_invalid_backup_ids(tmp_path, backup_id):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    executor = restore_tool.EVARestoreFileExecutor(str(workspace), str(backup), job_id="job-restore-test", actor_id="alice")
    with pytest.raises(ValueError, match="valid 32-character"):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))


def test_restore_rejects_tampered_backup_bytes(tmp_path):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "c" * 32
    _prepare_backup(backup, backup_id)
    _FakeStorage.files[(str(backup), backup_id + ".backup")] = b"tampered"
    executor = restore_tool.EVARestoreFileExecutor(str(workspace), str(backup), job_id="job-restore-test", actor_id="alice")

    with pytest.raises(RuntimeError, match="integrity verification failed"):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))


@pytest.mark.parametrize("path", ["../outside", "/absolute/file", "cad\\\\part.step", "cad//part.step"])
def test_restore_rejects_unsafe_manifest_destination(tmp_path, path):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "d" * 32
    _prepare_backup(backup, backup_id, path=path)
    executor = restore_tool.EVARestoreFileExecutor(str(workspace), str(backup), job_id="job-restore-test", actor_id="alice")

    with pytest.raises(RuntimeError, match="manifest failed validation"):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))


def test_restore_tool_requires_explicit_protected_roots(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.delenv("EVA_AGENT_DELETE_ROOT", raising=False)
    monkeypatch.delenv("EVA_AGENT_DELETE_BACKUP_ROOT", raising=False)

    class Workspace:
        working_dir = str(workspace)

    class State:
        workspace = Workspace()

    with pytest.raises(RuntimeError, match="disabled"):
        restore_tool.EVARestoreFileTool.create(State(), job_id="job-restore-test", actor_id="alice")


def test_restore_tool_rejects_backup_root_inside_workspace(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    backup = workspace / "backups"
    backup.mkdir(parents=True)
    monkeypatch.setenv("EVA_AGENT_DELETE_ROOT", str(workspace))
    monkeypatch.setenv("EVA_AGENT_DELETE_BACKUP_ROOT", str(backup))

    class Workspace:
        working_dir = str(workspace)

    class State:
        workspace = Workspace()

    with pytest.raises(RuntimeError, match="outside the active workspace"):
        restore_tool.EVARestoreFileTool.create(State(), job_id="job-restore-test", actor_id="alice")

def test_restore_tool_factory_binds_only_server_owned_audit_context(monkeypatch, tmp_path):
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
        restore_tool.EVARestoreFileTool.create(State())
    with pytest.raises(ValueError, match="server-supplied"):
        restore_tool.EVARestoreFileTool.create(
            State(), job_id="job-1", actor_id="alice", user_supplied_actor="mallory"
        )

    tools = restore_tool.EVARestoreFileTool.create(
        State(), job_id="job-1", actor_id="alice"
    )
    assert len(tools) == 1
    assert tools[0].executor.job_id == "job-1"
    assert tools[0].executor.actor_id == "alice"

def test_restore_fails_closed_when_attempted_registry_audit_cannot_persist(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "f" * 32
    _prepare_backup(backup, backup_id)

    def unavailable_registry(**event):
        raise RuntimeError("audit registry unavailable")

    monkeypatch.setattr(agent_file_audit, "_append_registry_audit", unavailable_registry)
    executor = restore_tool.EVARestoreFileExecutor(
        str(workspace), str(backup),
        job_id="job-restore-audit-failure", actor_id="alice",
    )

    with pytest.raises(RuntimeError, match="audit registry unavailable"):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))

    assert (str(workspace), "cad/part.step") not in _FakeStorage.files
    audit_events = [
        value for (root, path), value in _FakeStorage.files.items()
        if root == str(backup) and path.startswith("audit/")
    ]
    assert len(audit_events) == 1
    assert b'"outcome": "attempted"' in audit_events[0]



def test_restore_fails_closed_when_local_attempted_audit_cannot_be_written(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "8" * 32
    _prepare_backup(backup, backup_id)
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
    executor = restore_tool.EVARestoreFileExecutor(
        str(workspace), str(backup),
        job_id="job-restore-local-audit-failure", actor_id="alice",
    )

    with pytest.raises(OSError, match="local audit storage unavailable"):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))

    assert (str(workspace), "cad/part.step") not in _FakeStorage.files


def test_restore_rejects_backup_created_by_another_actor(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "7" * 32
    _prepare_backup(backup, backup_id)
    executor = restore_tool.EVARestoreFileExecutor(
        str(workspace), str(backup),
        job_id="job-restore-mallory", actor_id="mallory",
    )

    with pytest.raises(RuntimeError, match="manifest failed validation"):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))

    assert (str(workspace), "cad/part.step") not in _FakeStorage.files


@pytest.mark.parametrize("missing_field", ["created_by_job_id", "created_by_actor_id"])
def test_restore_rejects_legacy_manifest_without_owner_metadata(tmp_path, missing_field):
    workspace = tmp_path / "workspace"
    backup = tmp_path / "backup"
    workspace.mkdir()
    backup.mkdir()
    backup_id = "6" * 32
    _prepare_backup(backup, backup_id)
    manifest_key = (str(backup), backup_id + ".json")
    manifest = json.loads(_FakeStorage.files[manifest_key].decode("utf-8"))
    manifest.pop(missing_field)
    _FakeStorage.files[manifest_key] = json.dumps(manifest).encode("utf-8")
    executor = restore_tool.EVARestoreFileExecutor(
        str(workspace), str(backup),
        job_id="job-restore-test", actor_id="alice",
    )

    with pytest.raises(RuntimeError, match="manifest failed validation"):
        executor(restore_tool.EVARestoreFileAction(backup_id=backup_id))

    assert (str(workspace), "cad/part.step") not in _FakeStorage.files
