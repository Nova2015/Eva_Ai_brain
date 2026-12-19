"""Approved, verified snapshots of EVA's persistent Chroma directory.

This is a Chroma-only snapshot primitive. It does not include Governance
SQLite, source documents, or the process-local vectorless memory store.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from chroma_maintenance import chroma_write_lock

FORMAT = "eva-chroma-persistent-backup"
MANIFEST_VERSION = 1
MANIFEST_NAME = "manifest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _reject_symlink_components(path: Path) -> None:
    current = path
    while True:
        if current.is_symlink():
            raise ValueError(f"Symlink path component is not allowed: {current}")
        if current.parent == current:
            break
        current = current.parent


def _safe_relative_path(value: Any) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("Manifest artifact path is missing")
    raw_parts = value.split("/")
    pure = PurePosixPath(value)
    if (pure.is_absolute()
            or any(part in ("", ".", "..") for part in raw_parts)
            or ":" in raw_parts[0]):
        raise ValueError("Unsafe artifact path in Chroma manifest")
    if "\\" in value:
        raise ValueError("Unsafe artifact path separator in Chroma manifest")
    return Path(*pure.parts)


def _write_manifest(path: Path, manifest: dict) -> str:
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return hashlib.sha256(payload).hexdigest()


def _walk_regular_files(root: Path):
    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        for name in list(dirs):
            candidate = current_path / name
            if candidate.is_symlink() or not candidate.is_dir():
                raise ValueError(f"Chroma snapshot source contains a non-directory or symlink: {candidate}")
        for name in files:
            candidate = current_path / name
            if candidate.is_symlink() or not candidate.is_file():
                raise ValueError(f"Chroma snapshot source contains a non-regular file: {candidate}")
            yield candidate


def create_chroma_persistent_backup(
    chroma_dir: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    collection_name: str,
    actor_id: str,
    approved: bool = False,
    lock_timeout: float = 30.0,
) -> dict:
    """Copy a quiesced Chroma store into a new directory without overwriting."""
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if approved is not True:
        raise PermissionError("Explicit backup approval is required")
    if not isinstance(collection_name, str) or not collection_name.strip():
        raise ValueError("collection_name is required")

    source = Path(chroma_dir).expanduser().absolute()
    _reject_symlink_components(source)
    if not source.is_dir():
        raise FileNotFoundError(f"Chroma persistent directory does not exist: {source}")
    if not (source / "chroma.sqlite3").is_file():
        raise FileNotFoundError(f"Chroma SQLite database is missing: {source / 'chroma.sqlite3'}")

    target = Path(destination).expanduser().absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_components(target.parent)
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Backup destination already exists: {target}")
    try:
        common = os.path.commonpath((str(source), str(target)))
    except ValueError:
        # Different Windows drives cannot contain one another.
        common = None
    if common in (str(source), str(target)):
        raise ValueError("Backup destination and live Chroma directory must not contain one another")

    # The collection count and every copied byte are captured while all
    # service-managed writers are excluded by the same cross-process lock.
    with chroma_write_lock(source, timeout=lock_timeout):
        import chromadb
        chroma_version = importlib.metadata.version("chromadb")
        client = chromadb.PersistentClient(path=str(source))
        collection = client.get_collection(name=collection_name)
        collection_count = int(collection.count())

        backup_id = uuid.uuid4().hex
        staging = Path(tempfile.mkdtemp(
            prefix=f".{target.name}.incomplete-", dir=target.parent
        ))
        manifest_path = staging / MANIFEST_NAME
        manifest = {
            "format": FORMAT,
            "manifest_version": MANIFEST_VERSION,
            "backup_id": backup_id,
            "backup_type": "chroma_persistent_snapshot",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "complete": False,
            "approval": {"approved": True, "actor_id": actor_id.strip()},
            "source": {"directory_name": source.name},
            "chroma": {
                "collection_name": collection_name,
                "collection_count_at_snapshot": collection_count,
                "chromadb_version": chroma_version,
            },
            "quiescence": {
                "mechanism": "cross_process_atomic_directory_lock",
                "scope": "EVA ML Service Chroma writer paths using chroma_write_lock",
            },
            "artifact": {"files": [], "file_count": 0, "total_size_bytes": 0},
        }
        _write_manifest(manifest_path, manifest)

        files = []
        total_size = 0
        for source_file in _walk_regular_files(source):
            relative = source_file.relative_to(source)
            if relative.as_posix() in {MANIFEST_NAME, MANIFEST_NAME + ".tmp"}:
                raise ValueError("Chroma source uses a reserved backup manifest filename")
            target_file = staging / relative
            target_file.parent.mkdir(parents=True, exist_ok=True)
            before = source_file.stat()
            shutil.copy2(source_file, target_file)
            after = source_file.stat()
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (
                after.st_size, after.st_mtime_ns, after.st_ino
            ):
                raise RuntimeError(
                    f"Chroma source changed during snapshot: {relative.as_posix()}"
                )
            size = target_file.stat().st_size
            digest = _sha256(target_file)
            if size != before.st_size or digest != _sha256(source_file):
                raise RuntimeError(
                    f"Chroma snapshot verification failed: {relative.as_posix()}"
                )
            files.append({
                "path": relative.as_posix(),
                "size_bytes": size,
                "sha256": digest,
            })
            total_size += size

        if not files or not any(item["path"] == "chroma.sqlite3" for item in files):
            raise RuntimeError("Chroma snapshot is missing chroma.sqlite3")
        manifest["artifact"] = {
            "files": sorted(files, key=lambda item: item["path"]),
            "file_count": len(files),
            "total_size_bytes": total_size,
        }
        manifest["complete"] = True
        manifest_sha256 = _write_manifest(manifest_path, manifest)

        # Publish only after every file has been copied and independently hashed.
        os.rename(staging, target)
    return {
        "ok": True,
        "backup_type": "chroma_persistent_snapshot",
        "backup_id": backup_id,
        "backup_path": str(target),
        "manifest_path": str(target / MANIFEST_NAME),
        "manifest_sha256": manifest_sha256,
        "file_count": len(files),
        "total_size_bytes": total_size,
        "collection_name": collection_name,
        "collection_count": collection_count,
        "chromadb_version": chroma_version,
    }


def verify_chroma_persistent_backup(
    backup_path: str | os.PathLike[str],
    *,
    expected_manifest_sha256: str | None = None,
) -> dict:
    """Verify manifest identity, every file hash, and absence of extra files."""
    root = Path(backup_path).expanduser().absolute()
    _reject_symlink_components(root)
    if not root.is_dir():
        raise FileNotFoundError(f"Chroma backup directory not found: {root}")
    manifest_path = root / MANIFEST_NAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Chroma backup manifest is missing or unsafe")
    raw = manifest_path.read_bytes()
    manifest_sha256 = hashlib.sha256(raw).hexdigest()
    if expected_manifest_sha256 is not None and manifest_sha256 != expected_manifest_sha256:
        raise ValueError("Chroma manifest SHA-256 does not match the trusted digest")
    manifest = json.loads(raw.decode("utf-8"))
    if manifest.get("format") != FORMAT or manifest.get("manifest_version") != MANIFEST_VERSION:
        raise ValueError("Unsupported Chroma backup manifest format")
    if (manifest.get("backup_type") != "chroma_persistent_snapshot"
            or not isinstance(manifest.get("backup_id"), str)
            or not manifest.get("backup_id")):
        raise ValueError("Chroma backup identity metadata is invalid")
    if manifest.get("complete") is not True:
        raise ValueError("Chroma backup is incomplete")
    approval = manifest.get("approval") or {}
    if approval.get("approved") is not True or not approval.get("actor_id"):
        raise ValueError("Chroma backup approval metadata is invalid")

    artifact = manifest.get("artifact") or {}
    listed = artifact.get("files")
    if not isinstance(listed, list) or not listed:
        raise ValueError("Chroma backup file inventory is empty")
    expected_paths = set()
    total_size = 0
    for item in listed:
        if not isinstance(item, dict):
            raise ValueError("Invalid artifact entry in Chroma manifest")
        relative = _safe_relative_path(item.get("path"))
        digest_value = item.get("sha256")
        size_value = item.get("size_bytes")
        if (not isinstance(digest_value, str) or len(digest_value) != 64
                or any(char not in "0123456789abcdef" for char in digest_value)
                or not isinstance(size_value, int) or isinstance(size_value, bool)
                or size_value < 0):
            raise ValueError("Invalid artifact hash or size in Chroma manifest")
        key = relative.as_posix()
        if key in expected_paths:
            raise ValueError("Duplicate artifact path in Chroma manifest")
        expected_paths.add(key)
        file_path = root / relative
        _reject_symlink_components(file_path)
        if not file_path.is_file():
            raise ValueError(f"Chroma backup artifact is missing: {key}")
        size = file_path.stat().st_size
        if size != item.get("size_bytes") or _sha256(file_path) != item.get("sha256"):
            raise ValueError(f"Chroma backup artifact failed size/SHA-256 verification: {key}")
        total_size += size

    if "chroma.sqlite3" not in expected_paths:
        raise ValueError("Chroma backup does not contain chroma.sqlite3")
    actual_paths = {
        path.relative_to(root).as_posix()
        for path in _walk_regular_files(root)
        if path.relative_to(root).as_posix() != MANIFEST_NAME
    }
    if actual_paths != expected_paths:
        raise ValueError("Chroma backup contains unlisted or missing files")
    if artifact.get("file_count") != len(listed) or artifact.get("total_size_bytes") != total_size:
        raise ValueError("Chroma backup inventory totals do not match")
    chroma = manifest.get("chroma") or {}
    if not chroma.get("collection_name") or not chroma.get("chromadb_version"):
        raise ValueError("Chroma collection/version metadata is missing")
    return {
        "ok": True,
        "backup_id": manifest["backup_id"],
        "backup_type": manifest["backup_type"],
        "file_count": len(listed),
        "total_size_bytes": total_size,
        "collection_name": chroma["collection_name"],
        "collection_count": chroma.get("collection_count_at_snapshot"),
        "chromadb_version": chroma["chromadb_version"],
        "manifest_sha256": manifest_sha256,
    }


def restore_chroma_persistent_backup_to_staging(
    backup_path: str | os.PathLike[str],
    staging_directory: str | os.PathLike[str],
    *,
    actor_id: str,
    approved: bool = False,
    expected_manifest_sha256: str | None = None,
) -> dict:
    """Restore a verified Chroma snapshot into an isolated, new staging root.

    The restored Chroma store is opened and its configured collection is read
    from the staging copy. No live Chroma directory is opened or modified.
    """
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if approved is not True:
        raise PermissionError("Explicit restore approval is required")

    verification = verify_chroma_persistent_backup(
        backup_path, expected_manifest_sha256=expected_manifest_sha256
    )
    source_root = Path(backup_path).expanduser().absolute()
    target_input = Path(staging_directory).expanduser()
    if target_input.name in {"", ".", ".."}:
        raise ValueError("A staging directory name is required")
    target_parent_input = target_input.parent.absolute()
    _reject_symlink_components(target_parent_input)
    target_parent = target_parent_input.resolve(strict=True)
    if not target_parent.is_dir():
        raise ValueError("Staging parent must be an existing directory")
    target = target_parent / target_input.name
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Staging destination already exists: {target}")
    try:
        common = os.path.commonpath((str(source_root), str(target)))
    except ValueError:
        common = None
    if common in (str(source_root), str(target)):
        raise ValueError("Chroma backup and staging destination must not contain one another")

    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-", dir=target_parent))
    reserved = False
    try:
        restored_store = staging / "chroma"
        shutil.copytree(source_root, restored_store, symlinks=False)
        staged_verification = verify_chroma_persistent_backup(
            restored_store, expected_manifest_sha256=verification["manifest_sha256"]
        )

        import chromadb
        client = chromadb.PersistentClient(path=str(restored_store))
        collection = client.get_collection(name=staged_verification["collection_name"])
        restored_count = int(collection.count())
        expected_count = staged_verification["collection_count"]
        if restored_count != expected_count:
            raise RuntimeError(
                "Staged Chroma collection count differs from the snapshot manifest"
            )

        report = {
            "format": "eva-chroma-restore-staging",
            "restore_version": 1,
            "complete": True,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "actor_id": actor_id.strip(),
            "source_backup_id": verification["backup_id"],
            "chroma": {
                "collection_name": staged_verification["collection_name"],
                "collection_count": restored_count,
                "chromadb_version": staged_verification["chromadb_version"],
            },
            "artifact": {
                "path": "chroma",
                "file_count": staged_verification["file_count"],
                "total_size_bytes": staged_verification["total_size_bytes"],
                "manifest_sha256": staged_verification["manifest_sha256"],
            },
            "cutover_performed": False,
            "live_chroma_modified": False,
        }
        (staging / "restore_report.json").write_text(
            json.dumps(report, sort_keys=True, separators=(",", ":")) + "\\n",
            encoding="utf-8",
        )

        # Reserve the final name atomically; never replace an existing directory.
        os.mkdir(target, mode=0o700)
        reserved = True
        marker = target / ".restore_incomplete"
        marker.write_text("Restore publication incomplete\\n", encoding="utf-8")
        for child in staging.iterdir():
            os.rename(child, target / child.name)
        marker.unlink()
        shutil.rmtree(staging, ignore_errors=True)
        return {
            "ok": True,
            "restore_type": "chroma_persistent_staging",
            "staging_path": str(target),
            "report": report,
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if reserved:
            shutil.rmtree(target, ignore_errors=True)
        raise
