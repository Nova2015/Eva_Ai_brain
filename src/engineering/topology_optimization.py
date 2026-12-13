"""Local 2D Q4 plane-stress SIMP topology optimization.

This module performs numerical optimization only. It does not invoke an external
solver, create CAD geometry, export files, or start a machine/controller.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

import numpy as np
from scipy.sparse import coo_matrix, csr_matrix
from scipy.sparse.linalg import MatrixRankWarning, spsolve
from scipy.spatial import cKDTree
import warnings


_MAX_ELEMENTS = 10_000
_MAX_ITERATIONS = 500
_MAX_FILTER_NEIGHBORS = 2_000_000
_DOF_MAP = {"x": 0, "y": 1}


def _finite_number(name: str, value: Any, *, minimum: float | None = None,
                   maximum: float | None = None, strict_minimum: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.number)):
        raise TypeError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if minimum is not None and (result <= minimum if strict_minimum else result < minimum):
        relation = "greater than" if strict_minimum else "at least"
        raise ValueError(f"{name} must be {relation} {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return result


def _positive_int(name: str, value: Any, *, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must be at most {maximum}")
    return value


def _dof_index(value: Any) -> int:
    if isinstance(value, str) and value.lower() in _DOF_MAP:
        return _DOF_MAP[value.lower()]
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return value
    raise ValueError("dof must be 'x', 'y', 0 or 1")


def _parse_loads(loads: Sequence[Mapping[str, Any]], node_count: int) -> dict[int, float]:
    if not isinstance(loads, Sequence) or isinstance(loads, (str, bytes)) or not loads:
        raise ValueError("At least one concentrated load is required")
    result: dict[int, float] = {}
    for item in loads:
        if not isinstance(item, Mapping):
            raise TypeError("Each load must be a mapping")
        node = item.get("node_id")
        if isinstance(node, bool) or not isinstance(node, int) or not 1 <= node <= node_count:
            raise ValueError("Load node_id must be a valid 1-based node ID")
        dof = _dof_index(item.get("dof"))
        value = _finite_number("load value", item.get("value"))
        index = 2 * (node - 1) + dof
        result[index] = result.get(index, 0.0) + value
    if not any(value != 0.0 for value in result.values()):
        raise ValueError("At least one non-zero concentrated load is required")
    return result


def _parse_fixed_dofs(fixed_dofs: Sequence[Mapping[str, Any]], node_count: int) -> np.ndarray:
    if not isinstance(fixed_dofs, Sequence) or isinstance(fixed_dofs, (str, bytes)):
        raise TypeError("fixed_dofs must be a sequence")
    indices: set[int] = set()
    for item in fixed_dofs:
        if not isinstance(item, Mapping):
            raise TypeError("Each fixed DOF must be a mapping")
        node = item.get("node_id")
        if isinstance(node, bool) or not isinstance(node, int) or not 1 <= node <= node_count:
            raise ValueError("Fixed DOF node_id must be a valid 1-based node ID")
        indices.add(2 * (node - 1) + _dof_index(item.get("dof")))
    if not indices:
        raise ValueError("At least one fixed degree of freedom is required")
    return np.asarray(sorted(indices), dtype=np.int64)


def _element_stiffness(dx: float, dy: float, thickness: float,
                       young: float, poisson: float) -> np.ndarray:
    """Q4 plane-stress stiffness using 2x2 Gauss integration."""
    constitutive = young / (1.0 - poisson * poisson) * np.array(
        [[1.0, poisson, 0.0],
         [poisson, 1.0, 0.0],
         [0.0, 0.0, (1.0 - poisson) / 2.0]], dtype=float
    )
    coordinates = np.array(
        [[0.0, 0.0], [dx, 0.0], [dx, dy], [0.0, dy]], dtype=float
    )
    ke = np.zeros((8, 8), dtype=float)
    gauss = (-1.0 / math.sqrt(3.0), 1.0 / math.sqrt(3.0))
    for xi in gauss:
        for eta in gauss:
            dnat = 0.25 * np.array([
                [-(1 - eta), -(1 - xi)],
                [ (1 - eta), -(1 + xi)],
                [ (1 + eta),  (1 + xi)],
                [-(1 + eta),  (1 - xi)],
            ], dtype=float)
            jacobian = coordinates.T @ dnat
            determinant = float(np.linalg.det(jacobian))
            if determinant <= 0 or not math.isfinite(determinant):
                raise ValueError("Invalid element Jacobian")
            derivatives = dnat @ np.linalg.inv(jacobian)
            b = np.zeros((3, 8), dtype=float)
            for node in range(4):
                dndx, dndy = derivatives[node]
                b[0, 2 * node] = dndx
                b[1, 2 * node + 1] = dndy
                b[2, 2 * node] = dndy
                b[2, 2 * node + 1] = dndx
            ke += b.T @ constitutive @ b * determinant * thickness
    return ke


def _mesh(nx: int, ny: int, length: float, height: float):
    dx, dy = length / nx, height / ny
    node_count = (nx + 1) * (ny + 1)
    coordinates = np.zeros((node_count, 2), dtype=float)
    for j in range(ny + 1):
        for i in range(nx + 1):
            node = j * (nx + 1) + i
            coordinates[node] = (i * dx, j * dy)
    connectivity = np.zeros((nx * ny, 4), dtype=np.int64)
    centroids = np.zeros((nx * ny, 2), dtype=float)
    element = 0
    for j in range(ny):
        for i in range(nx):
            n1 = j * (nx + 1) + i
            nodes = (n1, n1 + 1, n1 + nx + 2, n1 + nx + 1)
            connectivity[element] = nodes
            centroids[element] = ((i + 0.5) * dx, (j + 0.5) * dy)
            element += 1
    return coordinates, connectivity, centroids, dx, dy


def _build_filter(centroids: np.ndarray, radius: float) -> csr_matrix:
    """Build the compact sensitivity filter using spatial neighbor queries."""
    count = len(centroids)
    if count == 0:
        raise ValueError("Sensitivity filter requires at least one element centroid")
    if not np.all(np.isfinite(centroids)):
        raise ValueError("Sensitivity filter centroids must be finite")

    tree = cKDTree(centroids)
    rows: list[int] = []
    cols: list[int] = []
    values: list[float] = []
    neighbor_count = 0
    for i in range(count):
        neighbors = tree.query_ball_point(centroids[i], r=radius, workers=1)
        neighbor_count += len(neighbors)
        if neighbor_count > _MAX_FILTER_NEIGHBORS:
            raise ValueError(
                "Sensitivity filter exceeds the "
                f"{_MAX_FILTER_NEIGHBORS} neighbor-entry safety limit"
            )
        delta = centroids[neighbors] - centroids[i]
        distances = np.linalg.norm(delta, axis=1)
        for j, distance in zip(neighbors, distances):
            weight = radius - float(distance)
            if weight > 0:
                rows.append(i)
                cols.append(int(j))
                values.append(weight)

    matrix = coo_matrix((values, (rows, cols)), shape=(count, count)).tocsr()
    row_sums = np.asarray(matrix.sum(axis=1)).ravel()
    if np.any(row_sums <= 0):
        raise ValueError("Sensitivity filter radius is too small")
    return matrix


def _assemble_and_solve(density: np.ndarray, connectivity: np.ndarray,
                        ke: np.ndarray, force: np.ndarray,
                        fixed: np.ndarray, penalization: float,
                        minimum_density: float):
    element_count = len(connectivity)
    edofs = np.empty((element_count, 8), dtype=np.int64)
    for e, nodes in enumerate(connectivity):
        for local, node in enumerate(nodes):
            edofs[e, 2 * local] = 2 * node
            edofs[e, 2 * local + 1] = 2 * node + 1
    stiffness_values = []
    stiffness_rows = []
    stiffness_cols = []
    scale = minimum_density + (1.0 - minimum_density) * density ** penalization
    for e in range(element_count):
        dofs = edofs[e]
        stiffness_values.extend((ke * scale[e]).ravel())
        stiffness_rows.extend(np.repeat(dofs, 8))
        stiffness_cols.extend(np.tile(dofs, 8))
    ndof = len(force)
    stiffness = coo_matrix(
        (stiffness_values, (stiffness_rows, stiffness_cols)),
        shape=(ndof, ndof)
    ).tocsr()
    free = np.setdiff1d(np.arange(ndof), fixed, assume_unique=False)
    displacement = np.zeros(ndof, dtype=float)
    if not len(free):
        raise ValueError("All degrees of freedom are fixed")
    with warnings.catch_warnings():
        warnings.simplefilter("error", MatrixRankWarning)
        try:
            displacement[free] = spsolve(stiffness[free][:, free], force[free])
        except (MatrixRankWarning, RuntimeError, ValueError) as exc:
            raise ValueError("Structural stiffness matrix is singular or unsolvable") from exc
    if not np.all(np.isfinite(displacement)):
        raise ValueError("Structural solution contains non-finite displacement")
    element_u = displacement[edofs]
    energy = np.einsum("ei,ij,ej->e", element_u, ke, element_u)
    compliance = float(np.dot(force, displacement))
    if not math.isfinite(compliance) or compliance <= 0:
        raise ValueError("Structural compliance must be finite and positive")
    sensitivities = -penalization * (1.0 - minimum_density) * (
        density ** (penalization - 1.0)
    ) * energy
    return compliance, sensitivities


def _optimality_criteria(density: np.ndarray, sensitivity: np.ndarray,
                         volume_fraction: float, move_limit: float,
                         minimum_density: float) -> np.ndarray:
    negative = np.minimum(sensitivity, -1e-30)

    def candidate_for(multiplier: float) -> np.ndarray:
        return np.maximum(
            minimum_density,
            np.maximum(
                density - move_limit,
                np.minimum(
                    1.0,
                    np.minimum(
                        density + move_limit,
                        density * np.sqrt(np.maximum(0.0, -negative / multiplier))
                    )
                )
            )
        )

    # Sensitivity magnitudes scale with material stiffness and load units;
    # bracket the Lagrange multiplier instead of assuming it is below one.
    low, high = 0.0, 1.0
    candidate = candidate_for(high)
    while float(np.mean(candidate)) > volume_fraction and high < 1e30:
        high *= 2.0
        candidate = candidate_for(high)
    if float(np.mean(candidate)) > volume_fraction:
        raise ValueError("Could not bracket the volume constraint multiplier")

    for _ in range(100):
        multiplier = 0.5 * (low + high)
        candidate = candidate_for(multiplier)
        if float(np.mean(candidate)) > volume_fraction:
            low = multiplier
        else:
            high = multiplier
        if high - low <= 1e-12 * max(1.0, high):
            break
    return candidate


def _optimize_topology_2d(
    *,
    nx: int,
    ny: int,
    length_mm: float,
    height_mm: float,
    thickness_mm: float,
    young_modulus_mpa: float,
    poisson_ratio: float,
    volume_fraction: float,
    loads: Sequence[Mapping[str, Any]],
    fixed_dofs: Sequence[Mapping[str, Any]],
    owner_id: str,
    actor_id: str,
    approved: bool,
    penalization: float = 3.0,
    filter_radius_elements: float = 1.5,
    minimum_density: float = 0.001,
    max_iterations: int = 100,
    convergence_tolerance: float = 0.01,
    move_limit: float = 0.2,
) -> dict[str, Any]:
    """Run owner-gated 2D plane-stress SIMP compliance minimization."""
    nx = _positive_int("nx", nx)
    ny = _positive_int("ny", ny)
    if nx * ny > _MAX_ELEMENTS:
        raise ValueError(f"Mesh exceeds the {_MAX_ELEMENTS} element safety limit")
    max_iterations = _positive_int("max_iterations", max_iterations, maximum=_MAX_ITERATIONS)
    length = _finite_number("length_mm", length_mm, minimum=0.0, strict_minimum=True)
    height = _finite_number("height_mm", height_mm, minimum=0.0, strict_minimum=True)
    thickness = _finite_number("thickness_mm", thickness_mm, minimum=0.0, strict_minimum=True)
    young = _finite_number("young_modulus_mpa", young_modulus_mpa, minimum=0.0, strict_minimum=True)
    poisson = _finite_number("poisson_ratio", poisson_ratio, minimum=-0.99, maximum=0.49)
    if poisson <= -1.0 or poisson >= 0.5:
        raise ValueError("poisson_ratio must be in the stable plane-stress range (-1, 0.5)")
    volume = _finite_number("volume_fraction", volume_fraction, minimum=0.0, maximum=1.0)
    if not 0.0 < volume < 1.0:
        raise ValueError("volume_fraction must be strictly between 0 and 1")
    penalty = _finite_number("penalization", penalization, minimum=1.0, maximum=5.0)
    min_density = _finite_number("minimum_density", minimum_density, minimum=1e-6, maximum=0.1)
    radius_elements = _finite_number("filter_radius_elements", filter_radius_elements,
                                     minimum=0.0, strict_minimum=True, maximum=20.0)
    tolerance = _finite_number("convergence_tolerance", convergence_tolerance,
                               minimum=0.0, strict_minimum=True, maximum=0.1)
    move = _finite_number("move_limit", move_limit, minimum=0.0, maximum=0.5)
    if move <= 0:
        raise ValueError("move_limit must be positive")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("owner_id is required")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if actor_id != owner_id:
        raise PermissionError("Only the data owner may request topology optimization")
    if approved is not True:
        raise PermissionError("Explicit caller approval is required for topology optimization")

    coordinates, connectivity, centroids, dx, dy = _mesh(nx, ny, length, height)
    node_count = len(coordinates)
    force = np.zeros(2 * node_count, dtype=float)
    for index, value in _parse_loads(loads, node_count).items():
        force[index] = value
    fixed = _parse_fixed_dofs(fixed_dofs, node_count)
    if np.all(np.isin(np.arange(len(force)), fixed)):
        raise ValueError("All degrees of freedom are fixed")
    ke = _element_stiffness(dx, dy, thickness, young, poisson)
    filter_matrix = _build_filter(centroids, radius_elements * min(dx, dy))
    filter_sums = np.asarray(filter_matrix.sum(axis=1)).ravel()

    density = np.full(nx * ny, volume, dtype=float)
    history: list[dict[str, float]] = []
    converged = False
    compliance = float("nan")
    for iteration in range(1, max_iterations + 1):
        compliance, raw_sensitivity = _assemble_and_solve(
            density, connectivity, ke, force, fixed, penalty, min_density
        )
        filtered = np.asarray(
            filter_matrix @ (density * raw_sensitivity)
        ).ravel() / (filter_sums * np.maximum(density, min_density))
        updated = _optimality_criteria(density, filtered, volume, move, min_density)
        change = float(np.max(np.abs(updated - density)))
        density = updated
        history.append({
            "iteration": float(iteration),
            "compliance_before_update": compliance,
            "volume_fraction_after_update": float(np.mean(density)),
            "max_density_change": change,
        })
        if change <= tolerance:
            converged = True
            break

    # Re-evaluate the exact returned density, rather than reporting the preceding iterate.
    compliance, _ = _assemble_and_solve(
        density, connectivity, ke, force, fixed, penalty, min_density
    )
    achieved = float(np.mean(density))
    return {
        "status": "converged" if converged else "max_iterations_reached",
        "method": "SIMP",
        "element_type": "Q4",
        "analysis_type": "2D_plane_stress",
        "objective": "minimize_compliance",
        "mesh": {
            "nx": nx, "ny": ny, "node_count": node_count,
            "element_count": nx * ny, "element_size_mm": [dx, dy],
            "domain_mm": [length, height],
        },
        "material": {
            "young_modulus_mpa": young, "poisson_ratio": poisson,
            "minimum_density": min_density, "penalization": penalty,
        },
        "compliance": compliance,
        "volume_fraction_target": volume,
        "volume_fraction_achieved": achieved,
        "volume_constraint_satisfied": achieved <= volume + 1e-8,
        "iterations": len(history),
        "convergence_tolerance": tolerance,
        "last_max_density_change": history[-1]["max_density_change"],
        "density_grid_bottom_to_top": density.reshape((ny, nx)).tolist(),
        "history": history,
        "approval": {
            "approved": True, "owner_id": owner_id, "actor_id": actor_id,
            "approval_token_verified": False,
        },
        "external_solver_invoked": False,
        "solver_execution_performed": False,
        "geometry_export_performed": False,
        "machine_or_controller_started": False,
    }



def build_topology_optimization_identity(
    request_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str
) -> str:
    """Return a stable approval identity for the exact governed JSON request."""
    from . import execution_policy

    record = execution_policy._validate_artifact_scope(
        request_data_id, owner_id=owner_id,
        workspace_id=workspace_id, actor_id=actor_id,
    )
    import hashlib

    identity_payload = (
        "eva-topology-optimization-2d-v1:"
        + request_data_id + ":" + record["sha256"]
    )
    return hashlib.sha256(identity_payload.encode("utf-8")).hexdigest()


def run_governed_topology_optimization(
    request_data_id: str,
    approval_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, Any]:
    """Run a governed JSON request only after consuming its one-use EVA approval."""
    import json
    from pathlib import Path
    from . import execution_policy
    from ..data_governance import get_record, sha256_file

    identity = build_topology_optimization_identity(
        request_data_id, owner_id=owner_id,
        workspace_id=workspace_id, actor_id=actor_id,
    )
    record = get_record(request_data_id)
    if record is None:
        raise KeyError("Governed topology request was not found")
    path = Path(record["file_path"])
    if path.is_symlink() or not path.is_file():
        raise PermissionError("Governed topology request must be a regular non-symlink file")
    try:
        request_bytes = path.read_bytes()
    except OSError as exc:
        raise ValueError("Governed topology request could not be read") from exc
    import hashlib
    if hashlib.sha256(request_bytes).hexdigest() != record.get("sha256"):
        raise ValueError("Governed topology request SHA-256 changed")
    try:
        payload = json.loads(request_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Governed topology request must contain valid UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("Governed topology request must be a JSON object")
    forbidden = {"owner_id", "actor_id", "approved", "approval_id", "workspace_id"}
    if forbidden.intersection(payload):
        raise ValueError("Governed topology JSON must not contain identity or approval fields")
    allowed = {
        "nx", "ny", "length_mm", "height_mm", "thickness_mm",
        "young_modulus_mpa", "poisson_ratio", "volume_fraction",
        "loads", "fixed_dofs", "penalization", "filter_radius_elements",
        "minimum_density", "max_iterations", "convergence_tolerance", "move_limit",
    }
    unknown = set(payload) - allowed
    required = allowed - {
        "penalization", "filter_radius_elements", "minimum_density",
        "max_iterations", "convergence_tolerance", "move_limit",
    }
    if unknown or required - set(payload):
        raise ValueError(
            "Governed topology request has unsupported or missing fields"
        )

    execution_policy.consume_execution_approval(
        approval_id, request_data_id, tool_id="topology_optimization_2d",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        execution_identity=identity,
    )
    result = _optimize_topology_2d(
        **payload, owner_id=owner_id, actor_id=actor_id, approved=True,
    )
    result["approval"] = {
        "approved": True,
        "owner_id": owner_id,
        "actor_id": actor_id,
        "approval_token_verified": True,
        "approval_id": approval_id,
        "request_data_id": request_data_id,
        "execution_identity": identity,
    }

    # Persist the numerical result as a separate, owner-scoped governed artifact.
    import os
    import shutil
    import tempfile
    from ..data_governance import register_import, record_governance_event

    configured_root = Path(os.getenv(
        "EVA_ENGINEERING_SANDBOX_DIR",
        str(Path(__file__).resolve().parents[2] / "data" / "engineering" / "sandbox"),
    )).expanduser()
    if configured_root.is_symlink():
        raise PermissionError("Topology result root must not be a symlink")
    configured_root.mkdir(parents=True, exist_ok=True)
    result_root = configured_root.resolve(strict=True)
    if not result_root.is_dir():
        raise ValueError("Topology result root must be a directory")

    result_dir = Path(tempfile.mkdtemp(prefix="topology-result-", dir=str(result_root)))
    registered_data_id = None
    try:
        result_path = result_dir / "topology_result.json"
        with result_path.open("x", encoding="utf-8", newline="\\n") as handle:
            json.dump(result, handle, sort_keys=True, separators=(",", ":"), allow_nan=False)
            handle.write("\\n")
            handle.flush()
            os.fsync(handle.fileno())
        result_path.chmod(0o400)

        inherited_permissions = record.get("permissions") or {}
        result_permissions = {
            "read": list(inherited_permissions.get("read", [owner_id])),
            "write": list(inherited_permissions.get("write", [owner_id])),
        }
        # Numerical results are data, not executable inputs or deletion grants.
        imported = register_import(
            result_path,
            source="engineering_generated:topology_optimization_result",
            owner_id=owner_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            classification=record["classification"],
            permissions=result_permissions,
            project_id=record.get("project_id"),
            component_id=record.get("component_id"),
        )
        registered_data_id = imported["data_id"]
        if sha256_file(result_path) != imported["sha256"]:
            raise PermissionError("Topology result SHA-256 changed after governance registration")
        record_governance_event(
            request_data_id, "topology_optimization_completed",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={
                "result_data_id": imported["data_id"],
                "result_sha256": imported["sha256"],
                "result_size_bytes": imported["size_bytes"],
                "approval_id": approval_id,
            },
        )
        result["result_artifact"] = {
            "data_id": imported["data_id"],
            "sha256": imported["sha256"],
            "size_bytes": imported["size_bytes"],
            "classification": imported["classification"],
            "project_id": imported.get("project_id"),
            "component_id": imported.get("component_id"),
            "file_path": imported["file_path"],
            "source": imported["source"],
        }
    except Exception:
        # Once registered, keep the artifact on disk even if a later audit step fails;
        # deleting it would leave a dangling Governance record.
        if registered_data_id is None and result_dir.exists():
            shutil.rmtree(result_dir, ignore_errors=True)
        raise
    return result
