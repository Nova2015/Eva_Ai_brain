import pytest

from src.engineering.calculix_mesh_converter import parse_gmsh_msh22_ascii
from src.engineering.topology_optimization_3d import (
    build_gmsh_msh22_from_topology_density,
)


def _result(density):
    nz = len(density)
    ny = len(density[0])
    nx = len(density[0][0])
    return {
        "element_type": "HEX8",
        "analysis_type": "3D_solid",
        "mesh": {
            "nx": nx, "ny": ny, "nz": nz,
            "domain_mm": [float(nx * 10), float(ny * 20), float(nz * 30)],
        },
        "density_grid_z_y_x": density,
    }


def test_density_export_creates_valid_gmsh_hex8_mesh_and_calculix_c3d8(tmp_path):
    result = _result([[[0.9, 0.1], [0.8, 0.95]]])
    exported = build_gmsh_msh22_from_topology_density(
        result, density_threshold=0.5
    )
    assert exported["mesh_format"] == "gmsh-msh-2.2-ascii"
    assert exported["element_type"] == "HEX8"
    assert exported["gmsh_element_code"] == 5
    assert exported["unit_system"] == "mm"
    assert exported["source_element_count"] == 4
    assert exported["retained_element_count"] == 3
    assert exported["removed_element_count"] == 1

    path = tmp_path / "optimized_hex8.msh"
    path.write_text(exported["msh_text"], encoding="ascii")
    parsed = parse_gmsh_msh22_ascii(path)
    assert parsed["element_type"] == "C3D8"
    assert parsed["element_count"] == 3
    assert parsed["node_count"] == exported["node_count"]
    assert all(len(element["nodes"]) == 8 for element in parsed["elements"])


def test_density_export_compacts_nodes_for_single_retained_cell():
    result = _result([[[0.9, 0.1], [0.1, 0.1]]])
    exported = build_gmsh_msh22_from_topology_density(
        result, density_threshold=0.8
    )
    assert exported["retained_element_count"] == 1
    assert exported["node_count"] == 8


def test_density_export_rejects_threshold_that_removes_every_cell():
    with pytest.raises(ValueError, match="removed every"):
        build_gmsh_msh22_from_topology_density(
            _result([[[0.2]]]), density_threshold=0.5
        )


@pytest.mark.parametrize("threshold", [0, -0.1, 1.1, True, float("nan")])
def test_density_export_rejects_invalid_threshold(threshold):
    with pytest.raises((TypeError, ValueError)):
        build_gmsh_msh22_from_topology_density(
            _result([[[0.9]]]), density_threshold=threshold
        )


def test_density_export_rejects_mismatched_grid_dimensions():
    result = _result([[[0.9, 0.8]]])
    result["density_grid_z_y_x"] = [[[0.9]]]
    with pytest.raises(ValueError, match="x dimension"):
        build_gmsh_msh22_from_topology_density(result, density_threshold=0.5)


def test_density_export_rejects_non_hex8_or_malformed_mesh_metadata():
    result = _result([[[0.9]]])
    result["element_type"] = "C3D4"
    with pytest.raises(ValueError, match="HEX8"):
        build_gmsh_msh22_from_topology_density(result, density_threshold=0.5)


@pytest.mark.parametrize("analysis_type", [None, "2D_plane_stress", "3D_shell", ""])
def test_density_export_rejects_non_3d_analysis_type(analysis_type):
    result = _result([[[0.9]]])
    if analysis_type is None:
        result.pop("analysis_type")
    else:
        result["analysis_type"] = analysis_type
    with pytest.raises(ValueError, match="3D_solid HEX8"):
        build_gmsh_msh22_from_topology_density(result, density_threshold=0.5)
