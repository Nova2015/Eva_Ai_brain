"""Approval-gated, reversible-before-delete file removal for EVA workspaces.

The tool is disabled unless both roots are explicitly configured. The workspace
must pass the native secure-filesystem backend's ownership/ACL checks. Each file
is backed up into a separate private root before identity-checked deletion.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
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


_MAX_DELETE_BACKUP_BYTES = 64 * 1024 * 1024


class EVADeleteFileAction(Action):
    path: str = Field(
        description=(
            "Workspace-relative path to one regular file. Directories, absolute "
            "paths, traversal, and symbolic links are not supported."
        )
    )


class EVADeleteFileObservation(Observation):
    deleted: bool
    backup_id: str
    sha256: str
    message: str

    @property
    def to_llm_content(self) -> Sequence[TextContent]:
        return [TextContent(text=self.message)]


class EVADeleteFileExecutor(ToolExecutor[EVADeleteFileAction, EVADeleteFileObservation]):
    def __init__(self, workspace_root: str, backup_root: str, *, job_id: str, actor_id: str):
        if not isinstance(job_id, str) or not job_id or not isinstance(actor_id, str) or not actor_id.strip():
            raise ValueError("Authenticated agent job context is required for file audit.")
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        self.backup_root = Path(backup_root).expanduser().absolute()
        self.job_id = job_id
        self.actor_id = actor_id.strip()

    def __call__(self, action: EVADeleteFileAction, conversation=None) -> EVADeleteFileObservation:
        raw_path = action.path
        if (
            not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path
            or raw_path.startswith(("/", "\\\\"))
            or "\\" in raw_path or ":" in raw_path
        ):
            raise ValueError("Delete path must be a safe workspace-relative path.")
        parts = raw_path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError("Delete path traversal or empty component rejected.")

        relative = "/".join(parts)
        backup_id = uuid.uuid4().hex
        backup_relative = f"{backup_id}.backup"
        manifest_relative = f"{backup_id}.json"

        # Both roots are opened using pinned native handles; no path-based
        # fallback is permitted when the secure backend is unavailable.
        with SecureStorageDirectory(self.workspace_root) as source:
            before = source.file_identity(relative)
            payload = source.read_bytes(relative, max_bytes=_MAX_DELETE_BACKUP_BYTES)
            after = source.file_identity(relative)
            if before != after:
                raise RuntimeError("File identity changed while preparing its backup.")
            digest = hashlib.sha256(payload).hexdigest()

            with SecureStorageDirectory(self.backup_root, create_missing=True) as backup:
                backup.atomic_write(backup_relative, payload, replace=False)
                backed_up = backup.read_bytes(
                    backup_relative, max_bytes=_MAX_DELETE_BACKUP_BYTES
                )
                if hashlib.sha256(backed_up).hexdigest() != digest:
                    raise RuntimeError("Backup verification failed; source file was not deleted.")
                manifest = {
                    "backup_id": backup_id,
                    "relative_path": relative,
                    "sha256": digest,
                    "size_bytes": len(payload),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "created_by_job_id": self.job_id,
                    "created_by_actor_id": self.actor_id,
                }
                backup.atomic_write(
                    manifest_relative,
                    json.dumps(manifest, sort_keys=True).encode("utf-8"),
                    replace=False,
                )
                record_file_operation_audit(
                    backup, operation="delete", backup_id=backup_id,
                    sha256=digest, outcome="attempted",
                    job_id=self.job_id, actor_id=self.actor_id,
                )

            # Delete only the exact object whose bytes were backed up. If a
            # symlink/reparse point or replacement races this operation, the
            # secure backend rejects it and the backup remains recoverable.
            source.delete_file(relative, expected_identity=before, expected_sha256=digest)

        with SecureStorageDirectory(self.backup_root) as backup:
            record_file_operation_audit(
                backup, operation="delete", backup_id=backup_id,
                sha256=digest, outcome="completed",
                job_id=self.job_id, actor_id=self.actor_id,
            )

        return EVADeleteFileObservation(
            deleted=True,
            backup_id=backup_id,
            sha256=digest,
            message=(
                f"File deleted after verified backup. Backup ID: {backup_id}; "
                f"SHA-256: {digest}."
            ),
        )


class EVADeleteFileTool(ToolDefinition[EVADeleteFileAction, EVADeleteFileObservation]):
    """Delete one workspace file only after EVA permission and approval gates."""

    @classmethod
    def create(cls, conv_state, **params):
        if set(params) != {"job_id", "actor_id"}:
            raise ValueError("EVA delete tool requires server-supplied job_id and actor_id.")
        job_id, actor_id = params["job_id"], params["actor_id"]
        if not isinstance(job_id, str) or not job_id or not isinstance(actor_id, str) or not actor_id.strip():
            raise ValueError("EVA delete tool requires authenticated job ownership.")
        workspace = Path(conv_state.workspace.working_dir).resolve(strict=True)
        configured_root = os.getenv("EVA_AGENT_DELETE_ROOT", "").strip()
        backup_root = os.getenv("EVA_AGENT_DELETE_BACKUP_ROOT", "").strip()
        if not configured_root or not backup_root:
            raise RuntimeError(
                "EVA delete is disabled: configure both protected delete roots."
            )
        if Path(configured_root).expanduser().resolve(strict=True) != workspace:
            raise RuntimeError(
                "EVA_AGENT_DELETE_ROOT must match the active agent workspace."
            )
        backup_candidate = Path(backup_root).expanduser().resolve(strict=False)
        try:
            common = os.path.commonpath([str(workspace), str(backup_candidate)])
            if os.path.normcase(common) == os.path.normcase(str(workspace)):
                raise RuntimeError("Delete backup root must be outside the active workspace.")
        except ValueError:
            pass
        return [
            cls(
                description=(
                    "Delete one regular file inside the configured workspace. "
                    "Requires EVA delete permission and explicit user approval. "
                    "A verified backup is created in the separate protected backup "
                    "root before identity-checked deletion. Directories are not supported."
                ),
                action_type=EVADeleteFileAction,
                observation_type=EVADeleteFileObservation,
                executor=EVADeleteFileExecutor(str(workspace), backup_root, job_id=job_id, actor_id=actor_id),
            )
        ]
