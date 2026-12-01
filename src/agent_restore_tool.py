"""Approval-gated restore of one verified EVA delete backup without overwriting files."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Sequence

from pydantic import Field

try:
    from .agent_file_audit import record_file_operation_audit
except ImportError:
    from agent_file_audit import record_file_operation_audit
from openhands.sdk import Action, Observation, TextContent, ToolDefinition
from openhands.sdk.tool import ToolExecutor

try:
    from .deep_learning.storage import SecureStorageDirectory
except ImportError:
    from deep_learning.storage import SecureStorageDirectory

_MAX_RESTORE_BYTES = 64 * 1024 * 1024
_BACKUP_ID = re.compile(r"^[0-9a-f]{32}$")


class EVARestoreFileAction(Action):
    backup_id: str = Field(
        description="32-character backup ID returned by EVA's verified delete tool."
    )


class EVARestoreFileObservation(Observation):
    restored: bool
    backup_id: str
    sha256: str
    path: str
    message: str

    @property
    def to_llm_content(self) -> Sequence[TextContent]:
        return [TextContent(text=self.message)]


class EVARestoreFileExecutor(ToolExecutor[EVARestoreFileAction, EVARestoreFileObservation]):
    def __init__(self, workspace_root: str, backup_root: str, *, job_id: str, actor_id: str):
        if not isinstance(job_id, str) or not job_id or not isinstance(actor_id, str) or not actor_id.strip():
            raise ValueError("Authenticated agent job context is required for file audit.")
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        self.backup_root = Path(backup_root).expanduser().resolve(strict=True)
        self.job_id = job_id
        self.actor_id = actor_id.strip()

    def __call__(self, action: EVARestoreFileAction, conversation=None) -> EVARestoreFileObservation:
        backup_id = action.backup_id
        if not isinstance(backup_id, str) or not _BACKUP_ID.fullmatch(backup_id):
            raise ValueError("Restore requires a valid 32-character backup ID.")

        manifest_name = f"{backup_id}.json"
        backup_name = f"{backup_id}.backup"
        with SecureStorageDirectory(self.backup_root) as backup:
            manifest_bytes = backup.read_bytes(manifest_name, max_bytes=16 * 1024)
            try:
                manifest = json.loads(manifest_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Backup manifest is invalid.") from exc
            if not isinstance(manifest, dict):
                raise RuntimeError("Backup manifest is invalid.")
            relative = manifest.get("relative_path")
            digest = manifest.get("sha256")
            size = manifest.get("size_bytes")
            if (
                manifest.get("backup_id") != backup_id
                or not isinstance(manifest.get("created_by_job_id"), str)
                or not manifest.get("created_by_job_id")
                or manifest.get("created_by_actor_id") != self.actor_id
                or not isinstance(relative, str)
                or not relative
                or "\x00" in relative
                or relative.startswith(("/", "\\\\"))
                or "\\" in relative
                or ":" in relative
                or any(part in ("", ".", "..") for part in relative.split("/"))
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or not isinstance(size, int)
                or isinstance(size, bool)
                or size < 0
                or size > _MAX_RESTORE_BYTES
            ):
                raise RuntimeError("Backup manifest failed validation.")
            payload = backup.read_bytes(backup_name, max_bytes=_MAX_RESTORE_BYTES)
            actual_digest = hashlib.sha256(payload).hexdigest()
            if len(payload) != size or actual_digest != digest:
                raise RuntimeError("Backup integrity verification failed; restore aborted.")
            record_file_operation_audit(
                backup, operation="restore", backup_id=backup_id,
                sha256=digest, outcome="attempted",
                job_id=self.job_id, actor_id=self.actor_id,
            )

        # No-clobber atomic publication: an existing destination is never replaced.
        with SecureStorageDirectory(self.workspace_root) as destination:
            parent = "/".join(relative.split("/")[:-1])
            if parent:
                destination.ensure_directory_tree(parent)
            destination.atomic_write(relative, payload, replace=False)

        with SecureStorageDirectory(self.backup_root) as backup:
            record_file_operation_audit(
                backup, operation="restore", backup_id=backup_id,
                sha256=digest, outcome="completed",
                job_id=self.job_id, actor_id=self.actor_id,
            )

        return EVARestoreFileObservation(
            restored=True,
            backup_id=backup_id,
            sha256=digest,
            path=relative,
            message=f"File restored without overwriting an existing path. Backup ID: {backup_id}; SHA-256: {digest}.",
        )


class EVARestoreFileTool(ToolDefinition[EVARestoreFileAction, EVARestoreFileObservation]):
    """Restore one verified backup; requires EVA write permission and user approval."""

    @classmethod
    def create(cls, conv_state, **params):
        if set(params) != {"job_id", "actor_id"}:
            raise ValueError("EVA restore tool requires server-supplied job_id and actor_id.")
        job_id, actor_id = params["job_id"], params["actor_id"]
        if not isinstance(job_id, str) or not job_id or not isinstance(actor_id, str) or not actor_id.strip():
            raise ValueError("EVA restore tool requires authenticated job ownership.")
        workspace = Path(conv_state.workspace.working_dir).resolve(strict=True)
        configured_root = os.getenv("EVA_AGENT_DELETE_ROOT", "").strip()
        backup_root = os.getenv("EVA_AGENT_DELETE_BACKUP_ROOT", "").strip()
        if not configured_root or not backup_root:
            raise RuntimeError("EVA restore is disabled: configure both protected roots.")
        if Path(configured_root).expanduser().resolve(strict=True) != workspace:
            raise RuntimeError("EVA_AGENT_DELETE_ROOT must match the active agent workspace.")
        backup_candidate = Path(backup_root).expanduser().resolve(strict=True)
        try:
            common = os.path.commonpath([str(workspace), str(backup_candidate)])
            if os.path.normcase(common) == os.path.normcase(str(workspace)):
                raise RuntimeError("Delete backup root must be outside the active workspace.")
        except ValueError:
            pass
        return [
            cls(
                description=(
                    "Restore one file from a verified EVA delete backup using its backup ID. "
                    "Requires EVA write permission and explicit user approval. Existing files "
                    "are never overwritten; destination is fixed by the protected manifest."
                ),
                action_type=EVARestoreFileAction,
                observation_type=EVARestoreFileObservation,
                executor=EVARestoreFileExecutor(str(workspace), str(backup_candidate), job_id=job_id, actor_id=actor_id),
            )
        ]
