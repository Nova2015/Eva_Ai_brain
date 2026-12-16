"""Real FreeCAD CLI integration tests for governed execution and HEX8 STEP export."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from src.engineering import tool_registry
from src.engineering.execution_policy import (
    approve_execution,
    build_freecad_execution_identity,
    run_freecad_macro,
)
from src.engineering.freecad_adapter import (
    build_freecad_macro,
    publish_freecad_step_export,
)


@pytest.fixture(autouse=True)
def _isolated_governance_db(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))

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

    # The engineering registry seeds a disabled FreeCAD candidate. Validate
    # that existing entry rather than inserting a duplicate tool_id.
    registered_tool = tool_registry.get_tool("freecad")
    assert registered_tool is not None
    assert registered_tool["machine_start_allowed"] is False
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


def _single_hex8_boundary_surface():
    from src.engineering.topology_optimization_3d import (
        build_topology_optimization_3d_boundary_surface,
    )

    return build_topology_optimization_3d_boundary_surface(
        {
            "analysis_type": "3D_solid",
            "element_type": "HEX8",
            "mesh": {"nx": 1, "ny": 1, "nz": 1, "domain_mm": [10, 20, 30]},
            "density_grid_z_y_x": [[[0.9]]],
        },
        density_threshold=0.5,
    )


def test_real_freecad_headless_faceted_solid_step_export(tmp_path, monkeypatch):
    executable = os.getenv("EVA_FREECADCMD")
    if not executable:
        pytest.skip("Set EVA_FREECADCMD to a FreeCADCmd executable or wrapper")

    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    surface = _single_hex8_boundary_surface()
    manifest = build_freecad_macro(
        [
            {"op": "create_faceted_solid", "name": "TopologySolid", **surface},
            {
                "op": "export_step",
                "objects": ["TopologySolid"],
                "filename": "topology.step",
            },
        ],
        owner_id="freecad-runtime-test",
        workspace_id="cad-runtime",
        actor_id="freecad-runtime-test",
        approved=True,
    )

    completed = subprocess.run(
        [executable, manifest["macro_path"]],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    output = (completed.stdout or "") + "\n" + (completed.stderr or "")
    assert completed.returncode == 0, output[-12000:]
    assert f"EVA_FREECAD_EXECUTION_OK:{manifest['macro_id']}" in output

    staged_step = tmp_path / "_eva_export.step"
    published = publish_freecad_step_export(
        staged_step,
        "topology.step",
        owner_id="freecad-runtime-test",
        workspace_id="cad-runtime",
        actor_id="freecad-runtime-test",
        object_names=["TopologySolid"],
        source_macro_data_id=manifest["macro_data_id"],
        source_macro_sha256=manifest["sha256"],
    )
    assert published["validation"]["ok"] is True
    assert published["file_size_bytes"] > 0
    assert Path(published["path"]).is_file()
    assert published["source_macro_data_id"] == manifest["macro_data_id"]
