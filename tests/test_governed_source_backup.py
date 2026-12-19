import hashlib
import json
from pathlib import Path

import pytest

from src.data_governance import register_import, set_permissions
from src.data_governance.source_backup import (
    create_governed_source_file_backup,
    verify_governed_source_file_backup,
)


def _governed_source(tmp_path, *, permissions=None):
    source_dir = tmp_path / "source_files"
    source_dir.mkdir()
    source = source_dir / "component.step"
    source.write_bytes(b"ISO-10303-21;\n governed test data\n")
    record = register_import(
        source,
        source="test",
        owner_id="owner-1",
        workspace_id="workspace-1",
        actor_id="owner-1",
        permissions=permissions,
    )
    backup_parent = tmp_path / "backup_out"
    backup_parent.mkdir()
    return source, record, backup_parent


def _create(source, record, backup_parent, **overrides):
    args = {
        "data_id": record["data_id"],
        "destination": backup_parent / "snapshot-1",
        "owner_id": "owner-1",
        "workspace_id": "workspace-1",
        "actor_id": "owner-1",
        "approved": True,
    }
    args.update(overrides)
    return create_governed_source_file_backup(**args)


def test_governed_source_backup_copies_and_verifies_current_version(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    original = source.read_bytes()

    result = _create(source, record, backup_parent)

    artifact = Path(result["artifact_path"])
    assert artifact.read_bytes() == original
    assert result["ok"] is True
    assert result["data_id"] == record["data_id"]
    assert result["version"] == 1
    assert result["sha256"] == hashlib.sha256(original).hexdigest()
    assert source.read_bytes() == original
    manifest = json.loads(Path(result["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest["scope"]["owner_id"] == "owner-1"
    assert manifest["scope"]["workspace_id"] == "workspace-1"
    assert manifest["scope"]["version"] == 1
    assert manifest["artifact"]["sha256"] == result["sha256"]

    verified = verify_governed_source_file_backup(
        result["backup_path"], expected_manifest_sha256=result["manifest_sha256"]
    )
    assert verified["ok"] is True
    assert verified["data_id"] == record["data_id"]
    assert verified["sha256"] == result["sha256"]


def test_governed_source_backup_requires_explicit_approval(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    with pytest.raises(PermissionError, match="approval"):
        _create(source, record, backup_parent, approved=False)
    assert list(backup_parent.iterdir()) == []


def test_governed_source_backup_requires_read_acl(tmp_path):
    source, record, backup_parent = _governed_source(
        tmp_path, permissions={"read": [], "write": ["owner-1"]}
    )
    with pytest.raises(PermissionError, match="read"):
        _create(source, record, backup_parent)
    assert list(backup_parent.iterdir()) == []


def test_governed_source_backup_enforces_owner_and_workspace_scope(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    with pytest.raises(PermissionError, match="scope"):
        _create(source, record, backup_parent, owner_id="other-owner")
    with pytest.raises(PermissionError, match="read"):
        _create(source, record, backup_parent, workspace_id="other-workspace")
    assert list(backup_parent.iterdir()) == []


def test_governed_source_backup_rejects_changed_source_bytes(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    source.write_bytes(b"changed after governance registration")
    with pytest.raises(ValueError, match="SHA-256 or size"):
        _create(source, record, backup_parent)
    assert list(backup_parent.iterdir()) == []


def test_governed_source_backup_rejects_symlinked_source(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    link = source.with_name("linked.step")
    link.symlink_to(source)
    # Point the record's file_path at the symlink without changing its approved hash.
    from src.data_governance.identity_store import _connect
    with _connect() as conn:
        conn.execute("UPDATE data_items SET file_path=? WHERE data_id=?", (str(link), record["data_id"]))
        conn.execute(
            "UPDATE data_item_versions SET file_path=? WHERE data_id=? AND version=1",
            (str(link), record["data_id"]),
        )
    with pytest.raises(ValueError, match="non-symlink"):
        _create(source, record, backup_parent)
    assert list(backup_parent.iterdir()) == []


def test_governed_source_backup_never_overwrites_existing_directory(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    destination = backup_parent / "snapshot-1"
    destination.mkdir()
    marker = destination / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        _create(source, record, backup_parent)
    assert marker.read_text(encoding="utf-8") == "keep"


def test_source_backup_verification_rejects_artifact_tampering(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    result = _create(source, record, backup_parent)
    Path(result["artifact_path"]).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="does not match"):
        verify_governed_source_file_backup(result["backup_path"])


def test_source_backup_verification_rejects_manifest_tampering(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    result = _create(source, record, backup_parent)
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["scope"]["owner_id"] = "forged-owner"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest SHA-256"):
        verify_governed_source_file_backup(
            result["backup_path"],
            expected_manifest_sha256=result["manifest_sha256"],
        )


def test_source_backup_verification_rejects_path_traversal(tmp_path):
    source, record, backup_parent = _governed_source(tmp_path)
    result = _create(source, record, backup_parent)
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifact"]["path"] = "../../outside.txt"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest SHA-256|unsafe"):
        verify_governed_source_file_backup(result["backup_path"])
