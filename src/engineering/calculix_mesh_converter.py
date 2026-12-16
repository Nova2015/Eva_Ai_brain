"""Governed Gmsh MSH 2.2 to CalculiX first-order solid deck conversion.

This module reads only an owner-authorized, hash-verified Data Governance mesh.
It never starts Gmsh or CalculiX. Unit provenance is explicit and must be mm.
"""
from __future__ import annotations

import math
import os
import stat
from pathlib import Path
from typing import Any

from ..data_governance import authorize_data_action, get_record, sha256_file
from .calculix_adapter import build_calculix_static_deck


_MAX_MESH_BYTES = 512 * 1024 * 1024
_MAX_NODES = 5_000_000
_MAX_ELEMENTS = 5_000_000
_SUPPORTED_3D = {4: ("C3D4", 4), 5: ("C3D8", 8)}
_LOWER_DIMENSION_NODES = {
    1: 2, 2: 3, 3: 4, 8: 3, 9: 6, 10: 9, 15: 1, 16: 8,
    20: 9, 21: 10, 22: 12, 23: 15, 24: 15, 25: 21,
    26: 4, 27: 5, 28: 6,
}
_KNOWN_UNSUPPORTED_3D = {6, 7, 11, 12, 13, 14, 17, 18, 19, *range(29, 32), *range(92, 100)}


def _finite_float(value: str, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid numeric value in {field}") from exc
    if not math.isfinite(result):
        raise ValueError(f"Non-finite numeric value in {field}")
    return result


def _section(lines: list[str], name: str) -> list[str]:
    start_marker, end_marker = f"${name}", f"$End{name}"
    starts = [index for index, line in enumerate(lines) if line.strip() == start_marker]
    if len(starts) != 1:
        raise ValueError(f"MSH file must contain exactly one {start_marker} section")
    start = starts[0]
    ends = [index for index in range(start + 1, len(lines)) if lines[index].strip() == end_marker]
    if len(ends) != 1:
        raise ValueError(f"MSH {name} section is incomplete or duplicated")
    end = ends[0]
    if any(line.strip() == end_marker for line in lines[:start]):
        raise ValueError(f"MSH {name} section has an unexpected terminator")
    return lines[start + 1:end]


def parse_gmsh_msh22_ascii(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Parse strict Gmsh 2.2 ASCII nodes and linear tetra/hexa volume elements."""
    mesh_path = Path(path)
    if mesh_path.is_symlink() or not mesh_path.is_file():
        raise PermissionError("Governed Gmsh mesh must be a regular non-symlink file")
    size = mesh_path.stat().st_size
    if size <= 0 or size > _MAX_MESH_BYTES:
        raise ValueError("Gmsh mesh size is empty or exceeds the 512 MiB limit")
    raw = mesh_path.read_bytes()
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("Only ASCII Gmsh MSH 2.2 meshes are supported") from exc
    lines = text.splitlines()
    mesh_format = _section(lines, "MeshFormat")
    if len(mesh_format) != 1:
        raise ValueError("Malformed MSH MeshFormat section")
    fmt = mesh_format[0].split()
    if len(fmt) != 3 or fmt[0] != "2.2" or fmt[1] != "0" or fmt[2] != "8":
        raise ValueError("Only Gmsh MSH 2.2 ASCII (file type 0, data size 8) is supported")

    node_lines = _section(lines, "Nodes")
    if not node_lines:
        raise ValueError("MSH Nodes section is empty")
    try:
        node_count = int(node_lines[0].strip())
    except ValueError as exc:
        raise ValueError("Malformed MSH node count") from exc
    if node_count <= 0 or node_count > _MAX_NODES or len(node_lines) != node_count + 1:
        raise ValueError("MSH node count is invalid or exceeds the configured limit")
    nodes: list[dict[str, Any]] = []
    node_ids: set[int] = set()
    for line_number, line in enumerate(node_lines[1:], 1):
        parts = line.split()
        if len(parts) != 4:
            raise ValueError(f"Malformed MSH node record {line_number}")
        try:
            node_id = int(parts[0])
        except ValueError as exc:
            raise ValueError(f"Invalid MSH node ID at record {line_number}") from exc
        if node_id <= 0 or node_id in node_ids:
            raise ValueError(f"Duplicate or invalid MSH node ID: {node_id}")
        node_ids.add(node_id)
        nodes.append({
            "id": node_id,
            "x": _finite_float(parts[1], "node x"),
            "y": _finite_float(parts[2], "node y"),
            "z": _finite_float(parts[3], "node z"),
        })

    element_lines = _section(lines, "Elements")
    if not element_lines:
        raise ValueError("MSH Elements section is empty")
    try:
        element_count = int(element_lines[0].strip())
    except ValueError as exc:
        raise ValueError("Malformed MSH element count") from exc
    if element_count <= 0 or element_count > _MAX_ELEMENTS or len(element_lines) != element_count + 1:
        raise ValueError("MSH element count is invalid or exceeds the configured limit")

    elements: list[dict[str, Any]] = []
    element_ids: set[int] = set()
    volume_types: set[int] = set()
    for line_number, line in enumerate(element_lines[1:], 1):
        parts = line.split()
        if len(parts) < 3:
            raise ValueError(f"Malformed MSH element record {line_number}")
        try:
            element_id, element_code, tag_count = map(int, parts[:3])
        except ValueError as exc:
            raise ValueError(f"Invalid MSH element header at record {line_number}") from exc
        if element_id <= 0 or element_id in element_ids:
            raise ValueError(f"Duplicate or invalid MSH element ID: {element_id}")
        element_ids.add(element_id)
        if tag_count < 0 or tag_count > 64 or len(parts) < 3 + tag_count:
            raise ValueError(f"Invalid MSH element tags at record {line_number}")
        try:
            [int(value) for value in parts[3:3 + tag_count]]
        except ValueError as exc:
            raise ValueError(f"Invalid MSH element tags at record {line_number}") from exc
        connectivity = parts[3 + tag_count:]
        if element_code in _SUPPORTED_3D:
            expected_type, expected_nodes = _SUPPORTED_3D[element_code]
            if len(connectivity) != expected_nodes:
                raise ValueError(f"MSH element {element_id} has invalid {expected_type} connectivity")
            try:
                refs = [int(value) for value in connectivity]
            except ValueError as exc:
                raise ValueError(f"Invalid node reference in MSH element {element_id}") from exc
            if any(value <= 0 or value not in node_ids for value in refs):
                raise ValueError(f"MSH element {element_id} references a missing node")
            if len(set(refs)) != expected_nodes:
                raise ValueError(f"MSH element {element_id} contains duplicate node references")
            volume_types.add(element_code)
            elements.append({"id": element_id, "nodes": refs})
        elif element_code in _KNOWN_UNSUPPORTED_3D:
            raise ValueError(
                f"Unsupported 3D Gmsh element type {element_code}; only linear tetra4 and hexa8 are accepted"
            )
        elif element_code in _LOWER_DIMENSION_NODES:
            expected_nodes = _LOWER_DIMENSION_NODES[element_code]
            if len(connectivity) != expected_nodes:
                raise ValueError(
                    f"MSH lower-dimensional element {element_id} has invalid connectivity"
                )
            try:
                refs = [int(value) for value in connectivity]
            except ValueError as exc:
                raise ValueError(
                    f"Invalid node reference in MSH element {element_id}"
                ) from exc
            if any(value <= 0 or value not in node_ids for value in refs):
                raise ValueError(f"MSH element {element_id} references a missing node")
            if len(set(refs)) != expected_nodes:
                raise ValueError(
                    f"MSH element {element_id} contains duplicate node references"
                )
            continue
        else:
            raise ValueError(f"Unknown or unsupported Gmsh element type {element_code}")

    if not elements:
        raise ValueError("MSH file contains no supported 3D volume elements")
    if len(volume_types) != 1:
        raise ValueError("Mixed tetrahedral and hexahedral volume meshes are not supported")
    element_type = _SUPPORTED_3D[next(iter(volume_types))][0]
    return {
        "nodes": nodes,
        "elements": elements,
        "element_type": element_type,
        "node_count": len(nodes),
        "element_count": len(elements),
        "source_format": "gmsh-msh-2.2-ascii",
    }


def build_calculix_deck_from_gmsh_mesh(
    *,
    mesh_data_id: str,
    model_name: str,
    material_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    boundary_conditions: list[dict[str, Any]],
    concentrated_loads: list[dict[str, Any]],
    unit_system: str,
    approved: bool,
    _required_action: str = "execute",
) -> dict[str, Any]:
    """Convert one governed Gmsh mesh into a reviewed CalculiX deck."""
    if approved is not True:
        raise PermissionError("Explicit approval is required to prepare a CalculiX input deck")
    if actor_id != owner_id or not isinstance(actor_id, str) or not actor_id.strip():
        raise PermissionError("Only the authenticated governed data owner may convert this mesh")
    if unit_system != "mm":
        raise ValueError("Mesh unit_system must be explicitly confirmed as 'mm'")
    record = get_record(mesh_data_id)
    if record is None:
        raise KeyError(f"Governed Gmsh mesh Data ID not found: {mesh_data_id}")
    if record.get("owner_id") != owner_id or record.get("workspace_id") != workspace_id:
        raise PermissionError("Gmsh mesh is outside the requested owner/workspace scope")
    if _required_action not in {"read", "execute"}:
        raise ValueError("Unsupported mesh authorization action")
    if not authorize_data_action(
        mesh_data_id, actor_id=actor_id, workspace_id=workspace_id, action=_required_action
    ):
        raise PermissionError(
            f"{_required_action.title()} permission is required for the governed Gmsh mesh"
        )
    stored_path = Path(record["file_path"]).expanduser()
    if stored_path.is_symlink():
        raise PermissionError("Governed Gmsh mesh must not be a symlink")
    try:
        file_info = os.lstat(stored_path)
    except OSError as exc:
        raise PermissionError("Governed Gmsh mesh file is unavailable") from exc
    if not stat.S_ISREG(file_info.st_mode):
        raise PermissionError("Governed Gmsh mesh must be a regular file")
    if file_info.st_size > _MAX_MESH_BYTES:
        raise ValueError("Gmsh mesh exceeds the 512 MiB conversion limit")
    if sha256_file(stored_path) != record.get("sha256"):
        raise PermissionError("Governed Gmsh mesh SHA-256 changed after registration")
    parsed = parse_gmsh_msh22_ascii(stored_path)
    if sha256_file(stored_path) != record.get("sha256"):
        raise PermissionError("Governed Gmsh mesh changed during conversion")
    classification = record.get("classification")
    if classification not in {"public", "internal", "confidential", "restricted"}:
        raise ValueError("Governed mesh has an invalid data classification")
    manifest = build_calculix_static_deck(
        model_name=model_name,
        nodes=parsed["nodes"],
        elements=parsed["elements"],
        element_type=parsed["element_type"],
        material_id=material_id,
        owner_id=owner_id,
        workspace_id=workspace_id,
        actor_id=actor_id,
        boundary_conditions=boundary_conditions,
        concentrated_loads=concentrated_loads,
        approved=True,
        source_classification=classification,
        project_id=record.get("project_id"),
        component_id=record.get("component_id"),
    )
    manifest["source_mesh_data_id"] = mesh_data_id
    manifest["source_mesh_sha256"] = record["sha256"]
    manifest["source_mesh_format"] = parsed["source_format"]
    manifest["source_mesh_node_count"] = parsed["node_count"]
    manifest["source_mesh_element_count"] = parsed["element_count"]
    manifest["unit_system"] = "mm-N-MPa"
    return manifest



def _deck_preparation_request_hash(args: dict[str, Any]) -> tuple[str, str]:
    import hashlib
    import json

    allowed = {
        "mesh_data_id", "model_name", "material_id", "owner_id", "workspace_id",
        "actor_id", "boundary_conditions", "concentrated_loads", "unit_system",
    }
    if set(args) != allowed:
        raise ValueError("CalculiX deck preparation request has unsupported or missing fields")
    if args["actor_id"] != args["owner_id"]:
        raise PermissionError("Only the authenticated mesh owner may prepare the deck")
    if args["unit_system"] != "mm":
        raise ValueError("Mesh unit_system must be explicitly confirmed as 'mm'")
    from .materials import resolve_material_for_analysis
    resolve_material_for_analysis(
        args["material_id"], owner_id=args["owner_id"],
        workspace_id=args["workspace_id"],
    )
    record = get_record(args["mesh_data_id"])
    if record is None:
        raise KeyError("Governed Gmsh mesh was not found")
    if record.get("owner_id") != args["owner_id"] or record.get("workspace_id") != args["workspace_id"]:
        raise PermissionError("Gmsh mesh is outside the requested owner/workspace scope")
    if not authorize_data_action(
        args["mesh_data_id"], actor_id=args["actor_id"],
        workspace_id=args["workspace_id"], action="read",
    ):
        raise PermissionError("Read permission is required for governed Gmsh mesh deck preparation")
    mesh_path = Path(record["file_path"])
    if mesh_path.is_symlink() or not mesh_path.is_file():
        raise PermissionError("Governed Gmsh mesh must be a regular non-symlink file")
    if sha256_file(mesh_path) != record.get("sha256"):
        raise PermissionError("Governed Gmsh mesh SHA-256 changed after registration")
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return record["sha256"], hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def approve_calculix_deck_preparation(
    *, mesh_data_id: str, model_name: str, material_id: str,
    owner_id: str, workspace_id: str, actor_id: str,
    boundary_conditions: list[dict[str, Any]],
    concentrated_loads: list[dict[str, Any]], unit_system: str,
    approved: bool,
) -> dict[str, str]:
    """Grant one-use approval to create a deck from a read-authorized mesh."""
    import uuid
    from . import execution_policy
    from ..data_governance import record_governance_event

    if approved is not True:
        raise PermissionError("Separate explicit approval is required for CalculiX deck preparation")
    args = {
        "mesh_data_id": mesh_data_id, "model_name": model_name, "material_id": material_id,
        "owner_id": owner_id, "workspace_id": workspace_id, "actor_id": actor_id,
        "boundary_conditions": boundary_conditions, "concentrated_loads": concentrated_loads,
        "unit_system": unit_system,
    }
    mesh_sha, args_hash = _deck_preparation_request_hash(args)
    identity = "eva-calculix-deck-preparation-v1:" + mesh_sha + ":" + args_hash
    approval_id = "EVA-DECK-PREP-" + uuid.uuid4().hex.upper()
    with execution_policy._connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS calculix_deck_preparation_approvals (
            approval_id TEXT PRIMARY KEY, mesh_data_id TEXT NOT NULL,
            mesh_sha256 TEXT NOT NULL, request_sha256 TEXT NOT NULL,
            execution_identity TEXT NOT NULL, owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL, approved_by TEXT NOT NULL,
            consumed_at TEXT, revoked_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute(
            """INSERT INTO calculix_deck_preparation_approvals
               (approval_id, mesh_data_id, mesh_sha256, request_sha256,
                execution_identity, owner_id, workspace_id, approved_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (approval_id, mesh_data_id, mesh_sha, args_hash, identity,
             owner_id, workspace_id, actor_id),
        )
        conn.commit()
    record_governance_event(
        mesh_data_id, "calculix_deck_preparation_approval_granted",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "mesh_sha256": mesh_sha,
                 "request_sha256": args_hash, "execution_identity": identity},
    )
    return {
        "approval_id": approval_id, "mesh_data_id": mesh_data_id,
        "mesh_sha256": mesh_sha, "request_sha256": args_hash,
        "status": "approved_once",
    }


def run_approved_calculix_deck_preparation(
    *, approval_id: str, mesh_data_id: str, model_name: str, material_id: str,
    owner_id: str, workspace_id: str, actor_id: str,
    boundary_conditions: list[dict[str, Any]],
    concentrated_loads: list[dict[str, Any]], unit_system: str,
) -> dict[str, Any]:
    """Consume one-use deck-preparation approval; never launch CalculiX."""
    from . import execution_policy
    from ..data_governance import record_governance_event

    args = {
        "mesh_data_id": mesh_data_id, "model_name": model_name, "material_id": material_id,
        "owner_id": owner_id, "workspace_id": workspace_id, "actor_id": actor_id,
        "boundary_conditions": boundary_conditions, "concentrated_loads": concentrated_loads,
        "unit_system": unit_system,
    }
    mesh_sha, args_hash = _deck_preparation_request_hash(args)
    identity = "eva-calculix-deck-preparation-v1:" + mesh_sha + ":" + args_hash
    with execution_policy._connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS calculix_deck_preparation_approvals (
            approval_id TEXT PRIMARY KEY, mesh_data_id TEXT NOT NULL,
            mesh_sha256 TEXT NOT NULL, request_sha256 TEXT NOT NULL,
            execution_identity TEXT NOT NULL, owner_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL, approved_by TEXT NOT NULL,
            consumed_at TEXT, revoked_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM calculix_deck_preparation_approvals WHERE approval_id=?",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise PermissionError("CalculiX deck preparation approval was not found")
        if row["revoked_at"] is not None or row["consumed_at"] is not None:
            raise PermissionError("CalculiX deck preparation approval is revoked or already consumed")
        if (
            row["mesh_data_id"] != mesh_data_id or row["mesh_sha256"] != mesh_sha
            or row["request_sha256"] != args_hash or row["execution_identity"] != identity
            or row["owner_id"] != owner_id or row["workspace_id"] != workspace_id
            or row["approved_by"] != actor_id
        ):
            raise PermissionError("CalculiX deck preparation approval scope or identity differs")
        changed = conn.execute(
            """UPDATE calculix_deck_preparation_approvals SET consumed_at=CURRENT_TIMESTAMP
               WHERE approval_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
            (approval_id,),
        ).rowcount
        if changed != 1:
            raise PermissionError("CalculiX deck preparation approval was concurrently consumed")
        conn.commit()
    manifest = build_calculix_deck_from_gmsh_mesh(
        mesh_data_id=mesh_data_id, model_name=model_name, material_id=material_id,
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        boundary_conditions=boundary_conditions, concentrated_loads=concentrated_loads,
        unit_system=unit_system, approved=True, _required_action="read",
    )
    record_governance_event(
        mesh_data_id, "calculix_deck_prepared_from_governed_mesh",
        owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
        details={"approval_id": approval_id, "deck_data_id": manifest["deck_data_id"],
                 "deck_sha256": manifest["sha256"], "element_type": manifest["element_type"]},
    )
    manifest["deck_preparation_approval_id"] = approval_id
    manifest["deck_preparation_approval_verified"] = True
    manifest["solver_execution_performed"] = False
    manifest["engineering_approval"] = "not_granted"
    return manifest
