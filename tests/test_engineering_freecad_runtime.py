"""Real FreeCAD CLI integration for the governed EVA execution path.

This test is skipped unless EVA_FREECADCMD points to a verified FreeCADCmd
wrapper/binary. CI supplies the official FreeCAD 26.3 AppImage wrapper.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.engineering import tool_registry
from src.engineering.execution_policy import (
    approve_execution,
    build_freecad_execution_identity,
    run_freecad_macro,
)
from src.engineering.freecad_adapter import build_freecad_macro


@pytest.fixture
def isolated_freecad_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering-output"))
    return tmp_path


def test_governed_freecad_cli_executes_and_validates_real_box(
    isolated_freecad_runtime,
):
    executable = os.getenv("EVA_FREECADCMD")
    if not executable:
        pytest.skip("EVA_FREECADCMD is not configured")

    executable_path = Path(executable).expanduser().resolve(strict=True)
    assert executable_path.is_file()

    tool_registry.register_tool(
        tool_id="freecad",
        name="FreeCAD Command Line",
        category="cad",
        integration_type="local_cli",
        license_type="open_source",
        capabilities=["geometry", "headless_execution"],
        actor_id="freecad-ci-owner",
        executable_candidates=[str(executable_path)],
        machine_start_allowed=False,
    )
    tool_registry.validate_tool_installation(
        "freecad",
        executable_path=str(executable_path),
        actor_id="freecad-ci-owner",
        version="26.3",
    )
    tool_registry.set_tool_enabled(
        "freecad",
        enabled=True,
        actor_id="freecad-ci-owner",
        approved=True,
    )

    manifest = build_freecad_macro(
        [{
            "op": "create_box",
            "name": "CIBox",
            "length_mm": 10,
            "width_mm": 20,
            "height_mm": 30,
            "position_mm": [5, 7, 11],
        }],
        document_name="EVA_FreeCAD_CI",
        owner_id="freecad-ci-owner",
        workspace_id="freecad-ci",
        actor_id="freecad-ci-owner",
        approved=True,
    )
    identity = build_freecad_execution_identity(
        manifest["macro_data_id"],
        owner_id="freecad-ci-owner",
        workspace_id="freecad-ci",
        actor_id="freecad-ci-owner",
    )
    approval = approve_execution(
        manifest["macro_data_id"],
        tool_id="freecad",
        owner_id="freecad-ci-owner",
        workspace_id="freecad-ci",
        actor_id="freecad-ci-owner",
        approved=True,
        execution_identity=identity,
    )

    result = run_freecad_macro(
        manifest["macro_data_id"],
        approval_id=approval["approval_id"],
        owner_id="freecad-ci-owner",
        workspace_id="freecad-ci",
        actor_id="freecad-ci-owner",
        timeout_seconds=180,
    )

    assert result["status"] == "completed"
    assert result["execution_performed"] is True
    assert result["machine_started"] is False
    assert result["export_performed"] is False
    assert result["macro_id"] == manifest["macro_id"]

    stdout = Path(result["stdout_log"]).read_text(encoding="utf-8")
    assert f"EVA_FREECAD_EXECUTION_OK:{manifest['macro_id']}" in stdout
    assert "EVA_GEOMETRY_VALIDATION_OK:CIBox" in stdout
    assert "expected_volume=6000.0" in stdout
    assert "actual_volume=6000.0" in stdout
    assert "expected_bounds=[10.0, 20.0, 30.0, 5.0, 7.0, 11.0]" in stdout
