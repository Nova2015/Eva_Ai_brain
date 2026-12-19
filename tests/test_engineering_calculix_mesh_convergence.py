import pytest

from src.engineering.calculix_mesh_convergence import assess_calculix_mesh_convergence


_SIGNATURE = "a" * 64


def _run(size, nodes, elements, displacement, stress, signature=_SIGNATURE):
    return {
        "analysis_signature": signature,
        "characteristic_element_size_mm": size,
        "node_count": nodes,
        "element_count": elements,
        "result_summary": {
            "displacement": {
                "status": "parsed",
                "maximum_displacement_magnitude": displacement,
            },
            "stress": {
                "status": "parsed",
                "maximum_von_mises_stress": stress,
                "stress_basis": "averaged_nodal",
            },
        },
    }


def test_mesh_convergence_requires_three_progressively_refined_meshes():
    result = assess_calculix_mesh_convergence([
        _run(4.0, 100, 300, 1.00, 100.0),
        _run(2.0, 500, 1800, 1.02, 102.0),
        _run(1.0, 2200, 9000, 1.021, 102.1),
    ])
    assert result["status"] == "converged_screening"
    assert result["mesh_run_count"] == 3
    assert result["last_refinement"]["displacement_relative_change"] == pytest.approx(0.0009794, rel=1e-3)
    assert result["engineering_convergence"] == "screening_only_not_certified"


def test_mesh_convergence_reports_not_converged_when_metrics_change_too_much():
    result = assess_calculix_mesh_convergence([
        _run(4.0, 100, 300, 1.0, 100.0),
        _run(2.0, 500, 1800, 1.1, 120.0),
        _run(1.0, 2200, 9000, 1.3, 150.0),
    ])
    assert result["status"] == "not_converged"


def test_mesh_convergence_rejects_different_analysis_signatures():
    with pytest.raises(ValueError, match="identical analysis signature"):
        assess_calculix_mesh_convergence([
            _run(4.0, 100, 300, 1.0, 100.0),
            _run(2.0, 500, 1800, 1.01, 101.0, "b" * 64),
            _run(1.0, 2200, 9000, 1.02, 102.0),
        ])


@pytest.mark.parametrize("runs", [
    [_run(4.0, 100, 300, 1.0, 100.0), _run(2.0, 500, 1800, 1.0, 100.0)],
    [_run(2.0, 100, 300, 1.0, 100.0), _run(4.0, 500, 1800, 1.0, 100.0), _run(1.0, 2200, 9000, 1.0, 100.0)],
    [_run(4.0, 100, 300, 1.0, 100.0), _run(2.0, 100, 1800, 1.0, 100.0), _run(1.0, 2200, 9000, 1.0, 100.0)],
])
def test_mesh_convergence_rejects_insufficient_or_invalid_refinement(runs):
    with pytest.raises(ValueError):
        assess_calculix_mesh_convergence(runs)


def test_mesh_convergence_rejects_missing_or_invalid_solver_results():
    run = _run(4.0, 100, 300, 1.0, 100.0)
    run["result_summary"]["stress"]["status"] = "missing"
    with pytest.raises(ValueError, match="parsed stress"):
        assess_calculix_mesh_convergence([
            run,
            _run(2.0, 500, 1800, 1.0, 100.0),
            _run(1.0, 2200, 9000, 1.0, 100.0),
        ])


def test_mesh_convergence_rejects_invalid_tolerance():
    with pytest.raises(ValueError, match="relative_tolerance"):
        assess_calculix_mesh_convergence([
            _run(4.0, 100, 300, 1.0, 100.0),
            _run(2.0, 500, 1800, 1.0, 100.0),
            _run(1.0, 2200, 9000, 1.0, 100.0),
        ], relative_tolerance=0)
