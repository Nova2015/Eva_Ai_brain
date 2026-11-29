import pytest

from src.agent_permissions import (
    ACTOR_PERMISSIONS,
    _load_permissions,
    missing_permissions,
    required_permissions,
)


def test_file_editor_view_requires_read_only():
    assert required_permissions("file_editor", {"command": "view"}) == {"read"}


@pytest.mark.parametrize("command", ["create", "str_replace", "insert", "undo_edit"])
def test_file_editor_mutations_require_write(command):
    assert required_permissions("file_editor", {"command": command}) == {"write"}


def test_terminal_requires_all_capabilities_because_shell_is_unrestricted():
    assert required_permissions("terminal", {"command": "echo safe"}) == {
        "read", "write", "execute", "delete"
    }


def test_unknown_tool_or_action_fails_closed():
    assert required_permissions("unknown_tool", {}) == {
        "read", "write", "execute", "delete"
    }
    assert required_permissions("file_editor", {"command": "unknown"}) == {
        "read", "write", "execute", "delete"
    }


def test_unconfigured_actor_has_no_grants():
    assert missing_permissions("not-configured", frozenset({"read"})) == {"read"}


def test_actor_grants_are_case_normalized():
    grants = _load_permissions('{"agent-a": ["READ", "write"]}')
    assert grants["agent-a"] == {"read", "write"}


@pytest.mark.parametrize("raw", [
    "[]",
    '{" actor ": ["read"]}',
    '{"actor": "read"}',
    '{"actor": ["read", "read"]}',
    '{"actor": ["admin"]}',
])
def test_invalid_permission_configuration_is_rejected(raw):
    with pytest.raises(RuntimeError):
        _load_permissions(raw)


def test_agent_service_checks_permission_grants_before_publishing_approval():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "src" / "agent_service.py"
    ).read_text(encoding="utf-8")
    assert "required_permissions(" in source
    assert "missing_permissions(" in source
    assert 'job["status"] = "permission_denied"' in source
    assert "conv.reject_pending_actions(" in source
    assert source.index("missing_permissions(") < source.index('job["status"] = "waiting_approval"')
    assert '"required_permissions": sorted(required)' in source
    assert '"missing_permissions": sorted(missing)' in source


def test_registry_accepts_permission_denied_terminal_status():
    from src.deep_learning.registry import DeepLearningRegistry
    import inspect

    source = inspect.getsource(DeepLearningRegistry.update_agent_job)
    assert '"approval_timeout", "permission_denied", "done"' in source



def test_dedicated_delete_tool_requires_source_read_backup_write_and_delete():
    assert required_permissions("eva_delete_file_tool", {"path": "models/part.step"}) == {
        "read", "write", "delete"
    }


def test_dedicated_restore_tool_requires_backup_read_and_destination_write():
    assert required_permissions("eva_restore_file_tool", {"backup_id": "a" * 32}) == {
        "read", "write"
    }
