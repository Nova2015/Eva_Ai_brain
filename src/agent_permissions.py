"""Fail-closed permission classification for EVA's OpenHands agent."""

import json
import os
from typing import Any

PERMISSIONS = frozenset({"read", "write", "execute", "delete"})
_ALL_PERMISSIONS = PERMISSIONS


def _load_permissions(raw: str) -> dict[str, frozenset[str]]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("EVA_AGENT_PERMISSIONS_JSON must be valid JSON") from exc
    if not isinstance(value, dict):
        raise RuntimeError("EVA_AGENT_PERMISSIONS_JSON must map actor IDs to permission lists")

    result: dict[str, frozenset[str]] = {}
    for actor, permissions in value.items():
        if (
            not isinstance(actor, str)
            or not actor
            or actor != actor.strip()
            or len(actor) > 128
            or not isinstance(permissions, list)
            or any(not isinstance(item, str) for item in permissions)
        ):
            raise RuntimeError(
                "EVA_AGENT_PERMISSIONS_JSON must map valid actor IDs to permission lists"
            )
        normalized = [item.lower() for item in permissions]
        if len(set(normalized)) != len(normalized) or not set(normalized) <= PERMISSIONS:
            raise RuntimeError(
                "EVA_AGENT_PERMISSIONS_JSON contains duplicate or unknown permissions"
            )
        result[actor] = frozenset(normalized)
    return result


ACTOR_PERMISSIONS = _load_permissions(
    os.getenv("EVA_AGENT_PERMISSIONS_JSON", "").strip()
)


def _action_field(action: Any, name: str) -> Any:
    if isinstance(action, dict):
        return action.get(name)
    return getattr(action, name, None)


def required_permissions(tool_name: str, action: Any) -> frozenset[str]:
    """Return every capability an action could exercise; unknowns fail closed.

    The terminal is intentionally classified as all four capabilities because an
    arbitrary shell command can read, modify, execute, and delete data. File-editor
    commands are narrower and classified from the validated SDK action.
    """
    name = (tool_name or "").strip().lower()
    if name == "eva_delete_file_tool":
        # Secure deletion first reads the source and writes a verified backup,
        # then removes the source. Require every capability used by that flow.
        return frozenset({"read", "write", "delete"})
    if name == "eva_restore_file_tool":
        # Restore reads and verifies backup data before creating the destination.
        return frozenset({"read", "write"})
    if name in {"terminal", "bash", "bash_tool"}:
        return _ALL_PERMISSIONS
    if name in {"file_editor", "file_editor_tool"}:
        command = _action_field(action, "command")
        if command == "view":
            return frozenset({"read"})
        if command in {"create", "str_replace", "insert", "undo_edit"}:
            return frozenset({"write"})
    return _ALL_PERMISSIONS


def missing_permissions(actor_id: str, required: frozenset[str]) -> frozenset[str]:
    """Return missing grants. Unconfigured actors have no permissions (default deny)."""
    granted = ACTOR_PERMISSIONS.get(actor_id, frozenset())
    return frozenset(required - granted)
