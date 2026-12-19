import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1] / "eva-ml-service"
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from chroma_backup import create_chroma_persistent_backup
from src.data_governance.backup import create_governance_database_backup
from src.data_governance.identity_store import register_import
from src.data_governance.source_backup import create_governed_source_file_backup
from src.data_governance.recovery_manifest import (
    create_coordinated_recovery_manifest,
    verify_coordinated_recovery_manifest,
)


def _components(tmp_path, monkeypatch):
    root = tmp_path / "recovery-root"
    root.mkdir()
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(root / "governance-live.db"))

    source = root / "sources" / "part.step"
    source.parent.mkdir()
    source.write_bytes(b"ISO-10303-21;\ncoordinated fixture\n")
    record = register_import(
        source, source="test", owner_id="owner-1",
        workspace_id="workspace-1", actor_id="owner-1",
    )

    governance_dir = root / "backups" / "governance"
    governance_dir.mkdir(parents=True)
    governance_backup = governance_dir / "governance.sqlite3"
    governance_result = create_governance_database_backup(
        governance_backup, actor_id="operator-1", approved=True,
    )

    source_backup_dir = root / "backups" / "sources" / "part-v1"
    source_backup_dir.parent.mkdir(parents=True)
    source_backup = create_governed_source_file_backup(
        record["data_id"], source_backup_dir,
        owner_id="owner-1", workspace_id="workspace-1",
        actor_id="owner-1", approved=True,
    )

    chroma_source = root / "chroma-live"
    chroma_source.mkdir()
    (chroma_source / "chroma.sqlite3").write_bytes(b"fake chroma sqlite")
    chroma_backup_dir = root / "backups" / "chroma"
    chroma_backup_dir.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setitem(
        sys.modules, "chromadb",
        SimpleNamespace(
            PersistentClient=lambda **kwargs: SimpleNamespace(
                get_collection=lambda name: SimpleNamespace(count=lambda: 11)
            )
        ),
    )
    import chroma_backup
    monkeypatch.setattr(chroma_backup.importlib.metadata, "version", lambda name: "0.5.3")
    chroma_result = create_chroma_persistent_backup(
        chroma_source, chroma_backup_dir,
        collection_name="eva_knowledge_local",
        actor_id="operator-1", approved=True,
    )
    return root, governance_backup, source_backup, chroma_result, record


def _create(root, governance_backup, source_backup, chroma_result, **overrides):
    args = {
        "manifest_path": root / "recovery.manifest.json",
        "governance_backup_path": governance_backup,
        "governed_source_backup_directories": [source_backup["backup_path"]],
        "chroma_backup_directory": chroma_result["backup_path"],
        "actor_id": "operator-1",
        "approved": True,
    }
    args.update(overrides)
    return create_coordinated_recovery_manifest(**args)


def test_coordinated_recovery_manifest_verifies_all_components(tmp_path, monkeypatch):
    root, governance, source, chroma, record = _components(tmp_path, monkeypatch)

    created = _create(root, governance, source, chroma)
    verified = verify_coordinated_recovery_manifest(
        created["manifest_path"],
        expected_manifest_sha256=created["manifest_sha256"],
    )

    assert created["ok"] is True
    assert verified["ok"] is True
    assert verified["recovery_id"] == created["recovery_id"]
    assert verified["governed_source_count"] == 1
    assert verified["governed_sources"][0]["data_id"] == record["data_id"]
    assert verified["live_cutover_performed"] is False


def test_coordinated_recovery_requires_approval_and_all_components(tmp_path, monkeypatch):
    root, governance, source, chroma, _record = _components(tmp_path, monkeypatch)

    with pytest.raises(PermissionError, match="approval"):
        _create(root, governance, source, chroma, approved=False)
    with pytest.raises(ValueError, match="At least one governed source"):
        _create(root, governance, source, chroma, governed_source_backup_directories=[])


def test_coordinated_recovery_rejects_components_outside_manifest_root(tmp_path, monkeypatch):
    root, governance, source, chroma, _record = _components(tmp_path, monkeypatch)
    outside = tmp_path / "outside.sqlite3"
    outside.write_bytes(governance.read_bytes())

    with pytest.raises(ValueError, match="inside the manifest directory"):
        _create(root, outside, source, chroma)


def test_coordinated_recovery_verification_rejects_tampered_component(tmp_path, monkeypatch):
    root, governance, source, chroma, _record = _components(tmp_path, monkeypatch)
    created = _create(root, governance, source, chroma)
    artifact = Path(source["artifact_path"])
    artifact.write_bytes(b"tampered")

    with pytest.raises(ValueError, match="does not match"):
        verify_coordinated_recovery_manifest(created["manifest_path"])


def test_coordinated_recovery_manifest_rejects_unsafe_component_path(tmp_path, monkeypatch):
    root, governance, source, chroma, _record = _components(tmp_path, monkeypatch)
    created = _create(root, governance, source, chroma)
    path = Path(created["manifest_path"])
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["components"]["governed_sources"][0]["path"] = "../escape"
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ValueError, match="unsafe"):
        verify_coordinated_recovery_manifest(path)


def test_coordinated_recovery_manifest_never_overwrites(tmp_path, monkeypatch):
    root, governance, source, chroma, _record = _components(tmp_path, monkeypatch)
    target = root / "recovery.manifest.json"
    target.write_text("preserve", encoding="utf-8")

    with pytest.raises(FileExistsError):
        _create(root, governance, source, chroma)

    assert target.read_text(encoding="utf-8") == "preserve"


def test_retention_accepts_only_verified_matching_recovery_point(
    tmp_path, monkeypatch
):
    from src.data_governance.retention import (
        evaluate_retention_eligibility,
        set_retention_policy,
    )

    root, governance, source, chroma, record = _components(
        tmp_path, monkeypatch
    )

    set_retention_policy(
        owner_id="owner-1",
        workspace_id="workspace-1",
        retention_days=1,
        policy_version=1,
        time_basis="imported_at",
        effective_at="2020-01-01T00:00:00+00:00",
        actor_id="owner-1",
        reason="integration test retention policy",
    )

    created = _create(root, governance, source, chroma)

    result = evaluate_retention_eligibility(
        record["data_id"],
        recovery_manifest_path=created["manifest_path"],
        expected_manifest_sha256=created["manifest_sha256"],
        evaluation_time="2099-01-01T00:00:00+00:00",
    )

    assert result["retention_expired"] is True
    assert result["recovery_point_verified"] is True
    assert result["status"] == (
        "expired_recovery_verified_but_not_purge_authorized"
    )
    assert result["recovery"]["recovery_id"] == created["recovery_id"]
    assert result["deletion_eligible"] is False
    assert result["deletion_performed"] is False
