"""Coordinated, staging-only DLM recovery orchestration.

All manifest components are verified before any restore starts. Component
restores are isolated beneath one temporary root; the root is published only
when every component and the aggregate report are complete.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .recovery_manifest import verify_coordinated_recovery_manifest
from .restore import (
    restore_governance_database_to_staging,
    restore_governed_source_file_to_staging,
)


def _require_approval(actor_id: str, approved: bool) -> str:
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if approved is not True:
        raise PermissionError("Explicit coordinated restore approval is required")
    return actor_id.strip()


def _reject_symlinks(path: Path) -> None:
    current = path
    while True:
        if current.is_symlink():
            raise ValueError(f"Symlink path component is not allowed: {current}")
        if current.parent == current:
            break
        current = current.parent


def restore_coordinated_recovery_to_staging(
    manifest_path: str | os.PathLike[str],
    staging_directory: str | os.PathLike[str],
    *,
    actor_id: str,
    approved: bool = False,
    expected_manifest_sha256: str | None = None,
) -> dict:
    """Stage Governance, all governed sources, and Chroma beneath one root.

    This function never performs live cutover, Governance registration, or
    mutation of live source/Chroma/Governance paths.
    """
    actor = _require_approval(actor_id, approved)

    # Critical ordering: integrity-check every referenced artifact before
    # creating a staging directory or copying any component.
    verified = verify_coordinated_recovery_manifest(
        manifest_path, expected_manifest_sha256=expected_manifest_sha256
    )
    manifest_file = Path(manifest_path).expanduser().resolve(strict=True)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    components = manifest["components"]
    root = manifest_file.parent

    def component_path(entry: dict) -> Path:
        candidate = (root / entry["path"]).resolve(strict=True)
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("Recovery component escapes manifest directory") from exc
        _reject_symlinks(candidate)
        return candidate

    governance_backup = component_path(components["governance"])
    chroma_backup = component_path(components["chroma"])
    source_backups = [
        (entry, component_path(entry))
        for entry in components["governed_sources"]
    ]

    requested = Path(staging_directory).expanduser()
    if requested.name in {"", ".", ".."}:
        raise ValueError("A staging directory name is required")
    parent_input = requested.parent.absolute()
    _reject_symlinks(parent_input)
    parent = parent_input.resolve(strict=True)
    if not parent.is_dir():
        raise ValueError("Staging parent must be an existing directory")
    target = parent / requested.name
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Staging destination already exists: {target}")

    # Neither the recovery output nor its parent may overlap the source
    # component tree; otherwise a restore could recursively copy its inputs.
    for source in [governance_backup, chroma_backup, *(p for _, p in source_backups)]:
        if source == target or source.is_relative_to(target) or target.is_relative_to(source):
            raise ValueError("Recovery staging destination overlaps a backup component")

    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.recovery-", dir=parent))
    reserved = False
    try:
        governance_result = restore_governance_database_to_staging(
            governance_backup,
            staging / "governance",
            actor_id=actor,
            approved=True,
            expected_manifest_sha256=components["governance"]["manifest_sha256"],
        )

        source_results = []
        (staging / "governed_sources").mkdir(mode=0o700)
        for index, (entry, backup) in enumerate(source_backups):
            # Use an ordinal directory rather than an untrusted Data ID.
            source_results.append(
                restore_governed_source_file_to_staging(
                    backup,
                    staging / "governed_sources" / f"source-{index:04d}",
                    actor_id=actor,
                    approved=True,
                    expected_manifest_sha256=entry["manifest_sha256"],
                )
            )

        from chroma_backup import restore_chroma_persistent_backup_to_staging
        chroma_result = restore_chroma_persistent_backup_to_staging(
            chroma_backup,
            staging / "chroma",
            actor_id=actor,
            approved=True,
            expected_manifest_sha256=components["chroma"]["manifest_sha256"],
        )

        report = {
            "format": "eva-dlm-coordinated-restore-staging",
            "restore_version": 1,
            "complete": True,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "recovery_id": verified["recovery_id"],
            "manifest_sha256": verified["manifest_sha256"],
            "actor_id": actor,
            "components": {
                "governance": governance_result["report"],
                "governed_sources": [item["report"] for item in source_results],
                "chroma": chroma_result["report"],
            },
            "governed_source_count": len(source_results),
            "live_cutover_performed": False,
            "live_governance_modified": False,
            "live_sources_modified": False,
            "live_chroma_modified": False,
            "governance_registration_performed": False,
        }
        (staging / "recovery_report.json").write_text(
            json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

        # Publish only the fully verified aggregate. Reserve the destination
        # without replacing anything; the marker makes a crash detectable.
        os.mkdir(target, mode=0o700)
        reserved = True
        marker = target / ".restore_incomplete"
        marker.write_text("Coordinated restore publication incomplete\n", encoding="utf-8")
        for child in staging.iterdir():
            os.rename(child, target / child.name)
        marker.unlink()
        shutil.rmtree(staging, ignore_errors=True)
        return {
            "ok": True,
            "staging_path": str(target),
            "recovery_id": verified["recovery_id"],
            "governed_source_count": len(source_results),
            "live_cutover_performed": False,
            "report": report,
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if reserved:
            shutil.rmtree(target, ignore_errors=True)
        raise
