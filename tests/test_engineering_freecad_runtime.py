"""Optional real FreeCAD headless integration test for governed faceted-solid STEP export."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from src.engineering.freecad_adapter import (
    build_freecad_macro,
    publish_freecad_step_export,
)


@pytest.fixture(autouse=True)
def _isolated_governance_db(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))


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
