import numpy as np
import pytest

from src.engineering.topology_optimization_3d import (
    _hex8_stiffness, _mesh, optimize_topology_3d_hex8,
)


def _cantilever(**overrides):
    args = {
        "nx": 2, "ny": 1, "nz": 1,
        "length_mm": 20.0, "width_mm": 10.0, "height_mm": 10.0,
        "young_modulus_mpa": 70000.0, "poisson_ratio": 0.3,
        "volume_fraction": 0.5,
        "loads": [{"node_id": 12, "dof": "z", "value": -10.0}],
        "fixed_dofs": [
            {"node_id": node, "dof": dof}
            for node in (1, 4, 7, 10) for dof in ("x", "y", "z")
        ],
        "owner_id": "owner", "actor_id": "owner", "approved": True,
        "max_iterations": 4, "filter_radius_elements": 1.6,
    }
    args.update(overrides)
    return args


def test_hex8_element_stiffness_is_symmetric_and_has_six_rigid_modes():
    ke = _hex8_stiffness(10.0, 8.0, 6.0, 210000.0, 0.3)
    np.testing.assert_allclose(ke, ke.T, rtol=0.0, atol=1e-8)
    eigenvalues = np.linalg.eigvalsh(ke)
    assert np.count_nonzero(eigenvalues < 1e-7 * eigenvalues[-1]) == 6
    assert eigenvalues[-1] > 0


def test_3d_mesh_has_expected_hex8_node_order_and_counts():
    coords, conn, centers, sizes, node_id = _mesh(2, 1, 1, 20.0, 10.0, 10.0)
    assert coords.shape == (12, 3)
    assert conn.shape == (2, 8)
    assert centers.shape == (2, 3)
    assert sizes == (10.0, 10.0, 10.0)
    assert conn[0].tolist() == [0, 1, 4, 3, 6, 7, 10, 9]
    assert node_id(2, 1, 1) == 11


def test_3d_hex8_simp_cantilever_returns_bounded_finite_result():
    result = optimize_topology_3d_hex8(**_cantilever())
    assert result["element_type"] == "HEX8"
    assert result["analysis_type"] == "3D_solid"
    assert result["mesh"]["element_count"] == 2
    assert result["mesh"]["node_count"] == 12
    assert result["compliance"] > 0 and np.isfinite(result["compliance"])
    assert result["volume_fraction_achieved"] <= 0.50000001
    assert result["volume_constraint_satisfied"] is True
    assert len(result["density_grid_z_y_x"]) == 1
    assert len(result["density_grid_z_y_x"][0]) == 1
    assert len(result["density_grid_z_y_x"][0][0]) == 2
    assert result["external_solver_invoked"] is False
    assert result["geometry_export_performed"] is False
    assert result["machine_or_controller_started"] is False


def test_3d_optimizer_rejects_actor_mismatch_and_missing_approval():
    with pytest.raises(PermissionError, match="data owner"):
        optimize_topology_3d_hex8(**_cantilever(actor_id="other"))
    with pytest.raises(PermissionError, match="Explicit caller approval"):
        optimize_topology_3d_hex8(**_cantilever(approved=False))


@pytest.mark.parametrize("changes, error", [
    ({"nx": 0}, ValueError),
    ({"nx": 5001}, ValueError),
    ({"poisson_ratio": 0.5}, ValueError),
    ({"volume_fraction": 1.0}, ValueError),
    ({"loads": [{"node_id": 999, "dof": "z", "value": -1}]}, ValueError),
    ({"loads": [{"node_id": 12, "dof": "q", "value": -1}]}, ValueError),
    ({"fixed_dofs": []}, ValueError),
    ({"young_modulus_mpa": float("nan")}, ValueError),
])
def test_3d_optimizer_rejects_invalid_inputs(changes, error):
    with pytest.raises(error):
        optimize_topology_3d_hex8(**_cantilever(**changes))


def test_3d_optimizer_rejects_unstable_unconstrained_model():
    args = _cantilever(fixed_dofs=[
        {"node_id": 1, "dof": "x"},
        {"node_id": 1, "dof": "y"},
        {"node_id": 1, "dof": "z"},
    ])
    with pytest.raises(ValueError, match="singular|unsolvable"):
        optimize_topology_3d_hex8(**args)
