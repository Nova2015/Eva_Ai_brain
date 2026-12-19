from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from src.data_governance import coordinated_restore as coordinated


def _fixture(tmp_path, monkeypatch):
    root = tmp_path / "backup-root"
    root.mkdir()
    governance = root / "governance-backup"
    chroma = root / "chroma-backup"
    source_a = root / "source-a"
    source_b = root / "source-b"
    for path in (governance, chroma, source_a, source_b):
        path.mkdir()
    manifest_path = root / "recovery.json"
    entries = {
        "governance": {"path": "governance-backup", "manifest_sha256": "a" * 64},
        "chroma": {"path": "chroma-backup", "manifest_sha256": "b" * 64},
        "governed_sources": [
            {"path": "source-a", "manifest_sha256": "c" * 64},
            {"path": "source-b", "manifest_sha256": "d" * 64},
        ],
    }
    manifest_path.write_text(json.dumps({"components": entries}), encoding="utf-8")
    calls = []

    def verify(path, *, expected_manifest_sha256=None):
        calls.append(("verify", str(path)))
        return {"ok": True, "recovery_id": "recovery-123",
                "manifest_sha256": "e" * 64, "governed_source_count": 2}

    def restore(kind):
        def run(backup, destination, *, actor_id, approved, expected_manifest_sha256):
            calls.append((kind, str(backup), str(destination), actor_id, approved))
            destination.mkdir(parents=True)
            report = {"format": kind, "complete": True}
            (destination / "restore_report.json").write_text("{}", encoding="utf-8")
            return {"ok": True, "staging_path": str(destination), "report": report}
        return run

    monkeypatch.setattr(coordinated, "verify_coordinated_recovery_manifest", verify)
    monkeypatch.setattr(coordinated, "restore_governance_database_to_staging", restore("governance"))
    monkeypatch.setattr(coordinated, "restore_governed_source_file_to_staging", restore("source"))
    chroma_module = SimpleNamespace(
        restore_chroma_persistent_backup_to_staging=restore("chroma")
    )
    monkeypatch.setitem(sys.modules, "chroma_backup", chroma_module)
    parent = tmp_path / "staging"
    parent.mkdir()
    return manifest_path, parent, calls


def test_coordinated_restore_publishes_all_components_under_one_root(tmp_path, monkeypatch):
    manifest, parent, calls = _fixture(tmp_path, monkeypatch)
    result = coordinated.restore_coordinated_recovery_to_staging(
        manifest, parent / "recovery-output", actor_id="operator", approved=True
    )

    output = parent / "recovery-output"
    assert result["ok"] is True
    assert result["governed_source_count"] == 2
    assert result["live_cutover_performed"] is False
    assert (output / "governance" / "restore_report.json").is_file()
    assert (output / "governed_sources" / "source-0000" / "restore_report.json").is_file()
    assert (output / "governed_sources" / "source-0001" / "restore_report.json").is_file()
    assert (output / "chroma" / "restore_report.json").is_file()
    report = json.loads((output / "recovery_report.json").read_text(encoding="utf-8"))
    assert report["complete"] is True
    assert report["live_governance_modified"] is False
    assert report["live_sources_modified"] is False
    assert report["live_chroma_modified"] is False
    assert report["governance_registration_performed"] is False
    assert not (output / ".restore_incomplete").exists()
    assert calls[0][0] == "verify"
    assert [item[0] for item in calls[1:]] == [
        "governance", "source", "source", "chroma"
    ]


def test_manifest_verification_failure_precedes_any_staging_or_copy(tmp_path, monkeypatch):
    manifest, parent, calls = _fixture(tmp_path, monkeypatch)

    def reject(*args, **kwargs):
        calls.append(("verify_failed",))
        raise ValueError("tampered component")

    monkeypatch.setattr(coordinated, "verify_coordinated_recovery_manifest", reject)
    with pytest.raises(ValueError, match="tampered"):
        coordinated.restore_coordinated_recovery_to_staging(
            manifest, parent / "never-created", actor_id="operator", approved=True
        )
    assert not (parent / "never-created").exists()
    assert calls == [("verify_failed",)]


def test_coordinated_restore_requires_actor_and_explicit_approval(tmp_path, monkeypatch):
    manifest, parent, calls = _fixture(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="actor_id"):
        coordinated.restore_coordinated_recovery_to_staging(
            manifest, parent / "missing-actor", actor_id=" ", approved=True
        )
    with pytest.raises(PermissionError, match="approval"):
        coordinated.restore_coordinated_recovery_to_staging(
            manifest, parent / "not-approved", actor_id="operator", approved=False
        )
    assert calls == []
    assert not (parent / "missing-actor").exists()
    assert not (parent / "not-approved").exists()


def test_component_failure_does_not_publish_recovery_root(tmp_path, monkeypatch):
    manifest, parent, calls = _fixture(tmp_path, monkeypatch)

    def fail_chroma(*args, **kwargs):
        calls.append(("chroma_failed",))
        raise RuntimeError("Chroma validation failed")

    module = sys.modules["chroma_backup"]
    module.restore_chroma_persistent_backup_to_staging = fail_chroma
    with pytest.raises(RuntimeError, match="Chroma validation"):
        coordinated.restore_coordinated_recovery_to_staging(
            manifest, parent / "failed-output", actor_id="operator", approved=True
        )
    assert not (parent / "failed-output").exists()
    assert not list(parent.glob(".failed-output.recovery-*"))


def test_coordinated_restore_never_overwrites_existing_destination(tmp_path, monkeypatch):
    manifest, parent, calls = _fixture(tmp_path, monkeypatch)
    existing = parent / "existing"
    existing.mkdir()
    sentinel = existing / "keep.txt"
    sentinel.write_text("preserve", encoding="utf-8")

    with pytest.raises(FileExistsError):
        coordinated.restore_coordinated_recovery_to_staging(
            manifest, existing, actor_id="operator", approved=True
        )
    assert sentinel.read_text(encoding="utf-8") == "preserve"
