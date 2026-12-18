"""Governed CalculiX modal-frequency input deck builder.

This is intentionally separate from the linear-static adapter and never executes
CalculiX. The generated deck is registered as governed data for later approval.
"""
from __future__ import annotations

import hashlib
import json
import math
import uuid
from pathlib import Path
from typing import Any

from ..data_governance import register_import
from . import calculix_adapter as static_adapter
from .calculix_modal_analysis import (
    density_to_tonne_per_mm3,
    validate_modal_analysis_request,
)
from .domain_validation import validate_calculix_input
from .materials import resolve_material_for_analysis


def build_calculix_modal_deck(
    *,
    model_name: str,
    nodes: list[dict[str, Any]],
    elements: list[dict[str, Any]],
    element_type: str,
    material_id: str,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    boundary_conditions: list[dict[str, Any]],
    requested_modes: int,
    approved: bool,
    lower_frequency: float = 0.0,
    upper_frequency: float | None = None,
    source_classification: str = "confidential",
    project_id: str | None = None,
    component_id: str | None = None,
) -> dict[str, Any]:
    if approved is not True:
        raise PermissionError("Explicit approval is required to prepare a CalculiX modal deck")
    if not isinstance(actor_id, str) or not actor_id.strip() or actor_id != owner_id:
        raise PermissionError("Only the authenticated data owner may prepare this modal FEA deck")
    if not isinstance(model_name, str) or not static_adapter._MODEL_NAME.fullmatch(model_name):
        raise ValueError("model_name must be a simple identifier")
    if element_type not in {"C3D4", "C3D8"}:
        raise ValueError("Only first-order C3D4 and C3D8 modal elements are supported")
    expected_nodes = 4 if element_type == "C3D4" else 8
    if not isinstance(nodes, list) or len(nodes) < expected_nodes:
        raise ValueError(f"At least {expected_nodes} nodes are required for {element_type}")
    if not isinstance(elements, list) or not elements:
        raise ValueError("At least one element is required")
    if not isinstance(boundary_conditions, list) or not boundary_conditions:
        raise ValueError("At least one boundary condition is required to suppress rigid-body modes")

    material = resolve_material_for_analysis(
        material_id, owner_id=owner_id, workspace_id=workspace_id
    )
    props = material["properties"]
    elastic = props.get("elastic_modulus")
    poisson = props.get("poisson_ratio")
    density = props.get("density")
    if not elastic or not poisson or not density:
        raise ValueError(
            "Approved modal material must include elastic_modulus, poisson_ratio and density"
        )
    if elastic["unit"] not in static_adapter._ELASTIC_TO_MPA:
        raise ValueError("Material elastic modulus unit cannot be converted to MPa")
    elastic_mpa = static_adapter._number(
        elastic["value"], "elastic_modulus"
    ) * static_adapter._ELASTIC_TO_MPA[elastic["unit"]]
    poisson_value = static_adapter._number(poisson["value"], "poisson_ratio")
    if elastic_mpa <= 0 or not -1 < poisson_value < 0.5:
        raise ValueError("Material elastic properties are outside the supported isotropic range")
    modal_request = validate_modal_analysis_request(
        requested_modes=requested_modes,
        density_value=density["value"],
        density_unit=density["unit"],
        lower_frequency=lower_frequency,
        upper_frequency=upper_frequency,
    )
    density_converted = modal_request["density_tonne_per_mm3"]

    node_map: dict[int, tuple[float, float, float]] = {}
    for index, node in enumerate(nodes, 1):
        if not isinstance(node, dict):
            raise ValueError(f"Node {index} must be an object")
        node_id = static_adapter._positive_id(node.get("id"), f"node_{index}.id")
        if node_id in node_map:
            raise ValueError(f"Duplicate node ID: {node_id}")
        node_map[node_id] = tuple(
            static_adapter._number(node.get(axis), f"node_{node_id}.{axis}")
            for axis in ("x", "y", "z")
        )

    normalized_elements = []
    element_ids: set[int] = set()
    for index, element in enumerate(elements, 1):
        if not isinstance(element, dict):
            raise ValueError(f"Element {index} must be an object")
        element_id = static_adapter._positive_id(element.get("id"), f"element_{index}.id")
        if element_id in element_ids:
            raise ValueError(f"Duplicate element ID: {element_id}")
        element_ids.add(element_id)
        refs = element.get("nodes")
        if not isinstance(refs, list) or len(refs) != expected_nodes:
            raise ValueError(f"Element {element_id} must reference exactly {expected_nodes} nodes")
        node_ids = [
            static_adapter._positive_id(value, f"element_{element_id}.node")
            for value in refs
        ]
        if any(value not in node_map for value in node_ids):
            raise ValueError(f"Element {element_id} references missing nodes")
        if len(set(node_ids)) != len(node_ids):
            raise ValueError(f"Element {element_id} contains duplicate node references")
        if element_type == "C3D4":
            volume = static_adapter._signed_tetra_volume(
                *(node_map[value] for value in node_ids)
            )
            if not math.isfinite(volume) or volume <= 1e-12:
                raise ValueError(f"Element {element_id} has zero, negative or invalid tetrahedral volume")
        else:
            decomposition = (
                (0, 1, 3, 4), (1, 2, 3, 6), (1, 3, 4, 6),
                (1, 4, 5, 6), (3, 4, 6, 7),
            )
            for indices in decomposition:
                volume = static_adapter._signed_tetra_volume(
                    *(node_map[node_ids[i]] for i in indices)
                )
                if not math.isfinite(volume) or volume <= 1e-12:
                    raise ValueError(f"Element {element_id} has a degenerate or inverted C3D8 sub-volume")
        normalized_elements.append((element_id, node_ids))

    normalized_boundaries = []
    for index, boundary in enumerate(boundary_conditions, 1):
        if not isinstance(boundary, dict):
            raise ValueError(f"Boundary condition {index} must be an object")
        node_id = static_adapter._positive_id(boundary.get("node_id"), f"boundary_{index}.node_id")
        if node_id not in node_map:
            raise ValueError(f"Boundary condition references missing node {node_id}")
        start = static_adapter._positive_id(boundary.get("dof_start"), f"boundary_{index}.dof_start")
        end = static_adapter._positive_id(boundary.get("dof_end"), f"boundary_{index}.dof_end")
        if start > end or end > 3:
            raise ValueError("Boundary DOF range must be within 1..3")
        value = static_adapter._number(boundary.get("value", 0), f"boundary_{index}.value")
        if value != 0:
            raise ValueError("Unloaded modal extraction supports homogeneous zero boundary conditions only")
        normalized_boundaries.append((node_id, start, end, value))

    lines = [
        f"** EVA generated modal-frequency deck: {model_name}",
        "** Unit system: mm, N, MPa, s; mass unit: tonne",
        "*HEADING",
        model_name,
        "*NODE, NSET=NALL",
    ]
    for node_id, xyz in sorted(node_map.items()):
        lines.append(f"{node_id}, {xyz[0]:.12g}, {xyz[1]:.12g}, {xyz[2]:.12g}")
    lines.append(f"*ELEMENT, TYPE={element_type}, ELSET=EALL")
    for element_id, node_ids in normalized_elements:
        lines.append(f"{element_id}, " + ", ".join(str(value) for value in node_ids))
    lines.extend([
        "*MATERIAL, NAME=EVA_MATERIAL",
        "*ELASTIC",
        f"{elastic_mpa:.12g}, {poisson_value:.12g}",
        "*DENSITY",
        f"{density_converted:.12g}",
        "*SOLID SECTION, ELSET=EALL, MATERIAL=EVA_MATERIAL",
        "*STEP",
        "*FREQUENCY, STORAGE=YES",
    ])
    frequency_values = [str(requested_modes)]
    if lower_frequency != 0 or upper_frequency is not None:
        frequency_values.append(f"{float(lower_frequency):.12g}")
        if upper_frequency is not None:
            frequency_values.append(f"{float(upper_frequency):.12g}")
    lines.append(", ".join(frequency_values))
    lines.append("*BOUNDARY")
    for node_id, start, end, value in normalized_boundaries:
        lines.append(f"{node_id}, {start}, {end}, {value:.12g}")
    lines.extend([
        "*NODE FILE",
        "U",
        "*END STEP",
    ])
    deck_text = "\n".join(lines) + "\n"

    output_dir = static_adapter._output_dir()
    deck_id = "EVA-CCX-MODAL-" + uuid.uuid4().hex.upper()
    deck_path = output_dir / f"{deck_id}.inp"
    with deck_path.open("x", encoding="utf-8") as handle:
        handle.write(deck_text)
    validation = validate_calculix_input(deck_path)
    if not validation["ok"]:
        deck_path.unlink(missing_ok=True)
        raise ValueError(
            "Generated CalculiX modal input failed structural validation: "
            + "; ".join(validation["issues"])
        )

    ranks = {"public": 0, "internal": 1, "confidential": 2, "restricted": 3}
    if source_classification not in ranks:
        deck_path.unlink(missing_ok=True)
        raise ValueError("Source data classification is invalid")
    classification = (
        source_classification
        if ranks[source_classification] >= ranks["confidential"]
        else "confidential"
    )
    try:
        record = register_import(
            deck_path,
            source="engineering_generated:calculix_modal_deck",
            owner_id=owner_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            classification=classification,
            project_id=project_id,
            component_id=component_id,
        )
    except Exception:
        deck_path.unlink(missing_ok=True)
        raise
    digest = hashlib.sha256(deck_path.read_bytes()).hexdigest()
    manifest = {
        "deck_id": deck_id,
        "deck_path": str(deck_path.resolve()),
        "deck_data_id": record["data_id"],
        "sha256": digest,
        "model_name": model_name,
        "analysis_type": "modal_frequency",
        "material_id": material_id,
        "material_grade": material["grade"],
        "element_type": element_type,
        "node_count": len(node_map),
        "element_count": len(normalized_elements),
        "requested_modes": requested_modes,
        "frequency_range_cycles_per_time": {
            "lower": float(lower_frequency),
            "upper": None if upper_frequency is None else float(upper_frequency),
        },
        "density_tonne_per_mm3": density_converted,
        "unit_system": "mm-N-MPa-s-tonne",
        "classification": classification,
        "project_id": project_id,
        "component_id": component_id,
        "validation": validation,
        "status": "prepared_for_review",
        "created_by": actor_id,
        "solver_execution_performed": False,
        "engineering_approval": "not_granted",
    }
    manifest_path = output_dir / f"{deck_id}.json"
    with manifest_path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(manifest, indent=2, sort_keys=True))
    return manifest
