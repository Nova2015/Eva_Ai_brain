"""Self-contained HTML report for an engineering workflow.

Pure function: takes job dictionaries and returns escaped HTML. No external
assets, filesystem access, or execution are performed.
"""
from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from typing import Any

_STYLE = (
    "body{font-family:Segoe UI,Arial,sans-serif;max-width:960px;margin:2rem auto;"
    "padding:0 1rem;color:#1a1a1a}h1{border-bottom:2px solid #1a1a1a}"
    "table{border-collapse:collapse;width:100%;margin:1rem 0}"
    "th,td{border:1px solid #bbb;padding:6px 8px;text-align:left;font-size:14px;"
    "vertical-align:top}th{background:#eee}code{font-family:Consolas,monospace;"
    "font-size:12px;word-break:break-all}.ok{color:#0a7d2c}.bad{color:#b00020}"
)


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _status_cell(status: str) -> str:
    cls = "ok" if status == "succeeded" else "bad" if status == "failed" else ""
    return f'<span class="{cls}">{_e(status)}</span>'


def build_workflow_report(
    jobs: list[dict[str, Any]], *, title: str = "Engineering report"
) -> str:
    ordered = sorted(
        jobs, key=lambda job: (job.get("created_at") or "", job.get("step_id") or "")
    )
    succeeded = sum(1 for job in ordered if job.get("status") == "succeeded")
    failed = sum(1 for job in ordered if job.get("status") == "failed")
    rows = []
    artifact_rows = []
    for job in ordered:
        step = _e(job.get("step_id") or job.get("job_id"))
        rows.append(
            "<tr><td>{step}</td><td>{tool}</td><td>{status}</td><td>{start}</td>"
            "<td>{end}</td><td>{err}</td></tr>".format(
                step=step,
                tool=_e(job.get("tool_id")),
                status=_status_cell(str(job.get("status"))),
                start=_e(job.get("started_at")),
                end=_e(job.get("finished_at")),
                err=_e(job.get("error")),
            )
        )
        manifest = job.get("output_manifest") or {}
        if not isinstance(manifest, dict):
            continue
        artifacts = manifest.get("artifacts", [])
        if isinstance(artifacts, list):
            for artifact in artifacts:
                if isinstance(artifact, dict):
                    artifact_rows.append(
                        "<tr><td>{step}</td><td>{name}</td><td><code>{sha}</code></td></tr>".format(
                            step=step,
                            name=_e(artifact.get("name")),
                            sha=_e(artifact.get("sha256")),
                        )
                    )
        results = manifest.get("results")
        if isinstance(results, dict):
            artifact_rows.append(
                "<tr><td>{step}</td><td>results</td><td><code>{val}</code></td></tr>".format(
                    step=step, val=_e(json.dumps(results, sort_keys=True)[:2000])
                )
            )
    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head><body>"
        f"<h1>{_e(title)}</h1>"
        f"<p>Generated {generated} UTC. Jobs: {len(ordered)}, succeeded: {succeeded}, "
        f"failed: {failed}.</p>"
        "<h2>Steps</h2><table><tr><th>Step</th><th>Tool</th><th>Status</th>"
        "<th>Started</th><th>Finished</th><th>Error</th></tr>"
        + "".join(rows)
        + "</table><h2>Outputs</h2><table><tr><th>Step</th><th>Artifact</th>"
        "<th>SHA-256 / results</th></tr>"
        + ("".join(artifact_rows) or '<tr><td colspan="3">No outputs recorded</td></tr>')
        + "</table><p><em>Automated summary of recorded job data. "
        "Engineering sign-off by a qualified reviewer is still required.</em></p>"
        "</body></html>"
    )
