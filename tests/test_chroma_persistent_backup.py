import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1] / "eva-ml-service"
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import chroma_backup
from chroma_backup import (
    create_chroma_persistent_backup,
    verify_chroma_persistent_backup,
    restore_chroma_persistent_backup_to_staging,
)
from chroma_maintenance import chroma_lock_path, chroma_write_lock


def _fake_chromadb(monkeypatch, *, count=7):
    client = SimpleNamespace(
        get_collection=lambda name: SimpleNamespace(count=lambda: count)
    )
    monkeypatch.setitem(
        sys.modules, "chromadb",
        SimpleNamespace(PersistentClient=lambda **kwargs: client),
    )
    monkeypatch.setattr(chroma_backup.importlib.metadata, "version", lambda name: "0.5.3")


def _source(tmp_path):
    root = tmp_path / "chroma"
    (root / "segments" / "segment-1").mkdir(parents=True)
    (root / "chroma.sqlite3").write_bytes(b"test chroma sqlite bytes")
    (root / "segments" / "segment-1" / "data.bin").write_bytes(b"vector segment bytes")
    return root


def _create(source, destination, **overrides):
    args = {
        "chroma_dir": source,
        "destination": destination,
        "collection_name": "eva_knowledge_local",
        "actor_id": "operator-1",
        "approved": True,
    }
    args.update(overrides)
    return create_chroma_persistent_backup(**args)


def test_chroma_backup_copies_hashes_and_verifies_every_file(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch, count=19)
    source = _source(tmp_path)
    destination = tmp_path / "backups" / "snapshot-1"

    result = _create(source, destination)

    assert result["ok"] is True
    assert result["backup_type"] == "chroma_persistent_snapshot"
    assert result["collection_name"] == "eva_knowledge_local"
    assert result["collection_count"] == 19
    assert result["chromadb_version"] == "0.5.3"
    assert (destination / "chroma.sqlite3").read_bytes() == (source / "chroma.sqlite3").read_bytes()
    manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is True
    assert manifest["approval"] == {"approved": True, "actor_id": "operator-1"}
    assert manifest["quiescence"]["mechanism"] == "cross_process_atomic_directory_lock"
    assert manifest["artifact"]["file_count"] == 2

    verified = verify_chroma_persistent_backup(
        destination, expected_manifest_sha256=result["manifest_sha256"]
    )
    assert verified["ok"] is True
    assert verified["file_count"] == 2
    assert verified["manifest_sha256"] == result["manifest_sha256"]


def test_chroma_backup_requires_actor_and_explicit_approval(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    destination = tmp_path / "backup"

    with pytest.raises(ValueError, match="actor_id"):
        _create(source, destination, actor_id="")
    with pytest.raises(PermissionError, match="approval"):
        _create(source, destination, approved=False)
    assert not destination.exists()


def test_chroma_backup_never_overwrites_destination(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    destination = tmp_path / "backup"
    destination.mkdir()
    marker = destination / "keep.txt"
    marker.write_text("keep", encoding="utf-8")

    with pytest.raises(FileExistsError):
        _create(source, destination)
    assert marker.read_text(encoding="utf-8") == "keep"


def test_chroma_backup_rejects_symlinked_source(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    linked = tmp_path / "linked-chroma"
    linked.symlink_to(source, target_is_directory=True)

    with pytest.raises(ValueError, match="Symlink"):
        _create(linked, tmp_path / "backup")


def test_chroma_backup_rejects_destination_inside_live_store(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)

    with pytest.raises(ValueError, match="must not contain one another"):
        _create(source, source / "backup")


def test_chroma_backup_failure_keeps_incomplete_staging_manifest(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)

    def fail_copy(*args, **kwargs):
        raise OSError("simulated copy failure")

    monkeypatch.setattr(chroma_backup.shutil, "copy2", fail_copy)
    with pytest.raises(OSError, match="simulated copy failure"):
        _create(source, tmp_path / "backup")

    assert not (tmp_path / "backup").exists()
    incomplete = list(tmp_path.glob(".backup.incomplete-*"))
    assert len(incomplete) == 1
    manifest = json.loads((incomplete[0] / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["complete"] is False
    assert not chroma_lock_path(source).exists()


def test_chroma_backup_verification_rejects_artifact_tampering(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    result = _create(source, tmp_path / "backup")
    (Path(result["backup_path"]) / "segments" / "segment-1" / "data.bin").write_bytes(b"tampered")

    with pytest.raises(ValueError, match="size/SHA-256"):
        verify_chroma_persistent_backup(result["backup_path"])


def test_chroma_backup_verification_rejects_manifest_tampering(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    result = _create(source, tmp_path / "backup")
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["approval"]["actor_id"] = "forged"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="trusted digest"):
        verify_chroma_persistent_backup(
            result["backup_path"], expected_manifest_sha256=result["manifest_sha256"]
        )


def test_chroma_backup_verification_rejects_incomplete_manifest(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    result = _create(source, tmp_path / "backup")
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["complete"] = False
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="trusted digest|incomplete"):
        verify_chroma_persistent_backup(result["backup_path"])


def test_chroma_lock_excludes_another_writer_and_backup(tmp_path):
    source = _source(tmp_path)
    with chroma_write_lock(source, timeout=0.1):
        with pytest.raises(TimeoutError, match="maintenance lock is held"):
            with chroma_write_lock(source, timeout=0.01):
                pass
    assert not chroma_lock_path(source).exists()


def test_service_chroma_add_is_guarded_by_shared_lock():
    source = (SERVICE_DIR / "hybrid_rag_v2.py").read_text(encoding="utf-8")
    assert "from chroma_maintenance import chroma_write_lock" in source
    assert "with chroma_write_lock(CHROMA_DIR):" in source



def test_chroma_backup_verification_rejects_path_traversal(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    result = _create(source, tmp_path / "backup")
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifact"]["files"][0]["path"] = "../outside.bin"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="Unsafe artifact path"):
        verify_chroma_persistent_backup(result["backup_path"])


def test_chroma_backup_verification_rejects_unlisted_extra_file(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    result = _create(source, tmp_path / "backup")
    (Path(result["backup_path"]) / "unexpected.bin").write_bytes(b"extra")

    with pytest.raises(ValueError, match="unlisted or missing"):
        verify_chroma_persistent_backup(result["backup_path"])



def test_chroma_restore_copies_verified_store_and_opens_staged_collection(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch, count=19)
    source = _source(tmp_path)
    backup = tmp_path / "backup"
    backup_result = _create(source, backup)
    restore_parent = tmp_path / "restore"
    restore_parent.mkdir()
    destination = restore_parent / "chroma-stage"

    result = restore_chroma_persistent_backup_to_staging(
        backup, destination, actor_id="operator-1", approved=True,
        expected_manifest_sha256=backup_result["manifest_sha256"],
    )

    assert result["ok"] is True
    assert result["restore_type"] == "chroma_persistent_staging"
    assert result["report"]["cutover_performed"] is False
    assert result["report"]["live_chroma_modified"] is False
    assert (destination / "chroma" / "chroma.sqlite3").read_bytes() == (
        source / "chroma.sqlite3"
    ).read_bytes()
    assert result["report"]["chroma"]["collection_count"] == 19
    assert not (destination / ".restore_incomplete").exists()


def test_chroma_restore_requires_approval_and_never_overwrites(tmp_path, monkeypatch):
    _fake_chromadb(monkeypatch)
    source = _source(tmp_path)
    backup = tmp_path / "backup"
    _create(source, backup)
    destination = tmp_path / "restore-stage"

    with pytest.raises(PermissionError, match="approval"):
        restore_chroma_persistent_backup_to_staging(
            backup, destination, actor_id="operator-1", approved=False,
        )
    destination.mkdir()
    marker = destination / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        restore_chroma_persistent_backup_to_staging(
            backup, destination, actor_id="operator-1", approved=True,
        )
    assert marker.read_text(encoding="utf-8") == "keep"


def test_chroma_restore_rejects_collection_count_mismatch_and_cleans_staging(
    tmp_path, monkeypatch,
):
    _fake_chromadb(monkeypatch, count=19)
    source = _source(tmp_path)
    backup = tmp_path / "backup"
    _create(source, backup)

    monkeypatch.setitem(
        sys.modules, "chromadb",
        SimpleNamespace(
            PersistentClient=lambda **kwargs: SimpleNamespace(
                get_collection=lambda name: SimpleNamespace(count=lambda: 20)
            )
        ),
    )
    destination = tmp_path / "restore-stage"
    with pytest.raises(RuntimeError, match="collection count"):
        restore_chroma_persistent_backup_to_staging(
            backup, destination, actor_id="operator-1", approved=True,
        )
    assert not destination.exists()
    assert list(tmp_path.glob(".restore-stage.restore-*")) == []
