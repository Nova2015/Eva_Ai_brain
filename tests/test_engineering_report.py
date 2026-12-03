from fastapi import HTTPException

from src.engineering import report, routes


def test_workflow_report_escapes_html_and_lists_artifacts():
    output = report.build_workflow_report(
        [{
            "job_id": "J1",
            "step_id": "<script>alert(1)</script>",
            "tool_id": "gmsh",
            "status": "succeeded",
            "created_at": "2026-12-03",
            "started_at": None,
            "finished_at": None,
            "error": None,
            "output_manifest": {
                "artifacts": [{"name": "mesh.msh", "sha256": "a" * 64}],
                "results": {"volume_mm3": 123.4},
            },
        }],
        title="Workflow <b>unsafe</b>",
    )
    assert "<script>" not in output
    assert "&lt;script&gt;" in output
    assert "mesh.msh" in output
    assert "123.4" in output
    assert "Workflow &lt;b&gt;unsafe&lt;/b&gt;" in output


def test_workflow_report_handles_failed_jobs_without_outputs():
    output = report.build_workflow_report(
        [{"job_id": "J2", "status": "failed", "error": "solver failed"}]
    )
    assert "failed: 1" in output
    assert "solver failed" in output
    assert "No outputs recorded" in output


def test_runner_completion_requires_configured_constant_time_token(monkeypatch):
    monkeypatch.delenv("EVA_ENGINEERING_RUNNER_TOKEN", raising=False)
    try:
        routes._require_runner("wrong")
    except HTTPException as exc:
        assert exc.status_code == 403
        assert "disabled" in exc.detail
    else:
        raise AssertionError("completion must be disabled without a configured token")

    monkeypatch.setenv("EVA_ENGINEERING_RUNNER_TOKEN", "test-secret")
    try:
        routes._require_runner("wrong")
    except HTTPException as exc:
        assert exc.status_code == 403
        assert "Invalid" in exc.detail
    else:
        raise AssertionError("invalid runner token must be rejected")

    assert routes._require_runner("test-secret") is None
