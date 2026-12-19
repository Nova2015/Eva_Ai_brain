from pathlib import Path

from eva_dataset_agent.src import collector


def _prepare_incoming(tmp_path, monkeypatch):
    incoming = tmp_path / "workspace" / "incoming"
    incoming.mkdir(parents=True)
    (incoming / "sample.json").write_text(
        '{"instruction": "say hello", "output": "hello"}',
        encoding="utf-8",
    )
    reports = tmp_path / "reports"
    monkeypatch.setattr(collector, "INCOMING", incoming)
    monkeypatch.setattr(collector, "REPORTS", reports)
    return reports


def test_dry_run_does_not_create_report_directory_or_file(tmp_path, monkeypatch):
    reports = _prepare_incoming(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", ["collector", "--dry-run"])

    collector.main()

    assert not reports.exists()
    assert not (reports / "incoming_scan_report.json").exists()


def test_normal_scan_writes_report(tmp_path, monkeypatch):
    reports = _prepare_incoming(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", ["collector"])

    collector.main()

    report = reports / "incoming_scan_report.json"
    assert report.is_file()
    assert '"mode": "SCAN_ONLY"' in report.read_text(encoding="utf-8")



def _governance_db(tmp_path, monkeypatch):
    db = tmp_path / "governance" / "test.db"
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(db))
    return db


def test_scan_only_does_not_initialize_governance_database(tmp_path, monkeypatch):
    _prepare_incoming(tmp_path, monkeypatch)
    db = _governance_db(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", ["collector"])

    collector.main()

    assert not db.exists()


def test_register_governed_requires_explicit_identity(tmp_path, monkeypatch):
    _prepare_incoming(tmp_path, monkeypatch)
    db = _governance_db(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", ["collector", "--register-governed", "--owner-id", "owner-a"])

    import pytest
    with pytest.raises(SystemExit) as exc:
        collector.main()

    assert exc.value.code == 2
    assert not db.exists()


def test_register_governed_creates_data_id_with_pending_approval(tmp_path, monkeypatch):
    from src.data_governance import get_record, list_audit_events

    _prepare_incoming(tmp_path, monkeypatch)
    _governance_db(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", [
        "collector", "--register-governed",
        "--owner-id", "owner-a", "--workspace-id", "workspace-a",
        "--actor-id", "actor-a", "--classification", "confidential",
    ])

    collector.main()

    from src.data_governance import list_records
    records = list_records(owner_id="owner-a", workspace_id="workspace-a")
    assert len(records) == 1
    record = get_record(records[0]["data_id"])
    assert record["classification"] == "confidential"
    assert record["training_approval"] == "pending"
    assert record["created_by"] == "actor-a"
    events = list_audit_events(record["data_id"])
    assert [event["action"] for event in events] == ["import_registered"]


def test_register_governed_does_not_register_same_source_path_twice(tmp_path, monkeypatch):
    from src.data_governance import list_records

    _prepare_incoming(tmp_path, monkeypatch)
    _governance_db(tmp_path, monkeypatch)
    argv = [
        "collector", "--register-governed",
        "--owner-id", "owner-a", "--workspace-id", "workspace-a",
        "--actor-id", "actor-a",
    ]
    monkeypatch.setattr("sys.argv", argv)
    collector.main()

    monkeypatch.setattr("sys.argv", argv)
    collector.main()

    records = list_records(owner_id="owner-a", workspace_id="workspace-a")
    assert len(records) == 1
    import json
    report = json.loads((collector.REPORTS / "incoming_scan_report.json").read_text())
    assert report["files"][0]["governance_status"] == "ALREADY_REGISTERED"


def test_register_governed_rejects_changed_bytes_at_existing_source_path(tmp_path, monkeypatch):
    import json
    import pytest
    from src.data_governance import list_records

    _prepare_incoming(tmp_path, monkeypatch)
    _governance_db(tmp_path, monkeypatch)
    argv = [
        "collector", "--register-governed",
        "--owner-id", "owner-a", "--workspace-id", "workspace-a",
        "--actor-id", "actor-a",
    ]
    monkeypatch.setattr("sys.argv", argv)
    collector.main()

    source = collector.INCOMING / "sample.json"
    source.write_text(
        '{"instruction": "changed", "output": "different"}',
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as exc:
        collector.main()

    assert exc.value.code == 2
    records = list_records(owner_id="owner-a", workspace_id="workspace-a")
    assert len(records) == 1
    report = json.loads((collector.REPORTS / "incoming_scan_report.json").read_text())
    assert report["files"][0]["governance_status"] == "ERROR"
    assert "governed revision workflow" in report["files"][0]["governance_error"]


def test_register_governed_rejects_symlinked_incoming_file(tmp_path, monkeypatch):
    import os
    import pytest
    from src.data_governance import list_records

    _prepare_incoming(tmp_path, monkeypatch)
    incoming = collector.INCOMING
    outside = tmp_path / "outside.json"
    outside.write_text(
        '{"instruction": "do not ingest", "output": "outside"}',
        encoding="utf-8",
    )
    linked = incoming / "linked.json"
    try:
        os.symlink(outside, linked)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not permitted on this platform")

    _governance_db(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", [
        "collector", "--register-governed",
        "--owner-id", "owner-a", "--workspace-id", "workspace-a",
        "--actor-id", "actor-a",
    ])

    collector.main()

    records = list_records(owner_id="owner-a", workspace_id="workspace-a")
    assert len(records) == 1
    assert all(record["file_name"] != "linked.json" for record in records)


def test_dry_run_cannot_be_combined_with_governed_registration(tmp_path, monkeypatch):
    import pytest

    _prepare_incoming(tmp_path, monkeypatch)
    db = _governance_db(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.argv", [
        "collector", "--dry-run", "--register-governed",
        "--owner-id", "owner-a", "--workspace-id", "workspace-a",
        "--actor-id", "actor-a",
    ])

    with pytest.raises(SystemExit) as exc:
        collector.main()

    assert exc.value.code == 2
    assert not db.exists()
