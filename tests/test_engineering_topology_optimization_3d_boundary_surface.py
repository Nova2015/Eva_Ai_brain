import pytest

from src.engineering.topology_optimization_3d import (
    build_topology_optimization_3d_boundary_surface,
)


def _result(density):
    nz = len(density)
    ny = len(density[0])
    nx = len(density[0][0])
    return {
        "analysis_type": "3D_solid",
        "element_type": "HEX8",
        "mesh": {
            "nx": nx,
            "ny": ny,
            "nz": nz,
            "domain_mm": [float(nx * 10), float(ny * 20), float(nz * 30)],
        },
        "density_grid_z_y_x": density,
    }


def test_single_hex8_cell_extracts_closed_outward_surface():
    surface = build_topology_optimization_3d_boundary_surface(
        _result([[[0.9]]]), density_threshold=0.5
    )

    assert surface["surface_format"] == "eva-triangulated-boundary-v1"
    assert surface["unit_system"] == "mm"
    assert surface["retained_element_count"] == 1
    assert surface["boundary_quad_count"] == 6
    assert surface["triangle_count"] == 12
    assert surface["vertex_count"] == 8
    assert surface["solid_component_count"] == 1
    assert surface["watertight"] is True
    assert surface["manifold"] is True
    assert surface["orientation"] == "outward"
    assert surface["surface_area_mm2"] == pytest.approx(2200.0)
    assert surface["enclosed_volume_mm3"] == pytest.approx(6000.0)


def test_adjacent_hex8_cells_remove_internal_face_and_share_vertices():
    surface = build_topology_optimization_3d_boundary_surface(
        _result([[[0.9, 0.9]]]), density_threshold=0.5
    )

    assert surface["retained_element_count"] == 2
    assert surface["boundary_quad_count"] == 10
    assert surface["triangle_count"] == 20
    assert surface["vertex_count"] == 12
    assert surface["enclosed_volume_mm3"] == pytest.approx(12000.0)
    assert surface["surface_area_mm2"] == pytest.approx(3200.0)


def test_separated_hex8_cells_are_reported_as_separate_closed_solids():
    surface = build_topology_optimization_3d_boundary_surface(
        _result([[[0.9, 0.1, 0.9]]]), density_threshold=0.5
    )

    assert surface["solid_component_count"] == 2
    assert surface["retained_element_count"] == 2
    assert surface["enclosed_volume_mm3"] == pytest.approx(12000.0)


def test_vertex_touching_cells_are_rejected_as_non_manifold():
    result = _result([
        [[0.9, 0.1], [0.1, 0.1]],
        [[0.1, 0.1], [0.1, 0.9]],
    ])
    with pytest.raises(ValueError, match="non-manifold|touch only at a vertex"):
        build_topology_optimization_3d_boundary_surface(
            result, density_threshold=0.5
        )


def test_edge_touching_cells_are_rejected_as_non_manifold():
    result = _result([[[0.9, 0.1], [0.1, 0.9]]])
    with pytest.raises(ValueError, match="non-manifold|open boundary"):
        build_topology_optimization_3d_boundary_surface(
            result, density_threshold=0.5
        )


@pytest.mark.parametrize("threshold", [0, -0.1, 1.1, True, float("nan")])
def test_boundary_surface_rejects_invalid_threshold(threshold):
    with pytest.raises((TypeError, ValueError)):
        build_topology_optimization_3d_boundary_surface(
            _result([[[0.9]]]), density_threshold=threshold
        )


def test_boundary_surface_rejects_wrong_analysis_type():
    result = _result([[[0.9]]])
    result["analysis_type"] = "3D_shell"
    with pytest.raises(ValueError, match="3D_solid HEX8"):
        build_topology_optimization_3d_boundary_surface(
            result, density_threshold=0.5
        )


def test_boundary_surface_rejects_empty_density_selection():
    with pytest.raises(ValueError, match="removed every"):
        build_topology_optimization_3d_boundary_surface(
            _result([[[0.2]]]), density_threshold=0.5
        )


def test_boundary_surface_rejects_grid_dimension_mismatch():
    result = _result([[[0.9, 0.8]]])
    result["density_grid_z_y_x"] = [[[0.9]]]
    with pytest.raises(ValueError, match="x dimension"):
        build_topology_optimization_3d_boundary_surface(
            result, density_threshold=0.5
        )
