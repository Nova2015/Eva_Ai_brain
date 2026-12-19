from pathlib import Path
import sqlite3

import pytest

from src.data_governance.backup import create_governance_database_backup
from src.data_governance import register_import


def test_governance_backup_requires_actor_and_explicit_approval(tmp_path, monkeypatch):
    db = tmp_path / "governance.db"
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(db))
    source = tmp_path / "part.txt"
    source.write_text("governed data", encoding="utf-8")
    register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )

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


def test_governance_backup_uses_verified_sqlite_snapshot_without_mutating_source(
    tmp_path, monkeypatch,
):
    db = tmp_path / "governance.db"
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(db))
    source = tmp_path / "part.txt"
    source.write_text("governed data", encoding="utf-8")
    record = register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )
    before = db.read_bytes()
    destination = tmp_path / "backups" / "governance.snapshot.db"
    destination.parent.mkdir()

    result = create_governance_database_backup(
        destination, actor_id="owner-1", approved=True,
    )

    assert result["ok"] is True
    assert result["backup_type"] == "governance_sqlite_only"
    assert result["integrity_check"] == "ok"
    assert result["data_item_count"] == 1
    assert result["size_bytes"] == destination.stat().st_size
    assert len(result["sha256"]) == 64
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


def test_governance_backup_never_overwrites_existing_destination(tmp_path, monkeypatch):
    db = tmp_path / "governance.db"
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(db))
    source = tmp_path / "part.txt"
    source.write_text("governed data", encoding="utf-8")
    register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )
    destination = tmp_path / "existing.db"
    destination.write_bytes(b"keep me")

    with pytest.raises(FileExistsError):
        create_governance_database_backup(
            destination, actor_id="owner-1", approved=True,
        )
    assert destination.read_bytes() == b"keep me"


def test_governance_backup_cleans_partial_file_after_failure(tmp_path, monkeypatch):
    db = tmp_path / "governance.db"
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(db))
    source = tmp_path / "part.txt"
    source.write_text("governed data", encoding="utf-8")
    register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )
    destination_dir = tmp_path / "backups"
    destination_dir.mkdir()
    destination = destination_dir / "snapshot.db"

    # An unsupported destination filesystem operation must not leave a
    # partial artifact advertised as a completed backup.
    import src.data_governance.backup as backup_module
    monkeypatch.setattr(backup_module.os, "link", lambda *_args: (_ for _ in ()).throw(OSError("link failed")))

    with pytest.raises(OSError, match="link failed"):
        create_governance_database_backup(
            destination, actor_id="owner-1", approved=True,
        )
    assert not destination.exists()
    assert list(destination_dir.iterdir()) == []
