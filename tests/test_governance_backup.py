from pathlib import Path
import json
import sqlite3

import pytest

from src.data_governance.backup import (
    create_governance_database_backup,
    verify_governance_database_backup,
)
from src.data_governance import register_import


def _register_one_record(tmp_path, monkeypatch):
    db = tmp_path / "governance.db"
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(db))
    source = tmp_path / "part.txt"
    source.write_text("governed data", encoding="utf-8")
    record = register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )
    return db, record


def test_governance_backup_requires_actor_and_explicit_approval(tmp_path, monkeypatch):
    db, _record = _register_one_record(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="actor_id"):
        create_governance_database_backup(
            tmp_path / "backup.db", actor_id="", approved=True,
        )
    with pytest.raises(PermissionError, match="approval"):
        create_governance_database_backup(
            tmp_path / "backup.db", actor_id="owner-1", approved=False,
        )
    assert db.exists()
    assert not (tmp_path / "backup.db").exists()
    assert not (tmp_path / "backup.db.manifest.json").exists()


def test_governance_backup_creates_manifest_and_verified_sqlite_snapshot(
    tmp_path, monkeypatch,
):
    db, record = _register_one_record(tmp_path, monkeypatch)
    before = db.read_bytes()
    destination = tmp_path / "backups" / "governance.snapshot.db"
    destination.parent.mkdir()

    result = create_governance_database_backup(
        destination, actor_id="owner-1", approved=True,
    )

    manifest_path = destination.with_name(destination.name + ".manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert result["ok"] is True
    assert result["backup_type"] == "governance_sqlite_only"
    assert result["integrity_check"] == "ok"
    assert result["data_item_count"] == 1
    assert result["size_bytes"] == destination.stat().st_size
    assert len(result["sha256"]) == 64
    assert result["manifest_path"] == str(manifest_path)
    assert manifest["format"] == "eva-governance-sqlite-backup"
    assert manifest["manifest_version"] == 1
    assert manifest["complete"] is True
    assert manifest["approval"] == {"approved": True, "actor_id": "owner-1"}
    assert manifest["artifact"]["sha256"] == result["sha256"]
    assert db.read_bytes() == before

    restored = sqlite3.connect(destination)
    try:
        assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        row = restored.execute(
            "SELECT data_id, sha256 FROM data_items"
        ).fetchone()
        assert row == (record["data_id"], record["sha256"])
    finally:
        restored.close()

    verified = verify_governance_database_backup(
        destination, expected_manifest_sha256=result["manifest_sha256"],
    )
    assert verified["ok"] is True
    assert verified["sha256"] == result["sha256"]
    assert verified["backup_id"] == result["backup_id"]


def test_governance_backup_never_overwrites_existing_destination_or_manifest(
    tmp_path, monkeypatch,
):
    _register_one_record(tmp_path, monkeypatch)
    destination = tmp_path / "existing.db"
    destination.write_bytes(b"keep me")

    with pytest.raises(FileExistsError):
        create_governance_database_backup(
            destination, actor_id="owner-1", approved=True,
        )
    assert destination.read_bytes() == b"keep me"

    other = tmp_path / "manifest-collision.db"
    manifest = other.with_name(other.name + ".manifest.json")
    manifest.write_text("preserve", encoding="utf-8")
    with pytest.raises(FileExistsError, match="manifest"):
        create_governance_database_backup(
            other, actor_id="owner-1", approved=True,
        )
    assert not other.exists()
    assert manifest.read_text(encoding="utf-8") == "preserve"


def test_governance_backup_cleans_partial_files_after_publication_failure(
    tmp_path, monkeypatch,
):
    _register_one_record(tmp_path, monkeypatch)
    destination_dir = tmp_path / "backups"
    destination_dir.mkdir()
    destination = destination_dir / "snapshot.db"

    import src.data_governance.backup as backup_module
    real_link = backup_module.os.link
    calls = {"count": 0}

    def fail_manifest_link(source, target):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("manifest link failed")
        return real_link(source, target)

    monkeypatch.setattr(backup_module.os, "link", fail_manifest_link)
    with pytest.raises(OSError, match="manifest link failed"):
        create_governance_database_backup(
            destination, actor_id="owner-1", approved=True,
        )
    assert not destination.exists()
    assert not destination.with_name(destination.name + ".manifest.json").exists()
    assert list(destination_dir.iterdir()) == []


def test_governance_backup_verification_rejects_artifact_tampering(
    tmp_path, monkeypatch,
):
    _register_one_record(tmp_path, monkeypatch)
    destination = tmp_path / "snapshot.db"
    result = create_governance_database_backup(
        destination, actor_id="owner-1", approved=True,
    )
    with destination.open("ab") as stream:
        stream.write(b"tampered")

    with pytest.raises(ValueError, match="size|SHA-256"):
        verify_governance_database_backup(
            destination, expected_manifest_sha256=result["manifest_sha256"],
        )


def test_governance_backup_verification_rejects_manifest_tampering(
    tmp_path, monkeypatch,
):
    _register_one_record(tmp_path, monkeypatch)
    destination = tmp_path / "snapshot.db"
    result = create_governance_database_backup(
        destination, actor_id="owner-1", approved=True,
    )
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["approval"]["actor_id"] = "forged-actor"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="manifest SHA-256"):
        verify_governance_database_backup(
            destination, expected_manifest_sha256=result["manifest_sha256"],
        )


def test_governance_backup_verification_rejects_incomplete_manifest(
    tmp_path, monkeypatch,
):
    _register_one_record(tmp_path, monkeypatch)
    destination = tmp_path / "snapshot.db"
    result = create_governance_database_backup(
        destination, actor_id="owner-1", approved=True,
    )
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["complete"] = False
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="manifest SHA-256"):
        verify_governance_database_backup(
            destination, expected_manifest_sha256=result["manifest_sha256"],
        )
