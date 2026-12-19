"""Coordinated, non-destructive manifest for a complete DLM recovery point.

The manifest references existing immutable backup artifacts; it never copies,
moves, restores, registers, or cuts over live EVA data.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from src.data_governance.backup import verify_governance_database_backup
from src.data_governance.source_backup import verify_governed_source_file_backup

FORMAT = "eva-dlm-coordinated-recovery"
MANIFEST_VERSION = 1


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _safe_relative(value: Any) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("Recovery component path is missing")
    pure = PurePosixPath(value)
    if pure.is_absolute() or "\\" in value or any(p in {"", ".", ".."} for p in value.split("/")):
        raise ValueError("Recovery component path is unsafe")
    if ":" in value.split("/")[0]:
        raise ValueError("Recovery component path is unsafe")
    return Path(*pure.parts)


def _reject_symlinks(path: Path) -> None:
    current = path
    while True:
        if current.is_symlink():
            raise ValueError(f"Symlink path component is not allowed: {current}")
        if current.parent == current:
            break
        current = current.parent


def _relative_component(path: str | os.PathLike[str], root: Path) -> str:
    candidate = Path(path).expanduser().absolute()
    _reject_symlinks(candidate)
    resolved = candidate.resolve(strict=True)
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("All recovery components must be inside the manifest directory tree") from exc
    if relative == Path("."):
        raise ValueError("Recovery component cannot be the manifest root")
    return relative.as_posix()


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid component manifest: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Component manifest root must be an object: {path}")
    return value


def create_coordinated_recovery_manifest(
    manifest_path: str | os.PathLike[str],
    *,
    governance_backup_path: str | os.PathLike[str],
    governed_source_backup_directories: Iterable[str | os.PathLike[str]],
    chroma_backup_directory: str | os.PathLike[str],
    actor_id: str,
    approved: bool = False,
) -> dict[str, Any]:
    """Create a no-overwrite manifest referencing verified existing backups.

    All referenced backup artifacts must already reside below the manifest's
    parent directory. At least one governed source backup is required.
    """
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if approved is not True:
        raise PermissionError("Explicit coordinated recovery approval is required")

    requested = Path(manifest_path).expanduser()
    if requested.name in {"", ".", ".."}:
        raise ValueError("A recovery manifest filename is required")
    _reject_symlinks(requested.parent.absolute())
    root = requested.parent.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Recovery manifest parent must be an existing directory")
    target = root / requested.name
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Recovery manifest already exists: {target}")

    source_dirs = list(governed_source_backup_directories)
    if not source_dirs:
        raise ValueError("At least one governed source backup is required")

    governance_relative = _relative_component(governance_backup_path, root)
    chroma_relative = _relative_component(chroma_backup_directory, root)
    source_relatives = [_relative_component(item, root) for item in source_dirs]
    all_paths = [governance_relative, chroma_relative, *source_relatives]
    if len(set(all_paths)) != len(all_paths):
        raise ValueError("Recovery components must use unique paths")

    governance = verify_governance_database_backup(root / governance_relative)
    governance_manifest = _read_json(Path(governance["manifest_path"]))
    chroma_root = root / chroma_relative
    # Import from the service module so the manifest uses the same canonical verifier.
    from chroma_backup import verify_chroma_persistent_backup
    chroma = verify_chroma_persistent_backup(chroma_root)

    sources = []
    seen_data_ids: set[str] = set()
    seen_backup_ids: set[str] = {governance["backup_id"], chroma["backup_id"]}
    for relative in source_relatives:
        verification = verify_governed_source_file_backup(root / relative)
        if verification["data_id"] in seen_data_ids:
            raise ValueError("Duplicate governed Data ID in coordinated recovery")
        if verification["backup_id"] in seen_backup_ids:
            raise ValueError("Duplicate backup ID in coordinated recovery")
        seen_data_ids.add(verification["data_id"])
        seen_backup_ids.add(verification["backup_id"])
        sources.append({
            "path": relative,
            "backup_id": verification["backup_id"],
            "manifest_sha256": verification["manifest_sha256"],
            "data_id": verification["data_id"],
            "version": verification["version"],
            "artifact_sha256": verification["sha256"],
            "size_bytes": verification["size_bytes"],
        })

    if governance["backup_id"] in {item["backup_id"] for item in sources}:
        raise ValueError("Duplicate backup ID in coordinated recovery")

    manifest = {
        "format": FORMAT,
        "manifest_version": MANIFEST_VERSION,
        "recovery_id": uuid.uuid4().hex,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "complete": True,
        "approval": {"approved": True, "actor_id": actor_id.strip()},
        "consistency": {
            "type": "verified_component_set_not_atomic_global_snapshot",
            "note": "Each component was independently verified; this manifest does not quiesce all EVA writers together.",
        },
        "components": {
            "governance": {
                "path": governance_relative,
                "backup_id": governance["backup_id"],
                "manifest_sha256": governance["manifest_sha256"],
                "artifact_sha256": governance["sha256"],
                "size_bytes": governance["size_bytes"],
            },
            "governed_sources": sorted(sources, key=lambda item: item["data_id"]),
            "chroma": {
                "path": chroma_relative,
                "backup_id": chroma["backup_id"],
                "manifest_sha256": chroma["manifest_sha256"],
                "collection_name": chroma["collection_name"],
                "collection_count": chroma["collection_count"],
                "file_count": chroma["file_count"],
                "total_size_bytes": chroma["total_size_bytes"],
            },
        },
    }
    payload = (json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.partial")
    try:
        with temporary.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "ok": True,
        "recovery_id": manifest["recovery_id"],
        "manifest_path": str(target),
        "manifest_sha256": _sha256_bytes(payload),
        "source_count": len(sources),
        "governance_backup_id": governance["backup_id"],
        "chroma_backup_id": chroma["backup_id"],
    }


def verify_coordinated_recovery_manifest(
    manifest_path: str | os.PathLike[str],
    *,
    expected_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    """Re-verify every referenced component and the coordinated manifest."""
    input_path = Path(manifest_path).expanduser()
    _reject_symlinks(input_path.absolute())
    path = input_path.resolve(strict=True)
    if not path.is_file():
        raise ValueError("Recovery manifest must be a regular file")
    raw = path.read_bytes()
    digest = _sha256_bytes(raw)
    if expected_manifest_sha256 is not None and (
        not isinstance(expected_manifest_sha256, str)
        or len(expected_manifest_sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in expected_manifest_sha256.lower())
        or digest != expected_manifest_sha256.lower()
    ):
        raise ValueError("Recovery manifest SHA-256 does not match trusted digest")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Recovery manifest is not valid UTF-8 JSON") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ValueError("Unsupported coordinated recovery manifest")
    if manifest.get("manifest_version") != MANIFEST_VERSION or manifest.get("complete") is not True:
        raise ValueError("Unsupported or incomplete coordinated recovery manifest")
    approval = manifest.get("approval")
    if not isinstance(approval, dict) or approval.get("approved") is not True or not isinstance(approval.get("actor_id"), str) or not approval["actor_id"].strip():
        raise ValueError("Coordinated recovery approval metadata is invalid")
    components = manifest.get("components")
    if not isinstance(components, dict):
        raise ValueError("Coordinated recovery components are missing")
    governance = components.get("governance")
    chroma = components.get("chroma")
    sources = components.get("governed_sources")
    if not isinstance(governance, dict) or not isinstance(chroma, dict) or not isinstance(sources, list) or not sources:
        raise ValueError("Coordinated recovery requires Governance, source, and Chroma components")

    root = path.parent
    def resolve_component(entry: dict[str, Any]) -> Path:
        relative = _safe_relative(entry.get("path"))
        candidate = root / relative
        _reject_symlinks(candidate)
        resolved = candidate.resolve(strict=True)
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("Recovery component escapes manifest directory") from exc
        return resolved

    governance_path = resolve_component(governance)
    governance_result = verify_governance_database_backup(
        governance_path, expected_manifest_sha256=governance.get("manifest_sha256")
    )
    if governance_result["backup_id"] != governance.get("backup_id") or governance_result["sha256"] != governance.get("artifact_sha256") or governance_result["size_bytes"] != governance.get("size_bytes"):
        raise ValueError("Governance recovery component identity mismatch")

    from chroma_backup import verify_chroma_persistent_backup
    chroma_path = resolve_component(chroma)
    chroma_result = verify_chroma_persistent_backup(
        chroma_path, expected_manifest_sha256=chroma.get("manifest_sha256")
    )
    if chroma_result["backup_id"] != chroma.get("backup_id") or chroma_result["collection_name"] != chroma.get("collection_name") or chroma_result["collection_count"] != chroma.get("collection_count"):
        raise ValueError("Chroma recovery component identity mismatch")

    seen_data_ids: set[str] = set()
    seen_backup_ids = {governance_result["backup_id"], chroma_result["backup_id"]}
    verified_sources = []
    for entry in sources:
        if not isinstance(entry, dict):
            raise ValueError("Invalid governed source recovery entry")
        source_path = resolve_component(entry)
        result = verify_governed_source_file_backup(
            source_path, expected_manifest_sha256=entry.get("manifest_sha256")
        )
        if (result["backup_id"] != entry.get("backup_id")
                or result["data_id"] != entry.get("data_id")
                or result["version"] != entry.get("version")
                or result["sha256"] != entry.get("artifact_sha256")
                or result["size_bytes"] != entry.get("size_bytes")):
            raise ValueError("Governed source recovery component identity mismatch")
        if result["data_id"] in seen_data_ids or result["backup_id"] in seen_backup_ids:
            raise ValueError("Duplicate governed source identity in recovery manifest")
        seen_data_ids.add(result["data_id"])
        seen_backup_ids.add(result["backup_id"])
        verified_sources.append(result)

    if manifest.get("consistency", {}).get("type") != "verified_component_set_not_atomic_global_snapshot":
        raise ValueError("Recovery consistency declaration is missing or unsupported")
    return {
        "ok": True,
        "recovery_id": manifest.get("recovery_id"),
        "manifest_sha256": digest,
        "actor_id": approval["actor_id"],
        "governance": governance_result,
        "governed_source_count": len(verified_sources),
        "governed_sources": verified_sources,
        "chroma": chroma_result,
        "live_cutover_performed": False,
    }
