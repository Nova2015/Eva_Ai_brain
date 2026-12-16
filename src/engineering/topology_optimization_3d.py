"""Local 3D HEX8 solid SIMP topology optimization.

Numerical optimization only: no external solver, CAD export, artifact writes,
or machine/controller execution. Governed execution is intentionally separate.
"""
from __future__ import annotations

import math
import warnings
from typing import Any, Mapping, Sequence

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import MatrixRankWarning, spsolve
from scipy.spatial import cKDTree

_MAX_ELEMENTS = 5_000
_MAX_ITERATIONS = 300
_MAX_FILTER_NEIGHBORS = 2_000_000
_DOF_MAP = {"x": 0, "y": 1, "z": 2}
_SIGNS = np.asarray([
    [-1, -1, -1], [1, -1, -1], [1, 1, -1], [-1, 1, -1],
    [-1, -1, 1], [1, -1, 1], [1, 1, 1], [-1, 1, 1],
], dtype=float)


def _number(name: str, value: Any, low: float | None = None,
            high: float | None = None, strict: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.number)):
        raise TypeError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if low is not None and (result <= low if strict else result < low):
        raise ValueError(f"{name} is outside its allowed range")
    if high is not None and result > high:
        raise ValueError(f"{name} is outside its allowed range")
    return result


def _positive_int(name: str, value: Any, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0 or (maximum is not None and value > maximum):
        raise ValueError(f"{name} is outside its allowed range")
    return value


def _dof(value: Any) -> int:
    if isinstance(value, str) and value.lower() in _DOF_MAP:
        return _DOF_MAP[value.lower()]
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1, 2):
        return value
    raise ValueError("dof must be x, y, z, 0, 1 or 2")


def _parse_conditions(items: Sequence[Mapping[str, Any]], node_count: int,
                      *, loads: bool) -> dict[int, float] | np.ndarray:
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise TypeError("loads and fixed_dofs must be sequences")
    if loads and not items:
        raise ValueError("At least one concentrated load is required")
    values: dict[int, float] = {}
    for item in items:
        if not isinstance(item, Mapping):
            raise TypeError("Each boundary condition must be a mapping")
        node = item.get("node_id")
        if isinstance(node, bool) or not isinstance(node, int) or not 1 <= node <= node_count:
            raise ValueError("node_id must be a valid 1-based node ID")
        index = 3 * (node - 1) + _dof(item.get("dof"))
        if loads:
            value = _number("load value", item.get("value"))
            values[index] = values.get(index, 0.0) + value
    if loads:
        if not any(v != 0.0 for v in values.values()):
            raise ValueError("At least one non-zero concentrated load is required")
        return values
    for item in items:
        node = item["node_id"]
        values[3 * (node - 1) + _dof(item.get("dof"))] = 0.0
    if not values:
        raise ValueError("At least one fixed degree of freedom is required")
    return np.asarray(sorted(values), dtype=np.int64)


def _hex8_stiffness(dx: float, dy: float, dz: float,
                    young: float, poisson: float) -> np.ndarray:
    """Isotropic 3D elasticity HEX8 stiffness, 2x2x2 Gauss integration."""
    lam = young * poisson / ((1.0 + poisson) * (1.0 - 2.0 * poisson))
    mu = young / (2.0 * (1.0 + poisson))
    constitutive = np.zeros((6, 6), dtype=float)
    constitutive[:3, :3] = lam
    np.fill_diagonal(constitutive[:3, :3], lam + 2.0 * mu)
    constitutive[3, 3] = constitutive[4, 4] = constitutive[5, 5] = mu
    ke = np.zeros((24, 24), dtype=float)
    scale = np.asarray([2.0 / dx, 2.0 / dy, 2.0 / dz])
    g = 1.0 / math.sqrt(3.0)
    for xi in (-g, g):
        for eta in (-g, g):
            for zeta in (-g, g):
                deriv_nat = np.empty((8, 3), dtype=float)
                for n, (sx, sy, sz) in enumerate(_SIGNS):
                    deriv_nat[n] = (
                        sx * (1 + sy * eta) * (1 + sz * zeta) / 8.0,
                        sy * (1 + sx * xi) * (1 + sz * zeta) / 8.0,
                        sz * (1 + sx * xi) * (1 + sy * eta) / 8.0,
                    )
                deriv = deriv_nat * scale
                b = np.zeros((6, 24), dtype=float)
                for n, (gx, gy, gz) in enumerate(deriv):
                    c = 3 * n
                    b[0, c] = gx
                    b[1, c + 1] = gy
                    b[2, c + 2] = gz
                    b[3, c] = gy
                    b[3, c + 1] = gx
                    b[4, c + 1] = gz
                    b[4, c + 2] = gy
                    b[5, c] = gz
                    b[5, c + 2] = gx
                det_j = dx * dy * dz / 8.0
                ke += b.T @ constitutive @ b * det_j
    return ke


def _mesh(nx: int, ny: int, nz: int, lx: float, ly: float, lz: float):
    dx, dy, dz = lx / nx, ly / ny, lz / nz
    node_id = lambda i, j, k: (k * (ny + 1) + j) * (nx + 1) + i
    coordinates = np.empty(((nx + 1) * (ny + 1) * (nz + 1), 3), dtype=float)
    for k in range(nz + 1):
        for j in range(ny + 1):
            for i in range(nx + 1):
                coordinates[node_id(i, j, k)] = (i * dx, j * dy, k * dz)
    connectivity = np.empty((nx * ny * nz, 8), dtype=np.int64)
    centroids = np.empty((nx * ny * nz, 3), dtype=float)
    e = 0
    for k in range(nz):
        for j in range(ny):
            for i in range(nx):
                connectivity[e] = (
                    node_id(i, j, k), node_id(i + 1, j, k),
                    node_id(i + 1, j + 1, k), node_id(i, j + 1, k),
                    node_id(i, j, k + 1), node_id(i + 1, j, k + 1),
                    node_id(i + 1, j + 1, k + 1), node_id(i, j + 1, k + 1),
                )
                centroids[e] = ((i + .5) * dx, (j + .5) * dy, (k + .5) * dz)
                e += 1
    return coordinates, connectivity, centroids, (dx, dy, dz), node_id


def _filter(centroids: np.ndarray, radius: float):
    tree = cKDTree(centroids)
    rows: list[int] = []
    cols: list[int] = []
    data: list[float] = []
    count = 0
    for i, point in enumerate(centroids):
        neighbors = tree.query_ball_point(point, radius, workers=1)
        count += len(neighbors)
        if count > _MAX_FILTER_NEIGHBORS:
            raise ValueError("3D sensitivity filter exceeds neighbor-entry safety limit")
        distances = np.linalg.norm(centroids[neighbors] - point, axis=1)
        for j, distance in zip(neighbors, distances):
            weight = radius - float(distance)
            if weight > 0:
                rows.append(i); cols.append(int(j)); data.append(weight)
    matrix = coo_matrix((data, (rows, cols)), shape=(len(centroids),) * 2).tocsr()
    sums = np.asarray(matrix.sum(axis=1)).ravel()
    if np.any(sums <= 0):
        raise ValueError("filter_radius_elements is too small")
    return matrix, sums


def _solve(density: np.ndarray, connectivity: np.ndarray, ke: np.ndarray,
           force: np.ndarray, fixed: np.ndarray, penalty: float,
           minimum: float):
    edofs = (3 * connectivity[:, :, None] + np.arange(3)).reshape(-1, 24)
    scale = minimum + (1.0 - minimum) * density ** penalty
    rows = np.repeat(edofs, 24, axis=1).ravel()
    cols = np.tile(edofs, (1, 24)).ravel()
    vals = (scale[:, None, None] * ke[None, :, :]).ravel()
    stiffness = coo_matrix((vals, (rows, cols)), shape=(len(force),) * 2).tocsr()
    free = np.setdiff1d(np.arange(len(force)), fixed, assume_unique=False)
    if not len(free):
        raise ValueError("All degrees of freedom are fixed")
    displacement = np.zeros(len(force), dtype=float)
    with warnings.catch_warnings():
        warnings.simplefilter("error", MatrixRankWarning)
        try:
            displacement[free] = spsolve(stiffness[free][:, free], force[free])
        except (MatrixRankWarning, RuntimeError, ValueError) as exc:
            raise ValueError("3D structural stiffness matrix is singular or unsolvable") from exc
    if not np.all(np.isfinite(displacement)):
        raise ValueError("3D solution contains non-finite displacement")
    # Sparse direct solvers may return a finite vector for a singular system
    # without raising MatrixRankWarning. Verify equilibrium on the free DOFs.
    residual = stiffness[free][:, free] @ displacement[free] - force[free]
    residual_norm = float(np.linalg.norm(residual))
    force_norm = float(np.linalg.norm(force[free]))
    if not math.isfinite(residual_norm) or residual_norm > 1e-8 * max(force_norm, 1.0):
        raise ValueError("3D structural stiffness matrix is singular or unsolvable")
    ue = displacement[edofs]
    energy = np.einsum("ei,ij,ej->e", ue, ke, ue)
    compliance = float(force @ displacement)
    if not math.isfinite(compliance) or compliance <= 0:
        raise ValueError("3D compliance must be finite and positive")
    sensitivity = -penalty * (1.0 - minimum) * density ** (penalty - 1.0) * energy
    return compliance, sensitivity


def _oc(density: np.ndarray, sensitivity: np.ndarray, volume: float,
        move: float, minimum: float) -> np.ndarray:
    negative = np.minimum(sensitivity, -1e-30)
    def candidate(multiplier: float):
        return np.maximum(minimum, np.maximum(
            density - move, np.minimum(1.0, np.minimum(
                density + move, density * np.sqrt(np.maximum(0.0, -negative / multiplier))
            ))
        ))
    low, high = 0.0, 1.0
    trial = candidate(high)
    while float(np.mean(trial)) > volume and high < 1e30:
        high *= 2.0
        trial = candidate(high)
    if float(np.mean(trial)) > volume:
        raise ValueError("Could not bracket the 3D volume constraint multiplier")
    for _ in range(100):
        mid = 0.5 * (low + high)
        trial = candidate(mid)
        if float(np.mean(trial)) > volume:
            low = mid
        else:
            high = mid
        if high - low <= 1e-12 * max(1.0, high):
            break
    return trial


def optimize_topology_3d_hex8(
    *, nx: int, ny: int, nz: int,
    length_mm: float, width_mm: float, height_mm: float,
    young_modulus_mpa: float, poisson_ratio: float, volume_fraction: float,
    loads: Sequence[Mapping[str, Any]], fixed_dofs: Sequence[Mapping[str, Any]],
    owner_id: str, actor_id: str, approved: bool,
    penalization: float = 3.0, filter_radius_elements: float = 1.5,
    minimum_density: float = 0.001, max_iterations: int = 80,
    convergence_tolerance: float = 0.01, move_limit: float = 0.2,
) -> dict[str, Any]:
    """Run owner-gated 3D solid HEX8 SIMP compliance minimization."""
    nx = _positive_int("nx", nx); ny = _positive_int("ny", ny); nz = _positive_int("nz", nz)
    element_count = nx * ny * nz
    if element_count > _MAX_ELEMENTS:
        raise ValueError(f"3D mesh exceeds {_MAX_ELEMENTS} element safety limit")
    node_count = (nx + 1) * (ny + 1) * (nz + 1)
    if 3 * node_count > 150_000:
        raise ValueError("3D mesh exceeds 150000 degree-of-freedom safety limit")
    iterations = _positive_int("max_iterations", max_iterations, _MAX_ITERATIONS)
    lx = _number("length_mm", length_mm, 0, strict=True)
    ly = _number("width_mm", width_mm, 0, strict=True)
    lz = _number("height_mm", height_mm, 0, strict=True)
    young = _number("young_modulus_mpa", young_modulus_mpa, 0, strict=True)
    poisson = _number("poisson_ratio", poisson_ratio, -0.99, 0.49)
    if not -1.0 < poisson < 0.5:
        raise ValueError("poisson_ratio must be in the stable 3D isotropic range (-1, 0.5)")
    volume = _number("volume_fraction", volume_fraction, 0, 1)
    if not 0 < volume < 1:
        raise ValueError("volume_fraction must be strictly between 0 and 1")
    penalty = _number("penalization", penalization, 1, 5)
    minimum = _number("minimum_density", minimum_density, 1e-6, 0.1)
    radius = _number("filter_radius_elements", filter_radius_elements, 0, 20, strict=True)
    tolerance = _number("convergence_tolerance", convergence_tolerance, 0, 0.1, strict=True)
    move = _number("move_limit", move_limit, 0, 0.5, strict=True)
    if not isinstance(owner_id, str) or not owner_id.strip() or not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("owner_id and actor_id are required")
    if actor_id != owner_id:
        raise PermissionError("Only the data owner may request 3D topology optimization")
    if approved is not True:
        raise PermissionError("Explicit caller approval is required for 3D topology optimization")

    coordinates, connectivity, centroids, sizes, node_id = _mesh(nx, ny, nz, lx, ly, lz)
    force = np.zeros(3 * node_count, dtype=float)
    for index, value in _parse_conditions(loads, node_count, loads=True).items():
        force[index] = value
    fixed = _parse_conditions(fixed_dofs, node_count, loads=False)
    ke = _hex8_stiffness(*sizes, young, poisson)
    filt, sums = _filter(centroids, radius * min(sizes))
    density = np.full(element_count, volume, dtype=float)
    history: list[dict[str, float]] = []
    converged = False
    compliance = float("nan")
    for iteration in range(1, iterations + 1):
        compliance, raw = _solve(density, connectivity, ke, force, fixed, penalty, minimum)
        filtered = np.asarray(filt @ (density * raw)).ravel() / (sums * np.maximum(density, minimum))
        updated = _oc(density, filtered, volume, move, minimum)
        change = float(np.max(np.abs(updated - density)))
        density = updated
        history.append({
            "iteration": float(iteration), "compliance_before_update": compliance,
            "volume_fraction_after_update": float(np.mean(density)),
            "max_density_change": change,
        })
        if change <= tolerance:
            converged = True
            break
    compliance, _ = _solve(density, connectivity, ke, force, fixed, penalty, minimum)
    achieved = float(np.mean(density))
    return {
        "status": "converged" if converged else "max_iterations_reached",
        "method": "SIMP", "element_type": "HEX8", "analysis_type": "3D_solid",
        "objective": "minimize_compliance",
        "mesh": {
            "nx": nx, "ny": ny, "nz": nz, "node_count": node_count,
            "element_count": element_count, "element_size_mm": list(sizes),
            "domain_mm": [lx, ly, lz],
        },
        "material": {
            "young_modulus_mpa": young, "poisson_ratio": poisson,
            "minimum_density": minimum, "penalization": penalty,
        },
        "compliance": compliance, "volume_fraction_target": volume,
        "volume_fraction_achieved": achieved,
        "volume_constraint_satisfied": achieved <= volume + 1e-8,
        "iterations": len(history), "convergence_tolerance": tolerance,
        "last_max_density_change": history[-1]["max_density_change"],
        "density_grid_z_y_x": density.reshape((nz, ny, nx)).tolist(),
        "history": history,
        "approval": {"approved": True, "owner_id": owner_id, "actor_id": actor_id,
                     "approval_token_verified": False},
        "external_solver_invoked": False, "solver_execution_performed": False,
        "geometry_export_performed": False, "machine_or_controller_started": False,
    }




def build_topology_optimization_3d_identity(
    request_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str
) -> str:
    """Bind a 3D approval to the exact governed request bytes and identity."""
    import hashlib
    from . import execution_policy

    record = execution_policy._validate_artifact_scope(
        request_data_id, owner_id=owner_id,
        workspace_id=workspace_id, actor_id=actor_id,
    )
    payload = (
        "eva-topology-optimization-3d-hex8-v1:"
        + request_data_id + ":" + record["sha256"]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def run_governed_topology_optimization_3d(
    request_data_id: str,
    approval_id: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
) -> dict[str, Any]:
    """Consume one-use approval, run HEX8 SIMP, and register its result artifact."""
    import hashlib
    import json
    import os
    import shutil
    import tempfile
    from pathlib import Path

    from . import execution_policy
    from ..data_governance import get_record, register_import, record_governance_event, sha256_file

    identity = build_topology_optimization_3d_identity(
        request_data_id, owner_id=owner_id,
        workspace_id=workspace_id, actor_id=actor_id,
    )
    record = get_record(request_data_id)
    if record is None:
        raise KeyError("Governed 3D topology request was not found")
    path = Path(record["file_path"])
    if path.is_symlink() or not path.is_file():
        raise PermissionError("Governed 3D topology request must be a regular non-symlink file")
    try:
        request_bytes = path.read_bytes()
    except OSError as exc:
        raise ValueError("Governed 3D topology request could not be read") from exc
    if hashlib.sha256(request_bytes).hexdigest() != record.get("sha256"):
        raise ValueError("Governed 3D topology request SHA-256 changed")
    try:
        payload = json.loads(request_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Governed 3D topology request must contain valid UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("Governed 3D topology request must be a JSON object")

    forbidden = {"owner_id", "actor_id", "approved", "approval_id", "workspace_id"}
    if forbidden.intersection(payload):
        raise ValueError("Governed 3D topology JSON must not contain identity or approval fields")
    allowed = {
        "nx", "ny", "nz", "length_mm", "width_mm", "height_mm",
        "young_modulus_mpa", "poisson_ratio", "volume_fraction",
        "loads", "fixed_dofs", "penalization", "filter_radius_elements",
        "minimum_density", "max_iterations", "convergence_tolerance", "move_limit",
    }
    optional = {
        "penalization", "filter_radius_elements", "minimum_density",
        "max_iterations", "convergence_tolerance", "move_limit",
    }
    if set(payload) - allowed or (allowed - optional) - set(payload):
        raise ValueError("Governed 3D topology request has unsupported or missing fields")

    execution_policy.consume_execution_approval(
        approval_id, request_data_id, tool_id="topology_optimization_3d_hex8",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        execution_identity=identity,
    )
    result = optimize_topology_3d_hex8(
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

    configured_root = Path(os.getenv(
        "EVA_ENGINEERING_SANDBOX_DIR",
        str(Path(__file__).resolve().parents[2] / "data" / "engineering" / "sandbox"),
    )).expanduser()
    if configured_root.is_symlink():
        raise PermissionError("3D topology result root must not be a symlink")
    configured_root.mkdir(parents=True, exist_ok=True)
    result_root = configured_root.resolve(strict=True)
    if not result_root.is_dir():
        raise ValueError("3D topology result root must be a directory")

    result_dir = Path(tempfile.mkdtemp(prefix="topology-3d-result-", dir=str(result_root)))
    registered_data_id = None
    try:
        result_path = result_dir / "topology_3d_hex8_result.json"
        with result_path.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(result, handle, sort_keys=True, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        result_path.chmod(0o400)

        inherited = record.get("permissions") or {}
        result_permissions = {
            "read": list(inherited.get("read", [owner_id])),
            "write": list(inherited.get("write", [owner_id])),
        }
        imported = register_import(
            result_path,
            source="engineering_generated:topology_optimization_3d_hex8_result",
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
            raise PermissionError("3D topology result SHA-256 changed after governance registration")
        record_governance_event(
            request_data_id, "topology_optimization_3d_hex8_completed",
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
        if registered_data_id is None and result_dir.exists():
            shutil.rmtree(result_dir, ignore_errors=True)
        raise
    return result


__all__ = [
    "optimize_topology_3d_hex8",
    "build_topology_optimization_3d_identity",
    "run_governed_topology_optimization_3d",
    "build_gmsh_msh22_from_topology_density",
    "build_topology_optimization_3d_boundary_surface",
    "build_topology_optimization_3d_mesh_export_identity",
    "approve_topology_optimization_3d_mesh_export",
    "run_governed_topology_optimization_3d_mesh_export",
]


def build_gmsh_msh22_from_topology_density(
    result: Mapping[str, Any], *, density_threshold: float
) -> dict[str, Any]:
    """Create an ASCII MSH 2.2 HEX8 mesh from retained optimized density cells.

    This is a structured first-order solid mesh export, not a smoothed CAD surface.
    """
    threshold = _number("density_threshold", density_threshold, 0, 1)
    if not 0 < threshold <= 1:
        raise ValueError("density_threshold must be in (0, 1]")
    if (
        not isinstance(result, Mapping)
        or result.get("analysis_type") != "3D_solid"
        or result.get("element_type") != "HEX8"
    ):
        raise ValueError("A 3D_solid HEX8 topology result is required")
    mesh = result.get("mesh")
    if not isinstance(mesh, Mapping):
        raise ValueError("Topology result mesh metadata is missing")
    nx = _positive_int("mesh.nx", mesh.get("nx"))
    ny = _positive_int("mesh.ny", mesh.get("ny"))
    nz = _positive_int("mesh.nz", mesh.get("nz"))
    if nx * ny * nz > _MAX_ELEMENTS:
        raise ValueError("Topology mesh exceeds the HEX8 export element limit")
    domain = mesh.get("domain_mm")
    if not isinstance(domain, (list, tuple)) or len(domain) != 3:
        raise ValueError("Topology result domain_mm must contain three dimensions")
    lx, ly, lz = (
        _number("domain_mm", value, 0, strict=True) for value in domain
    )
    density = result.get("density_grid_z_y_x")
    if not isinstance(density, (list, tuple)) or len(density) != nz:
        raise ValueError("Density grid z dimension does not match mesh")
    retained: list[tuple[int, int, int]] = []
    for k, plane in enumerate(density):
        if not isinstance(plane, (list, tuple)) or len(plane) != ny:
            raise ValueError("Density grid y dimension does not match mesh")
        for j, row in enumerate(plane):
            if not isinstance(row, (list, tuple)) or len(row) != nx:
                raise ValueError("Density grid x dimension does not match mesh")
            for i, value in enumerate(row):
                cell_density = _number("element density", value, 0, 1)
                if cell_density >= threshold:
                    retained.append((i, j, k))
    if not retained:
        raise ValueError("Density threshold removed every HEX8 element")

    node_ids: dict[tuple[int, int, int], int] = {}
    node_lines: list[str] = []
    element_lines: list[str] = []
    dx, dy, dz = lx / nx, ly / ny, lz / nz

    def node_id(i: int, j: int, k: int) -> int:
        key = (i, j, k)
        existing = node_ids.get(key)
        if existing is not None:
            return existing
        new_id = len(node_ids) + 1
        node_ids[key] = new_id
        node_lines.append(
            f"{new_id} {i * dx:.12g} {j * dy:.12g} {k * dz:.12g}"
        )
        return new_id

    for element_id, (i, j, k) in enumerate(retained, 1):
        refs = (
            node_id(i, j, k), node_id(i + 1, j, k),
            node_id(i + 1, j + 1, k), node_id(i, j + 1, k),
            node_id(i, j, k + 1), node_id(i + 1, j, k + 1),
            node_id(i + 1, j + 1, k + 1), node_id(i, j + 1, k + 1),
        )
        element_lines.append(
            f"{element_id} 5 2 1 1 " + " ".join(str(value) for value in refs)
        )
    msh = (
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n" + str(len(node_lines)) + "\n"
        + "\n".join(node_lines) + "\n$EndNodes\n"
        "$Elements\n" + str(len(element_lines)) + "\n"
        + "\n".join(element_lines) + "\n$EndElements\n"
    )
    return {
        "mesh_format": "gmsh-msh-2.2-ascii",
        "element_type": "HEX8",
        "gmsh_element_code": 5,
        "unit_system": "mm",
        "density_threshold": threshold,
        "source_element_count": nx * ny * nz,
        "retained_element_count": len(retained),
        "removed_element_count": nx * ny * nz - len(retained),
        "node_count": len(node_lines),
        "msh_text": msh,
    }



def build_topology_optimization_3d_boundary_surface(
    result: Mapping[str, Any], *, density_threshold: float
) -> dict[str, Any]:
    """Extract a closed, outward-oriented triangulated boundary from retained HEX8 cells.

    The output is a faceted surface representation in millimetres, not a
    smoothed or parametric B-rep. Non-manifold voxel contacts are rejected.
    """
    threshold = _number("density_threshold", density_threshold, 0, 1)
    if not 0 < threshold <= 1:
        raise ValueError("density_threshold must be in (0, 1]")
    if (
        not isinstance(result, Mapping)
        or result.get("analysis_type") != "3D_solid"
        or result.get("element_type") != "HEX8"
    ):
        raise ValueError("A 3D_solid HEX8 topology result is required")

    mesh = result.get("mesh")
    if not isinstance(mesh, Mapping):
        raise ValueError("Topology result mesh metadata is missing")
    nx = _positive_int("mesh.nx", mesh.get("nx"))
    ny = _positive_int("mesh.ny", mesh.get("ny"))
    nz = _positive_int("mesh.nz", mesh.get("nz"))
    if nx * ny * nz > _MAX_ELEMENTS:
        raise ValueError("Topology mesh exceeds the boundary-surface element limit")
    domain = mesh.get("domain_mm")
    if not isinstance(domain, (list, tuple)) or len(domain) != 3:
        raise ValueError("Topology result domain_mm must contain three dimensions")
    lx, ly, lz = (
        _number("domain_mm", value, 0, strict=True) for value in domain
    )
    density = result.get("density_grid_z_y_x")
    if not isinstance(density, (list, tuple)) or len(density) != nz:
        raise ValueError("Density grid z dimension does not match mesh")

    retained: set[tuple[int, int, int]] = set()
    for k, plane in enumerate(density):
        if not isinstance(plane, (list, tuple)) or len(plane) != ny:
            raise ValueError("Density grid y dimension does not match mesh")
        for j, row in enumerate(plane):
            if not isinstance(row, (list, tuple)) or len(row) != nx:
                raise ValueError("Density grid x dimension does not match mesh")
            for i, value in enumerate(row):
                if _number("element density", value, 0, 1) >= threshold:
                    retained.add((i, j, k))
    if not retained:
        raise ValueError("Density threshold removed every HEX8 element")

    # Each face is ordered so its normal points away from the retained cell.
    face_specs = (
        ((-1, 0, 0), ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0))),
        ((1, 0, 0), ((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1))),
        ((0, -1, 0), ((0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1))),
        ((0, 1, 0), ((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0))),
        ((0, 0, -1), ((0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0))),
        ((0, 0, 1), ((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1))),
    )
    dx, dy, dz = lx / nx, ly / ny, lz / nz
    vertex_ids: dict[tuple[int, int, int], int] = {}
    vertices: list[tuple[float, float, float]] = []
    triangles: list[tuple[int, int, int]] = []
    boundary_quads = 0

    def vertex_id(grid_point: tuple[int, int, int]) -> int:
        existing = vertex_ids.get(grid_point)
        if existing is not None:
            return existing
        index = len(vertices)
        vertex_ids[grid_point] = index
        vertices.append((
            grid_point[0] * dx,
            grid_point[1] * dy,
            grid_point[2] * dz,
        ))
        return index

    for i, j, k in sorted(retained, key=lambda cell: (cell[2], cell[1], cell[0])):
        for (ox, oy, oz), corners in face_specs:
            if (i + ox, j + oy, k + oz) in retained:
                continue
            quad = [
                vertex_id((i + cx, j + cy, k + cz))
                for cx, cy, cz in corners
            ]
            triangles.append((quad[0], quad[1], quad[2]))
            triangles.append((quad[0], quad[2], quad[3]))
            boundary_quads += 1

    # A watertight 2-manifold has exactly two incident triangles per edge.
    edge_to_triangles: dict[tuple[int, int], list[int]] = {}
    vertex_to_triangles: dict[int, list[int]] = {}
    for tri_index, tri in enumerate(triangles):
        if len(set(tri)) != 3:
            raise ValueError("Boundary surface contains a degenerate triangle")
        for vertex in tri:
            vertex_to_triangles.setdefault(vertex, []).append(tri_index)
        for a, b in ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])):
            edge = (a, b) if a < b else (b, a)
            edge_to_triangles.setdefault(edge, []).append(tri_index)
    if any(len(owners) != 2 for owners in edge_to_triangles.values()):
        raise ValueError("Retained HEX8 cells produce a non-manifold or open boundary")

    # Edge incidence alone misses vertex-only contacts. Require one connected
    # cyclic triangle fan around every surface vertex.
    for vertex, incident in vertex_to_triangles.items():
        link: dict[int, set[int]] = {}
        for tri_index in incident:
            other = [value for value in triangles[tri_index] if value != vertex]
            if len(other) != 2:
                raise ValueError("Boundary surface has an invalid vertex fan")
            a, b = other
            link.setdefault(a, set()).add(b)
            link.setdefault(b, set()).add(a)
        if not link or any(len(neighbors) != 2 for neighbors in link.values()):
            raise ValueError("Retained HEX8 cells produce a non-manifold vertex")
        pending = [next(iter(link))]
        visited: set[int] = set()
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            pending.extend(link[current] - visited)
        if len(visited) != len(link):
            raise ValueError("Retained HEX8 cells touch only at a vertex")

    # Triangle connectivity through shared edges identifies separate solids.
    triangle_neighbors = [set() for _ in triangles]
    for owners in edge_to_triangles.values():
        a, b = owners
        triangle_neighbors[a].add(b)
        triangle_neighbors[b].add(a)
    component_count = 0
    pending_triangles = set(range(len(triangles)))
    while pending_triangles:
        component_count += 1
        seed = pending_triangles.pop()
        stack = [seed]
        while stack:
            current = stack.pop()
            adjacent = triangle_neighbors[current] & pending_triangles
            pending_triangles.difference_update(adjacent)
            stack.extend(adjacent)

    # Compute area and signed volume; positive volume confirms outward winding.
    area = 0.0
    signed_volume = 0.0
    for a, b, c in triangles:
        p0, p1, p2 = vertices[a], vertices[b], vertices[c]
        u = tuple(p1[q] - p0[q] for q in range(3))
        v = tuple(p2[q] - p0[q] for q in range(3))
        cross = (
            u[1] * v[2] - u[2] * v[1],
            u[2] * v[0] - u[0] * v[2],
            u[0] * v[1] - u[1] * v[0],
        )
        area += 0.5 * math.sqrt(sum(value * value for value in cross))
        signed_volume += (
            p0[0] * (p1[1] * p2[2] - p1[2] * p2[1])
            + p0[1] * (p1[2] * p2[0] - p1[0] * p2[2])
            + p0[2] * (p1[0] * p2[1] - p1[1] * p2[0])
        ) / 6.0
    if not math.isfinite(area) or area <= 0:
        raise ValueError("Boundary surface area must be finite and positive")
    if not math.isfinite(signed_volume) or signed_volume <= 0:
        raise ValueError("Boundary surface winding is not outward-oriented")

    return {
        "surface_format": "eva-triangulated-boundary-v1",
        "unit_system": "mm",
        "density_threshold": threshold,
        "source_element_count": nx * ny * nz,
        "retained_element_count": len(retained),
        "boundary_quad_count": boundary_quads,
        "triangle_count": len(triangles),
        "vertex_count": len(vertices),
        "solid_component_count": component_count,
        "surface_area_mm2": area,
        "enclosed_volume_mm3": signed_volume,
        "watertight": True,
        "manifold": True,
        "orientation": "outward",
        "vertices_mm": [list(point) for point in vertices],
        "triangles": [list(triangle) for triangle in triangles],
    }



def _mesh_export_source_record(
    result_data_id: str, *, owner_id: str, workspace_id: str, actor_id: str
) -> dict[str, Any]:
    """Validate read access to a governed topology result without granting execute."""
    from pathlib import Path
    from ..data_governance import authorize_data_action, get_record, sha256_file

    if not all(isinstance(value, str) and value.strip() for value in
               (result_data_id, owner_id, workspace_id, actor_id)):
        raise ValueError("result_data_id, owner_id, workspace_id and actor_id are required")
    if actor_id != owner_id:
        raise PermissionError("Only the governed data owner may approve mesh export")
    record = get_record(result_data_id)
    if record is None:
        raise KeyError("Governed 3D topology result was not found")
    if record.get("owner_id") != owner_id or record.get("workspace_id") != workspace_id:
        raise PermissionError("Topology result is outside the requested owner/workspace scope")
    if not authorize_data_action(
        result_data_id, actor_id=actor_id, workspace_id=workspace_id, action="read"
    ):
        raise PermissionError("Read permission is required for the governed topology result")
    path = Path(record["file_path"])
    if path.is_symlink() or not path.is_file():
        raise PermissionError("Governed topology result must be a regular non-symlink file")
    if sha256_file(path) != record.get("sha256"):
        raise ValueError("Governed topology result SHA-256 changed")
    return record


def build_topology_optimization_3d_mesh_export_identity(
    result_data_id: str, *, density_threshold: float,
    owner_id: str, workspace_id: str, actor_id: str,
) -> str:
    """Bind a distinct mesh-export approval to result bytes and density threshold."""
    import hashlib

    threshold = _number("density_threshold", density_threshold, 0, 1)
    if not 0 < threshold <= 1:
        raise ValueError("density_threshold must be in (0, 1]")
    record = _mesh_export_source_record(
        result_data_id, owner_id=owner_id,
        workspace_id=workspace_id, actor_id=actor_id,
    )
    payload = (
        "eva-topology-optimization-3d-mesh-export-v1:"
        + result_data_id + ":" + record["sha256"] + ":"
        + format(threshold, ".17g")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ensure_topology_3d_mesh_export_approvals_table(conn) -> None:
    """Create or safely migrate the one-use mesh-export approval table."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS topology_3d_mesh_export_approvals (
            approval_id TEXT PRIMARY KEY,
            result_data_id TEXT NOT NULL,
            result_sha256 TEXT NOT NULL,
            density_threshold REAL NOT NULL,
            execution_identity TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            approved_by TEXT NOT NULL,
            approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            consumed_at TEXT,
            revoked_at TEXT,
            governance_audit_status TEXT NOT NULL DEFAULT 'pending'
        )"""
    )
    columns = {
        row[1] for row in conn.execute(
            "PRAGMA table_info(topology_3d_mesh_export_approvals)"
        ).fetchall()
    }
    if "governance_audit_status" not in columns:
        # Existing approvals are deliberately pending: older rows cannot prove
        # that their grant audit was durably recorded.
        conn.execute(
            """ALTER TABLE topology_3d_mesh_export_approvals
               ADD COLUMN governance_audit_status TEXT NOT NULL DEFAULT 'pending'"""
        )


def approve_topology_optimization_3d_mesh_export(
    result_data_id: str, *, density_threshold: float,
    owner_id: str, workspace_id: str, actor_id: str, approved: bool,
) -> dict[str, str]:
    """Create a one-use export approval; this requires read, never execute, access."""
    import uuid
    from . import execution_policy
    from ..data_governance import record_governance_event

    if approved is not True:
        raise PermissionError("Separate explicit approval is required for 3D mesh export")
    identity = build_topology_optimization_3d_mesh_export_identity(
        result_data_id, density_threshold=density_threshold,
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
    )
    record = _mesh_export_source_record(
        result_data_id, owner_id=owner_id,
        workspace_id=workspace_id, actor_id=actor_id,
    )
    approval_id = "EVA-MESH-EXPORT-" + uuid.uuid4().hex.upper()
    with execution_policy._connect() as conn:
        _ensure_topology_3d_mesh_export_approvals_table(conn)
        conn.execute(
            """INSERT INTO topology_3d_mesh_export_approvals
               (approval_id, result_data_id, result_sha256, density_threshold,
                execution_identity, owner_id, workspace_id, approved_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (approval_id, result_data_id, record["sha256"], float(density_threshold),
             identity, owner_id, workspace_id, actor_id),
        )
        conn.commit()
    record_governance_event(
        result_data_id, "topology_optimization_3d_mesh_export_approval_granted",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "result_sha256": record["sha256"],
                 "density_threshold": float(density_threshold),
                 "execution_identity": identity},
        idempotency_key=f"{approval_id}:grant",
    )
    with execution_policy._connect() as conn:
        _ensure_topology_3d_mesh_export_approvals_table(conn)
        changed = conn.execute(
            """UPDATE topology_3d_mesh_export_approvals
               SET governance_audit_status='recorded'
               WHERE approval_id=? AND revoked_at IS NULL
                 AND governance_audit_status='pending'""",
            (approval_id,),
        ).rowcount
        if changed != 1:
            raise RuntimeError("Mesh export approval audit could not be finalized")
        conn.commit()
    return {
        "approval_id": approval_id, "result_data_id": result_data_id,
        "result_sha256": record["sha256"],
        "density_threshold": format(float(density_threshold), ".17g"),
        "status": "approved_once",
    }


def recover_topology_optimization_3d_mesh_export_approval_audit(
    approval_id: str, *, owner_id: str, workspace_id: str, actor_id: str,
) -> dict[str, str]:
    """Fail closed and revoke a pending approval while repairing its audit trail.

    Recovery never makes a previously failed approval executable. It writes the
    idempotent grant event (if it was not committed) and a revoke event, then
    marks the local audit state recorded. The approval remains revoked.
    """
    from . import execution_policy
    from ..data_governance import record_governance_event

    if not all(isinstance(value, str) and value.strip() for value in
               (approval_id, owner_id, workspace_id, actor_id)):
        raise ValueError("approval_id, owner_id, workspace_id and actor_id are required")
    if actor_id != owner_id:
        raise PermissionError("Only the governed data owner may recover mesh export approval audit")

    with execution_policy._connect() as conn:
        _ensure_topology_3d_mesh_export_approvals_table(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM topology_3d_mesh_export_approvals WHERE approval_id=?",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise KeyError("Mesh export approval was not found")
        if row["owner_id"] != owner_id or row["workspace_id"] != workspace_id \
                or row["approved_by"] != actor_id:
            raise PermissionError("Mesh export approval is outside the requested owner/workspace scope")
        if row["consumed_at"] is not None:
            raise PermissionError("Consumed mesh export approval cannot be recovered")
        if row["governance_audit_status"] == "recorded":
            if row["revoked_at"] is not None:
                return {"approval_id": approval_id, "status": "already_revoked"}
            raise ValueError("Mesh export approval audit is already recorded")
        conn.execute(
            """UPDATE topology_3d_mesh_export_approvals
               SET revoked_at=COALESCE(revoked_at, CURRENT_TIMESTAMP)
               WHERE approval_id=? AND consumed_at IS NULL""",
            (approval_id,),
        )
        conn.commit()

    grant_details = {
        "approval_id": approval_id,
        "result_sha256": row["result_sha256"],
        "density_threshold": float(row["density_threshold"]),
        "execution_identity": row["execution_identity"],
    }
    record_governance_event(
        row["result_data_id"], "topology_optimization_3d_mesh_export_approval_granted",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details=grant_details, idempotency_key=f"{approval_id}:grant",
    )
    record_governance_event(
        row["result_data_id"], "topology_optimization_3d_mesh_export_approval_revoked",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "reason": "audit_recovery"},
        idempotency_key=f"{approval_id}:revoke",
    )
    with execution_policy._connect() as conn:
        _ensure_topology_3d_mesh_export_approvals_table(conn)
        changed = conn.execute(
            """UPDATE topology_3d_mesh_export_approvals
               SET governance_audit_status='recorded'
               WHERE approval_id=? AND revoked_at IS NOT NULL
                 AND consumed_at IS NULL""",
            (approval_id,),
        ).rowcount
        if changed != 1:
            raise RuntimeError("Mesh export approval audit recovery could not be finalized")
        conn.commit()
    return {"approval_id": approval_id, "status": "revoked_after_audit_recovery"}


def run_governed_topology_optimization_3d_mesh_export(
    result_data_id: str, approval_id: str, *, density_threshold: float,
    owner_id: str, workspace_id: str, actor_id: str,
) -> dict[str, Any]:
    """Consume a separate one-use approval and register a non-executable MSH artifact."""
    import hashlib
    import json
    import os
    import shutil
    import tempfile
    from pathlib import Path

    from . import execution_policy
    from ..data_governance import (
        get_record, register_import, record_governance_event, sha256_file,
    )

    identity = build_topology_optimization_3d_mesh_export_identity(
        result_data_id, density_threshold=density_threshold,
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
    )
    record = _mesh_export_source_record(
        result_data_id, owner_id=owner_id,
        workspace_id=workspace_id, actor_id=actor_id,
    )
    source_path = Path(record["file_path"])
    source_bytes = source_path.read_bytes()
    if hashlib.sha256(source_bytes).hexdigest() != record.get("sha256"):
        raise ValueError("Governed topology result SHA-256 changed")

    with execution_policy._connect() as conn:
        _ensure_topology_3d_mesh_export_approvals_table(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT * FROM topology_3d_mesh_export_approvals
               WHERE approval_id=?""", (approval_id,)
        ).fetchone()
        if row is None:
            raise PermissionError("Mesh export approval was not found")
        if row["revoked_at"] is not None:
            raise PermissionError("Mesh export approval was revoked")
        if row["consumed_at"] is not None:
            raise PermissionError("Mesh export approval was already consumed")
        if row["governance_audit_status"] != "recorded":
            raise PermissionError("Mesh export approval governance audit is not recorded")
        if (
            row["result_data_id"] != result_data_id
            or row["result_sha256"] != record["sha256"]
            or row["owner_id"] != owner_id
            or row["workspace_id"] != workspace_id
            or row["approved_by"] != actor_id
            or row["execution_identity"] != identity
            or float(row["density_threshold"]) != float(density_threshold)
        ):
            raise PermissionError("Mesh export approval scope or identity does not match")
        changed = conn.execute(
            """UPDATE topology_3d_mesh_export_approvals SET consumed_at=CURRENT_TIMESTAMP
               WHERE approval_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
            (approval_id,),
        ).rowcount
        if changed != 1:
            raise PermissionError("Mesh export approval could not be consumed")
        conn.commit()

    try:
        result_payload = json.loads(source_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("Governed topology result must contain valid UTF-8 JSON") from exc
    exported = build_gmsh_msh22_from_topology_density(
        result_payload, density_threshold=density_threshold,
    )
    configured_root = Path(os.getenv(
        "EVA_ENGINEERING_SANDBOX_DIR",
        str(Path(__file__).resolve().parents[2] / "data" / "engineering" / "sandbox"),
    )).expanduser()
    if configured_root.is_symlink():
        raise PermissionError("3D mesh export root must not be a symlink")
    configured_root.mkdir(parents=True, exist_ok=True)
    export_root = configured_root.resolve(strict=True)
    if not export_root.is_dir():
        raise ValueError("3D mesh export root must be a directory")
    export_dir = Path(tempfile.mkdtemp(prefix="topology-3d-mesh-", dir=str(export_root)))
    registered_data_id = None
    try:
        mesh_path = export_dir / "optimized_topology_3d_hex8.msh"
        with mesh_path.open("x", encoding="ascii", newline="\n") as handle:
            handle.write(exported["msh_text"])
            handle.flush()
            os.fsync(handle.fileno())
        mesh_path.chmod(0o400)
        inherited = record.get("permissions") or {}
        mesh_permissions = {
            "read": list(inherited.get("read", [owner_id])),
            "write": list(inherited.get("write", [owner_id])),
        }
        imported = register_import(
            mesh_path,
            source="engineering_generated:topology_optimization_3d_hex8_mesh",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            classification=record["classification"],
            permissions=mesh_permissions,
            project_id=record.get("project_id"),
            component_id=record.get("component_id"),
        )
        registered_data_id = imported["data_id"]
        if sha256_file(mesh_path) != imported["sha256"]:
            raise PermissionError("3D HEX8 mesh SHA-256 changed after governance registration")
        record_governance_event(
            result_data_id, "topology_optimization_3d_mesh_export_completed",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={
                "mesh_data_id": imported["data_id"], "mesh_sha256": imported["sha256"],
                "mesh_size_bytes": imported["size_bytes"], "approval_id": approval_id,
                "density_threshold": float(density_threshold),
            },
        )
        return {
            "mesh_artifact": {
                "data_id": imported["data_id"], "sha256": imported["sha256"],
                "size_bytes": imported["size_bytes"],
                "classification": imported["classification"],
                "project_id": imported.get("project_id"),
                "component_id": imported.get("component_id"),
                "file_path": imported["file_path"], "source": imported["source"],
                "permissions": mesh_permissions,
            },
            "mesh_format": exported["mesh_format"],
            "element_type": exported["element_type"],
            "unit_system": exported["unit_system"],
            "density_threshold": exported["density_threshold"],
            "source_element_count": exported["source_element_count"],
            "retained_element_count": exported["retained_element_count"],
            "removed_element_count": exported["removed_element_count"],
            "node_count": exported["node_count"],
            "approval_id": approval_id,
            "approval_token_verified": True,
            "execution_performed": False,
            "solver_execution_performed": False,
            "geometry_export_performed": False,
            "machine_or_controller_started": False,
        }
    except Exception:
        if registered_data_id is None and export_dir.exists():
            shutil.rmtree(export_dir, ignore_errors=True)
        raise
