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
