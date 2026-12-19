import json
import sqlite3
from pathlib import Path

import pytest

from src.data_governance.backup import create_governance_database_backup
from src.data_governance.restore import (
    restore_governance_database_to_staging,
    restore_governed_source_file_to_staging,
)
from src.data_governance import register_import
from src.data_governance.source_backup import create_governed_source_file_backup


def _governance_backup(tmp_path, monkeypatch):
    db = tmp_path / "governance.db"
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(db))
    source = tmp_path / "source.txt"
    source.write_text("governed restore fixture", encoding="utf-8")
    record = register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )
    backup_parent = tmp_path / "backups"
    backup_parent.mkdir()
    backup = backup_parent / "governance.db"
    result = create_governance_database_backup(
        backup, actor_id="owner-1", approved=True,
    )
    return db, backup, result, record


def test_governance_restore_creates_verified_isolated_staging_copy(tmp_path, monkeypatch):
    live_db, backup, backup_result, record = _governance_backup(tmp_path, monkeypatch)
    before = live_db.read_bytes()
    restore_parent = tmp_path / "restore"
    restore_parent.mkdir()
    destination = restore_parent / "governance-stage"

    result = restore_governance_database_to_staging(
        backup, destination, actor_id="operator-1", approved=True,
        expected_manifest_sha256=backup_result["manifest_sha256"],
    )

    staged_db = destination / "governance.sqlite3"
    assert result["ok"] is True
    assert result["restore_type"] == "governance_sqlite_staging"
    assert result["report"]["cutover_performed"] is False
    assert result["report"]["live_governance_modified"] is False
    assert staged_db.is_file()
    connection = sqlite3.connect(staged_db)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT data_id FROM data_items").fetchone()[0] == record["data_id"]
    finally:
        connection.close()
    assert live_db.read_bytes() == before
    assert json.loads((destination / "restore_report.json").read_text())["complete"] is True


def test_governance_restore_requires_approval_and_never_overwrites(tmp_path, monkeypatch):
    _live, backup, _backup_result, _record = _governance_backup(tmp_path, monkeypatch)
    destination = tmp_path / "stage"
    with pytest.raises(PermissionError, match="approval"):
        restore_governance_database_to_staging(
            backup, destination, actor_id="operator-1", approved=False,
        )
    destination.mkdir()
    marker = destination / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        restore_governance_database_to_staging(
            backup, destination, actor_id="operator-1", approved=True,
        )
    assert marker.read_text(encoding="utf-8") == "keep"


def test_governed_source_restore_copies_one_file_without_registering_or_mutating_source(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = source_dir / "component.step"
    source.write_bytes(b"ISO-10303-21;\nrestore fixture\n")
    record = register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )
    backup_parent = tmp_path / "backups"
    backup_parent.mkdir()
    backup_result = create_governed_source_file_backup(
        record["data_id"], backup_parent / "source-snapshot",
        owner_id="owner-1", workspace_id="workspace-1",
        actor_id="owner-1", approved=True,
    )
    before = source.read_bytes()
    restore_parent = tmp_path / "restore"
    restore_parent.mkdir()
    destination = restore_parent / "source-stage"

    result = restore_governed_source_file_to_staging(
        backup_result["backup_path"], destination,
        actor_id="operator-1", approved=True,
        expected_manifest_sha256=backup_result["manifest_sha256"],
    )

    artifact = destination / result["report"]["artifact"]["path"]
    assert result["ok"] is True
    assert result["report"]["governance_registration_performed"] is False
    assert result["report"]["live_source_modified"] is False
    assert artifact.read_bytes() == before
    assert source.read_bytes() == before
    assert result["report"]["scope"]["data_id"] == record["data_id"]


def test_governed_source_restore_rejects_tampered_backup_without_publishing(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = source_dir / "part.txt"
    source.write_text("original", encoding="utf-8")
    record = register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )
    backup_parent = tmp_path / "backups"
    backup_parent.mkdir()
    backup_result = create_governed_source_file_backup(
        record["data_id"], backup_parent / "source-snapshot",
        owner_id="owner-1", workspace_id="workspace-1",
        actor_id="owner-1", approved=True,
    )
    Path(backup_result["artifact_path"]).write_text("tampered", encoding="utf-8")
    destination = tmp_path / "restore" / "source-stage"
    with pytest.raises(ValueError, match="does not match"):
        restore_governed_source_file_to_staging(
            backup_result["backup_path"], destination,
            actor_id="operator-1", approved=True,
        )
    assert not destination.exists()
