"""Local format/domain validators for engineering source files.

These checks are structural safeguards, not certified engineering verification.
Solver results, material behavior, mesh convergence, and machine safety still require
validated domain tools and qualified operator review.
"""
from __future__ import annotations

import hashlib
import math
import re
import struct
from pathlib import Path
from typing import Any


def _result(ok: bool, validator: str, issues: list[str], **details: Any) -> dict[str, Any]:
    return {
        "ok": ok,
        "validator": validator,
        "status": "passed" if ok else "rejected",
        "issues": issues,
        **details,
    }


_MAX_STEP_FILE_BYTES = 100 * 1024 * 1024
_MAX_STEP_ENTITY_COUNT = 2_000_000


def validate_step_file(file_path: str | Path) -> dict[str, Any]:
    path = Path(file_path)
    try:
        file_size = path.stat().st_size
    except OSError as exc:
        return _result(False, "step_header", [f"Unable to inspect STEP file: {type(exc).__name__}"])
    if file_size <= 0:
        return _result(False, "step_header", ["STEP file is empty"])
    if file_size > _MAX_STEP_FILE_BYTES:
        return _result(
            False, "step_header",
            [f"STEP file exceeds the {_MAX_STEP_FILE_BYTES}-byte size limit"],
            file_size_bytes=file_size, max_file_size_bytes=_MAX_STEP_FILE_BYTES,
        )
    try:
        text = path.read_text(encoding="latin-1", errors="strict")
    except OSError as exc:
        return _result(False, "step_header", [f"Unable to read STEP file: {type(exc).__name__}"])

    # STEP exchange structure: one header section, one data section, and exact
    # section ordering. Markers are checked across the complete bounded file.
    lines = text.splitlines()
    marker_positions: dict[str, list[int]] = {
        marker: [i for i, line in enumerate(lines) if line.strip().upper() == marker]
        for marker in (
            "ISO-10303-21;", "HEADER;", "DATA;", "ENDSEC;", "END-ISO-10303-21;"
        )
    }
    if len(marker_positions["ISO-10303-21;"]) != 1:
        return _result(False, "step_header", ["STEP must contain exactly one ISO-10303-21; start marker"])
    if len(marker_positions["HEADER;"]) != 1 or len(marker_positions["DATA;"]) != 1:
        return _result(False, "step_header", ["STEP must contain exactly one HEADER; and one DATA; section"])
    if len(marker_positions["END-ISO-10303-21;"]) != 1:
        return _result(False, "step_header", ["STEP must contain exactly one END-ISO-10303-21; end marker"])
    start_marker = marker_positions["ISO-10303-21;"][0]
    header_marker = marker_positions["HEADER;"][0]
    data_marker = marker_positions["DATA;"][0]
    end_marker = marker_positions["END-ISO-10303-21;"][0]
    endsec_positions = marker_positions["ENDSEC;"]
    if not (start_marker < header_marker < data_marker < end_marker):
        return _result(False, "step_header", ["STEP exchange markers are out of order"])
    if len(endsec_positions) != 2:
        return _result(False, "step_header", ["STEP must contain exactly two ENDSEC; section terminators"])
    if not (header_marker < endsec_positions[0] < data_marker < endsec_positions[1] < end_marker):
        return _result(False, "step_header", ["STEP HEADER/DATA section boundaries are malformed"])
    if any(line.strip() for line in lines[:start_marker] + lines[end_marker + 1:]):
        return _result(False, "step_header", ["Unexpected content outside the STEP exchange structure"])
    if any(line.strip() for line in lines[header_marker + 1:endsec_positions[0]] if line.strip().upper() in {
        "ISO-10303-21;", "HEADER;", "DATA;", "ENDSEC;", "END-ISO-10303-21;"
    }):
        return _result(False, "step_header", ["Unexpected exchange marker inside STEP HEADER section"])

    data_start = data_marker + 1
    data_end = endsec_positions[1]
    data_text = "\n".join(lines[data_start:data_end])
    if not data_text.strip():
        return _result(False, "step_header", ["STEP DATA section is empty"])

    # Validate entity assignment records without claiming full ISO 10303 grammar
    # validation. Entity values may span lines; semicolons inside quoted strings
    # are not record terminators.
    entity_matches = list(re.finditer(r"(?m)^\s*#(\d+)\s*=", data_text))
    entity_count = len(entity_matches)
    if entity_count == 0:
        return _result(False, "step_header", ["STEP DATA section contains no entity instances"])
    if entity_count > _MAX_STEP_ENTITY_COUNT:
        return _result(
            False, "step_header",
            [f"STEP entity count exceeds the {_MAX_STEP_ENTITY_COUNT}-entity limit"],
            entity_count=entity_count, max_entity_count=_MAX_STEP_ENTITY_COUNT,
            file_size_bytes=file_size,
        )
    entity_ids = [int(match.group(1)) for match in entity_matches]
    if any(entity_id <= 0 for entity_id in entity_ids):
        return _result(False, "step_header", ["STEP entity IDs must be positive integers"], entity_count=entity_count)
    if len(set(entity_ids)) != len(entity_ids):
        return _result(False, "step_header", ["STEP DATA section contains duplicate entity IDs"], entity_count=entity_count)
    if data_text[:entity_matches[0].start()].strip():
        return _result(False, "step_header", ["Unexpected non-entity content in STEP DATA section"], entity_count=entity_count)

    for index, match in enumerate(entity_matches):
        record_start = match.end()
        record_limit = entity_matches[index + 1].start() if index + 1 < entity_count else len(data_text)
        record = data_text[record_start:record_limit]
        body = record.lstrip()
        if not body or not (body.startswith("(") or re.match(r"[A-Z][A-Z0-9_]*\s*\(", body)):
            return _result(
                False, "step_header",
                [f"STEP entity #{entity_ids[index]} has an invalid entity instance body"],
                entity_count=entity_count,
            )
        in_string = False
        terminated = False
        cursor = 0
        while cursor < len(record):
            char = record[cursor]
            if char == "'":
                if in_string and cursor + 1 < len(record) and record[cursor + 1] == "'":
                    cursor += 2
                    continue
                in_string = not in_string
            elif char == ";" and not in_string:
                terminated = True
                if record[cursor + 1:].strip():
                    return _result(False, "step_header", [f"STEP entity #{entity_ids[index]} has trailing data after its terminator"], entity_count=entity_count)
                break
            cursor += 1
        if in_string:
            return _result(False, "step_header", [f"STEP entity #{entity_ids[index]} contains an unterminated quoted string"], entity_count=entity_count)
        if not terminated or not record[:cursor].strip():
            return _result(False, "step_header", [f"STEP entity #{entity_ids[index]} is malformed or missing its semicolon terminator"], entity_count=entity_count)

    # Every instance reference in DATA must resolve to an entity declared in this file.
    # Ignore quoted strings (including doubled apostrophe escapes) so text such as '#999'
    # is not mistaken for a reference.
    reference_scan_text = re.sub(r"'(?:''|[^'])*'", " ", data_text, flags=re.DOTALL)
    referenced_ids = {
        int(match.group(1))
        for match in re.finditer(r"(?<![A-Za-z0-9_])#(\d+)\b", reference_scan_text)
    }
    missing_references = sorted(referenced_ids - set(entity_ids))
    if missing_references:
        return _result(
            False, "step_header",
            [f"STEP DATA section references missing entity IDs: {missing_references[:20]}"],
            entity_count=entity_count, missing_entity_references=missing_references[:20],
        )

    upper = data_text.upper()
    si_prefix_scales = {
        "$": ("metre", 1000.0),
        ".MILLI.": ("millimetre", 1.0),
        ".CENTI.": ("centimetre", 10.0),
        ".DECI.": ("decimetre", 100.0),
        ".MICRO.": ("micrometre", 0.001),
        ".KILO.": ("kilometre", 1000000.0),
    }
    detected_units = []
    for match in re.finditer(
        r"SI_UNIT\s*\(\s*(\$|\.[A-Z]+\.)\s*,\s*\.METRE\.\s*\)", upper
    ):
        definition = si_prefix_scales.get(match.group(1))
        if definition:
            detected_units.append(definition)

    conversion_units = {
        "INCH": ("inch", 25.4), "INCHES": ("inch", 25.4),
        "FOOT": ("foot", 304.8), "FEET": ("foot", 304.8),
        "MILLIMETRE": ("millimetre", 1.0), "MILLIMETER": ("millimetre", 1.0),
        "CENTIMETRE": ("centimetre", 10.0), "CENTIMETER": ("centimetre", 10.0),
        "METRE": ("metre", 1000.0), "METER": ("metre", 1000.0),
    }
    for match in re.finditer(r"CONVERSION_BASED_UNIT\s*\(\s*'([^']+)'", upper):
        definition = conversion_units.get(match.group(1).strip())
        if definition:
            detected_units.append(definition)

    unique_units = set(detected_units)
    if not unique_units:
        return _result(
            False, "step_header",
            ["STEP length unit is missing or unsupported; explicit mm conversion is required"],
            entity_count=entity_count, file_size_bytes=file_size,
        )
    if len(unique_units) != 1:
        return _result(
            False, "step_header",
            ["STEP contains conflicting or ambiguous length-unit definitions"],
            entity_count=entity_count, file_size_bytes=file_size,
        )
    length_unit, scale_to_mm = next(iter(unique_units))
    return _result(
        True, "step_header", [], entity_count=entity_count,
        file_size_bytes=file_size, max_file_size_bytes=_MAX_STEP_FILE_BYTES,
        max_entity_count=_MAX_STEP_ENTITY_COUNT,
        length_unit=length_unit, scale_to_mm=scale_to_mm,
        target_length_unit="mm",
        geometry_validation="pending_occt_or_cad_kernel",
        structural_validation="step_exchange_sections_and_entity_records",
    )

def _triangle_area(a: tuple[float, float, float],
                   b: tuple[float, float, float],
                   c: tuple[float, float, float]) -> float:
    ab = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    ac = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
    cross = (
        ab[1] * ac[2] - ab[2] * ac[1],
        ab[2] * ac[0] - ab[0] * ac[2],
        ab[0] * ac[1] - ab[1] * ac[0],
    )
    return 0.5 * math.sqrt(sum(value * value for value in cross))


def validate_stl_file(file_path: str | Path) -> dict[str, Any]:
    path = Path(file_path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        return _result(False, "stl_mesh", [f"Unable to read STL: {type(exc).__name__}"])
    triangles: list[tuple[tuple[float, float, float], ...]] = []
    is_binary = False
    if len(data) >= 84:
        count = struct.unpack_from("<I", data, 80)[0]
        if 84 + count * 50 == len(data):
            is_binary = True
            offset = 84
            for _ in range(count):
                values = struct.unpack_from("<12fH", data, offset)
                vertices = (
                    (values[3], values[4], values[5]),
                    (values[6], values[7], values[8]),
                    (values[9], values[10], values[11]),
                )
                triangles.append(vertices)
                offset += 50
    if not is_binary:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return _result(False, "stl_mesh", ["STL is neither a valid binary STL nor UTF-8 ASCII STL"])
        if "solid" not in text[:256].lower() or "endsolid" not in text.lower():
            return _result(False, "stl_mesh", ["ASCII STL solid/endsolid markers are missing"])
        vertices = []
        for match in re.finditer(
            r"(?im)^\s*vertex\s+([-+\d.eE]+)\s+([-+\d.eE]+)\s+([-+\d.eE]+)",
            text,
        ):
            try:
                vertices.append(tuple(float(match.group(i)) for i in (1, 2, 3)))
            except ValueError:
                return _result(False, "stl_mesh", ["ASCII STL contains an invalid vertex"])
        if not vertices or len(vertices) % 3:
            return _result(False, "stl_mesh", ["ASCII STL must contain complete triangle vertex triplets"])
        triangles = [tuple(vertices[i:i + 3]) for i in range(0, len(vertices), 3)]

    if not triangles:
        return _result(False, "stl_mesh", ["STL contains no triangles"])
    all_points = [point for triangle in triangles for point in triangle]
    if any(not math.isfinite(value) for point in all_points for value in point):
        return _result(False, "stl_mesh", ["STL contains NaN or infinite coordinates"])
    degenerate = sum(1 for a, b, c in triangles if _triangle_area(a, b, c) <= 1e-12)
    mins = [min(point[axis] for point in all_points) for axis in range(3)]
    maxs = [max(point[axis] for point in all_points) for axis in range(3)]
    issues = []
    warnings = []
    if degenerate:
        issues.append(f"STL contains {degenerate} degenerate triangle(s)")
    if any(maxs[i] - mins[i] <= 1e-12 for i in range(3)):
        warnings.append("STL has a zero-thickness bounding-box axis; review thin or planar geometry")
    return _result(
        not issues, "stl_mesh", issues,
        warnings=warnings,
        triangle_count=len(triangles),
        degenerate_triangle_count=degenerate,
        bounding_box={"min": mins, "max": maxs},
        binary=is_binary,
        watertightness="not_checked",
        self_intersection="not_checked",
    )


_GCODE_G = {
    0, 1, 2, 3, 4, 17, 18, 19, 20, 21, 28, 40, 41, 42, 43, 49,
    54, 55, 56, 57, 58, 59, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89,
    90, 91, 92,
}
_GCODE_M = {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 30}
_GCODE_TOKEN = re.compile(r"([A-Z])\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+))")


def validate_obj_file(file_path: str | Path) -> dict[str, Any]:
    path = Path(file_path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return _result(False, "obj_mesh", [f"Unable to read OBJ: {type(exc).__name__}"])
    vertices: list[tuple[float, float, float]] = []
    faces: list[list[int]] = []
    issues: list[str] = []
    for line_number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if parts[0] == "v":
            if len(parts) < 4:
                issues.append(f"Line {line_number}: OBJ vertex requires three coordinates")
                continue
            try:
                point = tuple(float(value) for value in parts[1:4])
            except ValueError:
                issues.append(f"Line {line_number}: invalid OBJ vertex coordinate")
                continue
            if any(not math.isfinite(value) for value in point):
                issues.append(f"Line {line_number}: non-finite OBJ vertex coordinate")
                continue
            vertices.append(point)
        elif parts[0] == "f":
            if len(parts) < 4:
                issues.append(f"Line {line_number}: OBJ face requires at least three vertices")
                continue
            indices = []
            for token in parts[1:]:
                try:
                    raw_index = int(token.split("/", 1)[0])
                except ValueError:
                    issues.append(f"Line {line_number}: invalid OBJ face index")
                    indices = []
                    break
                index = raw_index - 1 if raw_index > 0 else len(vertices) + raw_index
                if index < 0 or index >= len(vertices):
                    issues.append(f"Line {line_number}: OBJ face references a missing vertex")
                    indices = []
                    break
                indices.append(index)
            if indices:
                faces.append(indices)
    if not vertices:
        issues.append("OBJ contains no vertices")
    if not faces:
        issues.append("OBJ contains no polygon faces")
    degenerate_triangles = 0
    for face in faces:
        for index in range(1, len(face) - 1):
            if _triangle_area(vertices[face[0]], vertices[face[index]], vertices[face[index + 1]]) <= 1e-12:
                degenerate_triangles += 1
    if degenerate_triangles:
        issues.append(f"OBJ contains {degenerate_triangles} degenerate triangle(s)")
    if vertices:
        mins = [min(point[axis] for point in vertices) for axis in range(3)]
        maxs = [max(point[axis] for point in vertices) for axis in range(3)]
    else:
        mins, maxs = [], []
    return _result(
        not issues, "obj_mesh", issues,
        vertex_count=len(vertices), face_count=len(faces),
        degenerate_triangle_count=degenerate_triangles,
        bounding_box={"min": mins, "max": maxs} if vertices else None,
        manifoldness="not_checked",
    )


def _triangle_mean_ratio(
    points: list[tuple[float, float, float]],
) -> tuple[float, float, float]:
    """Return TRI3 mean-ratio quality, area, and longest edge; 1.0 is equilateral."""
    a, b, c = points
    edge_sq = [
        sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3))
        for i, j in ((0, 1), (1, 2), (2, 0))
    ]
    ab = tuple(b[i] - a[i] for i in range(3))
    ac = tuple(c[i] - a[i] for i in range(3))
    cross = (
        ab[1] * ac[2] - ab[2] * ac[1],
        ab[2] * ac[0] - ab[0] * ac[2],
        ab[0] * ac[1] - ab[1] * ac[0],
    )
    area = 0.5 * math.sqrt(sum(value * value for value in cross))
    edge_sum = sum(edge_sq)
    quality = (4.0 * math.sqrt(3.0) * area / edge_sum) if edge_sum > 0.0 else 0.0
    return quality, area, math.sqrt(max(edge_sq, default=0.0))


def _tri6_surface_jacobian_metrics(
    points: list[tuple[float, float, float]],
) -> tuple[float, float, bool]:
    """Return TRI6 surface Jacobian magnitude, tangent scaled metric and sampled fold flag.

    Uses the quadratic Lagrange triangle basis in Gmsh order: three vertices,
    then midside nodes on edges (0-1), (1-2), (2-0). Samples a 7-point
    degree-5 Dunavant pattern. Sampling is diagnostic, not a proof between points.
    """
    a = 0.059715871789770
    b = 0.470142064105115
    c = 0.797426985353087
    d = 0.101286507323456
    samples = (
        (1.0 / 3.0, 1.0 / 3.0),
        (a, b), (b, a), (b, b),
        (c, d), (d, c), (d, d),
    )
    min_jacobian = math.inf
    min_scaled = math.inf
    reference_normal = None
    folded = False
    for r, s in samples:
        l1, l2, l3 = 1.0 - r - s, r, s
        derivatives = (
            (1.0 - 4.0 * l1, 1.0 - 4.0 * l1),
            (4.0 * l2 - 1.0, 0.0),
            (0.0, 4.0 * l3 - 1.0),
            (4.0 * (l1 - l2), -4.0 * l2),
            (4.0 * l3, 4.0 * l2),
            (-4.0 * l3, 4.0 * (l1 - l3)),
        )
        tangent_r = [0.0, 0.0, 0.0]
        tangent_s = [0.0, 0.0, 0.0]
        for point, (dr, ds) in zip(points, derivatives):
            for axis in range(3):
                tangent_r[axis] += point[axis] * dr
                tangent_s[axis] += point[axis] * ds
        normal = (
            tangent_r[1] * tangent_s[2] - tangent_r[2] * tangent_s[1],
            tangent_r[2] * tangent_s[0] - tangent_r[0] * tangent_s[2],
            tangent_r[0] * tangent_s[1] - tangent_r[1] * tangent_s[0],
        )
        norm_r = math.sqrt(sum(value * value for value in tangent_r))
        norm_s = math.sqrt(sum(value * value for value in tangent_s))
        jacobian = math.sqrt(sum(value * value for value in normal))
        denominator = norm_r * norm_s
        scaled = jacobian / denominator if denominator > 0.0 else 0.0
        if reference_normal is None:
            reference_normal = normal
        elif sum(reference_normal[i] * normal[i] for i in range(3)) < -1e-10 * max(
            math.sqrt(sum(value * value for value in reference_normal)) * jacobian,
            1e-300,
        ):
            folded = True
        min_jacobian = min(min_jacobian, jacobian)
        min_scaled = min(min_scaled, scaled)
    return min_jacobian, min_scaled, folded


def _quad4_surface_jacobian_metrics(
    points: list[tuple[float, float, float]],
) -> tuple[float, float, bool]:
    """Return minimum QUAD4 surface Jacobian, scaled Jacobian, and fold flag.

    Metrics are sampled at the 2x2 Gauss points. The scaled value is the
    sine of the angle between parametric tangents (0..1), not a signed
    volume Jacobian. A normal reversal between samples flags a fold.
    """
    signs = ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))
    gauss = 1.0 / math.sqrt(3.0)
    min_jacobian = math.inf
    min_scaled = math.inf
    reference_normal = None
    folded = False
    for xi in (-gauss, gauss):
        for eta in (-gauss, gauss):
            tangent_xi = [0.0, 0.0, 0.0]
            tangent_eta = [0.0, 0.0, 0.0]
            for point, (sx, sy) in zip(points, signs):
                dxi = sx * (1.0 + sy * eta) / 4.0
                deta = sy * (1.0 + sx * xi) / 4.0
                for axis in range(3):
                    tangent_xi[axis] += point[axis] * dxi
                    tangent_eta[axis] += point[axis] * deta
            normal = (
                tangent_xi[1] * tangent_eta[2] - tangent_xi[2] * tangent_eta[1],
                tangent_xi[2] * tangent_eta[0] - tangent_xi[0] * tangent_eta[2],
                tangent_xi[0] * tangent_eta[1] - tangent_xi[1] * tangent_eta[0],
            )
            norm_xi = math.sqrt(sum(value * value for value in tangent_xi))
            norm_eta = math.sqrt(sum(value * value for value in tangent_eta))
            jacobian = math.sqrt(sum(value * value for value in normal))
            denominator = norm_xi * norm_eta
            scaled = jacobian / denominator if denominator > 0.0 else 0.0
            if reference_normal is None:
                reference_normal = normal
            elif sum(reference_normal[i] * normal[i] for i in range(3)) < -1e-10 * max(
                math.sqrt(sum(v*v for v in reference_normal)) * jacobian, 1e-300
            ):
                folded = True
            min_jacobian = min(min_jacobian, jacobian)
            min_scaled = min(min_scaled, scaled)
    return min_jacobian, min_scaled, folded


def _tetra_signed_volume(
    points: list[tuple[float, float, float]],
) -> float:
    """Return signed TET4 volume; negative values indicate reversed orientation."""
    a, b, c, d = points
    ab = tuple(b[i] - a[i] for i in range(3))
    ac = tuple(c[i] - a[i] for i in range(3))
    ad = tuple(d[i] - a[i] for i in range(3))
    cross = (
        ac[1] * ad[2] - ac[2] * ad[1],
        ac[2] * ad[0] - ac[0] * ad[2],
        ac[0] * ad[1] - ac[1] * ad[0],
    )
    return sum(ab[i] * cross[i] for i in range(3)) / 6.0


def _tetra_mean_ratio(
    points: list[tuple[float, float, float]], volume: float,
) -> float:
    """Scale-independent TET4 mean-ratio quality (1.0 is equilateral)."""
    edge_sum = 0.0
    for i, j in ((0, 1), (0, 2), (0, 3), (1, 2), (1, 3), (2, 3)):
        edge_sum += sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3))
    if edge_sum <= 0.0:
        return 0.0
    return (12.0 * (3.0 * abs(volume)) ** (2.0 / 3.0)) / edge_sum


def _tet10_jacobian_metrics(
    points: list[tuple[float, float, float]],
) -> tuple[float, float]:
    """Return minimum TET10 determinant and signed scaled Jacobian at degree-2 tetra samples.

    Uses quadratic Lagrange tetrahedral shape functions in barycentric
    coordinates and the four-point degree-2 tetrahedral quadrature rule.
    Sampled positivity does not certify the Jacobian between sample points.
    """
    a = (5.0 + 3.0 * math.sqrt(5.0)) / 20.0
    b = (5.0 - math.sqrt(5.0)) / 20.0
    barycentric_samples = (
        (a, b, b, b), (b, a, b, b), (b, b, a, b), (b, b, b, a),
    )
    # Gmsh TET10 edge order: 1-2, 2-3, 3-1, 1-4, 3-4, 2-4.
    edge_nodes = ((0, 1), (1, 2), (2, 0), (0, 3), (2, 3), (1, 3))
    d_lambda = ((-1.0, -1.0, -1.0), (1.0, 0.0, 0.0),
                (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    min_det = math.inf
    min_scaled = math.inf

    for barycentric in barycentric_samples:
        derivatives: list[tuple[float, float, float]] = []
        for index, value in enumerate(barycentric):
            factor = 4.0 * value - 1.0
            derivatives.append(tuple(
                factor * d_lambda[index][axis] for axis in range(3)
            ))
        for first, second in edge_nodes:
            derivatives.append(tuple(
                4.0 * (
                    d_lambda[first][axis] * barycentric[second]
                    + barycentric[first] * d_lambda[second][axis]
                )
                for axis in range(3)
            ))

        columns = [[0.0, 0.0, 0.0] for _ in range(3)]
        for node_index, deriv in enumerate(derivatives):
            for param_axis in range(3):
                for coord_axis in range(3):
                    columns[param_axis][coord_axis] += (
                        points[node_index][coord_axis] * deriv[param_axis]
                    )
        first, second, third = columns
        cross = (
            second[1] * third[2] - second[2] * third[1],
            second[2] * third[0] - second[0] * third[2],
            second[0] * third[1] - second[1] * third[0],
        )
        determinant = sum(first[axis] * cross[axis] for axis in range(3))
        denominator = math.prod(
            math.sqrt(sum(value * value for value in column))
            for column in columns
        )
        scaled = determinant / denominator if denominator > 0.0 else 0.0
        min_det = min(min_det, determinant)
        min_scaled = min(min_scaled, scaled)
    return min_det, min_scaled



def _tet20_jacobian_metrics(
    points: list[tuple[float, float, float]],
) -> tuple[float, float]:
    """Return sampled minimum TET20 determinant and signed scaled Jacobian.

    Uses cubic Lagrange tetrahedral shape functions and a barycentric
    degree-4 lattice of sample points. Sampling is diagnostic and does not
    certify Jacobian positivity between sample locations.
    """
    # Gmsh TET20: corners; two nodes per edge in directed edge order;
    # then one interior node on each face in Gmsh face order.
    edge_specs = (
        (0, 1), (1, 2), (2, 0), (3, 0), (3, 2), (3, 1),
    )
    face_specs = ((0, 2, 1), (0, 1, 3), (0, 3, 2), (3, 1, 2))
    d_lambda = ((-1.0, -1.0, -1.0), (1.0, 0.0, 0.0),
                (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    samples = []
    for i in range(5):
        for j in range(5 - i):
            for k in range(5 - i - j):
                l = 4 - i - j - k
                samples.append((i / 4.0, j / 4.0, k / 4.0, l / 4.0))
    min_det = math.inf
    min_scaled = math.inf
    for lam in samples:
        derivs = []
        # Four cubic corner functions: 0.5*l*(3*l-1)*(3*l-2).
        for index, value in enumerate(lam):
            factor = 13.5 * value * value - 9.0 * value + 1.0
            derivs.append(tuple(factor * d_lambda[index][axis] for axis in range(3)))
        # Two cubic nodes on each directed edge, at 1/3 and 2/3.
        for first, second in edge_specs:
            li, lj = lam[first], lam[second]
            # First node is 2/3 from first corner; second is 2/3 from second.
            deriv_first = [0.0, 0.0, 0.0]
            deriv_second = [0.0, 0.0, 0.0]
            for axis in range(3):
                deriv_first[axis] = 4.5 * (
                    d_lambda[first][axis] * lj * (6.0 * li - 1.0)
                    + d_lambda[second][axis] * li * (3.0 * li - 1.0)
                )
                deriv_second[axis] = 4.5 * (
                    d_lambda[second][axis] * li * (6.0 * lj - 1.0)
                    + d_lambda[first][axis] * lj * (3.0 * lj - 1.0)
                )
            derivs.extend((tuple(deriv_first), tuple(deriv_second)))
        # Cubic face-interior functions: 27*l_i*l_j*l_k.
        for first, second, third in face_specs:
            derivs.append(tuple(
                27.0 * (
                    d_lambda[first][axis] * lam[second] * lam[third]
                    + lam[first] * d_lambda[second][axis] * lam[third]
                    + lam[first] * lam[second] * d_lambda[third][axis]
                )
                for axis in range(3)
            ))
        columns = [[0.0, 0.0, 0.0] for _ in range(3)]
        for node_index, deriv in enumerate(derivs):
            for param_axis in range(3):
                for coord_axis in range(3):
                    columns[param_axis][coord_axis] += (
                        points[node_index][coord_axis] * deriv[param_axis]
                    )
        first, second, third = columns
        cross = (
            second[1] * third[2] - second[2] * third[1],
            second[2] * third[0] - second[0] * third[2],
            second[0] * third[1] - second[1] * third[0],
        )
        determinant = sum(first[axis] * cross[axis] for axis in range(3))
        denominator = math.prod(
            math.sqrt(sum(value * value for value in column))
            for column in columns
        )
        scaled = determinant / denominator if denominator > 0.0 else 0.0
        min_det = min(min_det, determinant)
        min_scaled = min(min_scaled, scaled)
    return min_det, min_scaled


def _hex8_jacobian_metrics(points: list[tuple[float, float, float]]) -> tuple[float, float]:
    """Return minimum 2x2x2 Gauss-point Jacobian determinant and scaled Jacobian."""
    signs = ((-1.,-1.,-1.),(1.,-1.,-1.),(1.,1.,-1.),(-1.,1.,-1.),
             (-1.,-1.,1.),(1.,-1.,1.),(1.,1.,1.),(-1.,1.,1.))
    gauss = 1.0 / math.sqrt(3.0)
    min_det = math.inf
    min_scaled = math.inf
    for xi in (-gauss, gauss):
        for eta in (-gauss, gauss):
            for zeta in (-gauss, gauss):
                columns = [[0.0, 0.0, 0.0] for _ in range(3)]
                for n, (sx, sy, sz) in enumerate(signs):
                    derivs = (sx*(1+sy*eta)*(1+sz*zeta)/8, sy*(1+sx*xi)*(1+sz*zeta)/8, sz*(1+sx*xi)*(1+sy*eta)/8)
                    for p in range(3):
                        for axis in range(3):
                            columns[p][axis] += points[n][axis] * derivs[p]
                a, b, d = columns
                cross = (b[1]*d[2]-b[2]*d[1], b[2]*d[0]-b[0]*d[2], b[0]*d[1]-b[1]*d[0])
                det = sum(a[i]*cross[i] for i in range(3))
                denom = math.prod(math.sqrt(sum(v*v for v in col)) for col in columns)
                scaled = det / denom if denom > 0.0 else 0.0
                min_det = min(min_det, det)
                min_scaled = min(min_scaled, scaled)
    return min_det, min_scaled



def _hex27_jacobian_metrics(points: list[tuple[float, float, float]]) -> tuple[float, float]:
    """Sample HEX27 determinant and signed scaled Jacobian at 3x3x3 Gauss points.

    Tensor-product quadratic Lagrange interpolation in Gmsh node order.
    Sampling is diagnostic and does not prove positivity between samples.
    """
    reference_nodes = (
        (-1,-1,-1),(1,-1,-1),(1,1,-1),(-1,1,-1),
        (-1,-1,1),(1,-1,1),(1,1,1),(-1,1,1),
        (0,-1,-1),(1,0,-1),(0,1,-1),(-1,0,-1),
        (0,-1,1),(1,0,1),(0,1,1),(-1,0,1),
        (-1,-1,0),(1,-1,0),(1,1,0),(-1,1,0),
        (0,0,-1),(0,0,1),(0,-1,0),(1,0,0),(0,1,0),(-1,0,0),(0,0,0),
    )
    gauss=math.sqrt(3.0/5.0); samples=(-gauss,0.0,gauss)
    min_det,min_scaled=math.inf,math.inf
    for xi in samples:
        for eta in samples:
            for zeta in samples:
                params=(xi,eta,zeta); columns=[[0.0,0.0,0.0] for _ in range(3)]
                for node_index,node in enumerate(reference_nodes):
                    basis=[]; deriv=[]
                    for x,n in zip(params,node):
                        if n==-1: basis.append(0.5*x*(x-1.0)); deriv.append(x-0.5)
                        elif n==0: basis.append(1.0-x*x); deriv.append(-2.0*x)
                        else: basis.append(0.5*x*(x+1.0)); deriv.append(x+0.5)
                    for p in range(3):
                        dshape=deriv[p]*basis[(p+1)%3]*basis[(p+2)%3]
                        for axis in range(3): columns[p][axis]+=points[node_index][axis]*dshape
                a,b,c=columns
                cross=(b[1]*c[2]-b[2]*c[1],b[2]*c[0]-b[0]*c[2],b[0]*c[1]-b[1]*c[0])
                det=sum(a[i]*cross[i] for i in range(3))
                denom=math.prod(math.sqrt(sum(v*v for v in col)) for col in columns)
                scaled=det/denom if denom>0.0 else 0.0
                min_det=min(min_det,det); min_scaled=min(min_scaled,scaled)
    return min_det,min_scaled


def _hex20_jacobian_metrics(
    points: list[tuple[float, float, float]],
) -> tuple[float, float]:
    """Return minimum HEX20 determinant and signed scaled Jacobian at 3x3x3 Gauss samples.

    Uses the 20-node serendipity hexahedron interpolation and the tensor
    product of three-point Gauss-Legendre sample locations. These samples
    do not certify Jacobian positivity between sample locations.
    """
    corner_signs = (
        (-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
        (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1),
    )
    # Edge entries follow Gmsh HEX20 ordering: (axis, fixed sign 1, fixed sign 2).
    edge_specs = (
        ("xi", -1, -1), ("eta", 1, -1), ("xi", 1, -1), ("eta", -1, -1),
        ("xi", -1, 1), ("eta", 1, 1), ("xi", 1, 1), ("eta", -1, 1),
        ("zeta", -1, -1), ("zeta", 1, -1), ("zeta", 1, 1), ("zeta", -1, 1),
    )
    gauss = math.sqrt(3.0 / 5.0)
    sample_points = (-gauss, 0.0, gauss)
    min_det = math.inf
    min_scaled = math.inf

    for xi in sample_points:
        for eta in sample_points:
            for zeta in sample_points:
                derivatives: list[tuple[float, float, float]] = []
                for sx, sy, sz in corner_signs:
                    ax, ay, az = 1.0 + sx * xi, 1.0 + sy * eta, 1.0 + sz * zeta
                    linear = sx * xi + sy * eta + sz * zeta - 2.0
                    derivatives.append((
                        sx * ay * az * (linear + ax) / 8.0,
                        sy * ax * az * (linear + ay) / 8.0,
                        sz * ax * ay * (linear + az) / 8.0,
                    ))

                for axis_name, first_sign, second_sign in edge_specs:
                    if axis_name == "xi":
                        by, cz = 1.0 + first_sign * eta, 1.0 + second_sign * zeta
                        derivatives.append((
                            -0.5 * xi * by * cz,
                            0.25 * (1.0 - xi * xi) * first_sign * cz,
                            0.25 * (1.0 - xi * xi) * by * second_sign,
                        ))
                    elif axis_name == "eta":
                        ax, cz = 1.0 + first_sign * xi, 1.0 + second_sign * zeta
                        derivatives.append((
                            0.25 * first_sign * (1.0 - eta * eta) * cz,
                            -0.5 * eta * ax * cz,
                            0.25 * second_sign * ax * (1.0 - eta * eta),
                        ))
                    else:
                        ax, by = 1.0 + first_sign * xi, 1.0 + second_sign * eta
                        derivatives.append((
                            0.25 * first_sign * by * (1.0 - zeta * zeta),
                            0.25 * second_sign * ax * (1.0 - zeta * zeta),
                            -0.5 * zeta * ax * by,
                        ))

                columns = [[0.0, 0.0, 0.0] for _ in range(3)]
                for node_index, deriv in enumerate(derivatives):
                    for param_axis in range(3):
                        for coord_axis in range(3):
                            columns[param_axis][coord_axis] += (
                                points[node_index][coord_axis] * deriv[param_axis]
                            )
                a, b, c = columns
                cross = (
                    b[1] * c[2] - b[2] * c[1],
                    b[2] * c[0] - b[0] * c[2],
                    b[0] * c[1] - b[1] * c[0],
                )
                determinant = sum(a[i] * cross[i] for i in range(3))
                denominator = math.prod(
                    math.sqrt(sum(value * value for value in column))
                    for column in columns
                )
                scaled = determinant / denominator if denominator > 0.0 else 0.0
                min_det = min(min_det, determinant)
                min_scaled = min(min_scaled, scaled)
    return min_det, min_scaled


def _pyramid5_corner_tetra_metrics(points: list[tuple[float, float, float]]) -> tuple[float, float]:
    """Return minimum signed corner-tetra determinant and scaled Jacobian.

    Four tetrahedra (corner, next, previous, apex) assess the four base
    corners. This is a corner-based pyramid metric, not a full-domain
    isoparametric Jacobian positivity proof.
    """
    min_determinant = math.inf
    min_scaled_jacobian = math.inf
    for corner in range(4):
        indices = (corner, (corner + 1) % 4, (corner - 1) % 4, 4)
        origin, p1, p2, p3 = (points[index] for index in indices)
        vectors = [
            tuple(point[axis] - origin[axis] for axis in range(3))
            for point in (p1, p2, p3)
        ]
        a, b, c = vectors
        cross = (
            b[1] * c[2] - b[2] * c[1],
            b[2] * c[0] - b[0] * c[2],
            b[0] * c[1] - b[1] * c[0],
        )
        determinant = sum(a[axis] * cross[axis] for axis in range(3))
        denominator = math.prod(
            math.sqrt(sum(value * value for value in vector))
            for vector in vectors
        )
        scaled = determinant / denominator if denominator > 0.0 else 0.0
        min_determinant = min(min_determinant, determinant)
        min_scaled_jacobian = min(min_scaled_jacobian, scaled)
    return min_determinant, min_scaled_jacobian


def _prism6_jacobian_metrics(points: list[tuple[float, float, float]]) -> tuple[float, float]:
    """Return minimum PRISM6 Jacobian determinant and signed scaled Jacobian.

    Uses the three-point degree-2 triangle rule crossed with two-point
    Gauss-Legendre integration in the extrusion coordinate.
    """
    triangle_points = ((1.0 / 6.0, 1.0 / 6.0), (2.0 / 3.0, 1.0 / 6.0),
                       (1.0 / 6.0, 2.0 / 3.0))
    gauss = 1.0 / math.sqrt(3.0)
    min_det = math.inf
    min_scaled = math.inf
    for r, q in triangle_points:
        for t in (-gauss, gauss):
            derivatives = (
                (-(1-t)/2, -(1-t)/2, -(1-r-q)/2),
                ((1-t)/2, 0.0, -r/2),
                (0.0, (1-t)/2, -q/2),
                (-(1+t)/2, -(1+t)/2, (1-r-q)/2),
                ((1+t)/2, 0.0, r/2),
                (0.0, (1+t)/2, q/2),
            )
            columns = [[0.0, 0.0, 0.0] for _ in range(3)]
            for node_index, deriv in enumerate(derivatives):
                for param_axis in range(3):
                    for coord_axis in range(3):
                        columns[param_axis][coord_axis] += (
                            points[node_index][coord_axis] * deriv[param_axis]
                        )
            a, b, c = columns
            cross = (
                b[1]*c[2] - b[2]*c[1],
                b[2]*c[0] - b[0]*c[2],
                b[0]*c[1] - b[1]*c[0],
            )
            det = sum(a[i] * cross[i] for i in range(3))
            denominator = math.prod(
                math.sqrt(sum(value * value for value in column))
                for column in columns
            )
            scaled = det / denominator if denominator > 0.0 else 0.0
            min_det = min(min_det, det)
            min_scaled = min(min_scaled, scaled)
    return min_det, min_scaled



def _prism18_jacobian_metrics(points: list[tuple[float, float, float]]) -> tuple[float, float]:
    """Sample the Gmsh PRISM18 quadratic mapping at triangle x line Gauss points.

    The 18-node basis is the tensor product of quadratic triangle and
    quadratic line Lagrange functions. Sampling is diagnostic, not a proof
    of Jacobian positivity over the complete reference element.
    """
    triangle_samples=((1/6,1/6),(2/3,1/6),(1/6,2/3))
    gauss=math.sqrt(3.0/5.0)
    line_samples=(-gauss,0.0,gauss)
    dl=((-1.0,-1.0),(1.0,0.0),(0.0,1.0))
    min_det=min_scaled=math.inf
    for r,q in triangle_samples:
        lam=(1.0-r-q,r,q)
        tv=[v*(2.0*v-1.0) for v in lam]
        td=[tuple((4.0*lam[i]-1.0)*dl[i][a] for a in range(2)) for i in range(3)]
        for i,j in ((0,1),(1,2),(2,0)):
            tv.append(4.0*lam[i]*lam[j])
            td.append(tuple(4.0*(dl[i][a]*lam[j]+lam[i]*dl[j][a]) for a in range(2)))
        for z in line_samples:
            zv=(0.5*z*(z-1.0),0.5*z*(z+1.0),1.0-z*z)
            zd=(z-0.5,z+0.5,-2.0*z)
            tensor=[]
            for layer in range(3):
                for n in range(6):
                    tensor.append((td[n][0]*zv[layer],td[n][1]*zv[layer],tv[n]*zd[layer]))
            # Tensor layers: bottom, top, middle. Convert to Gmsh order:
            # corners, bottom/top/vertical edge mids, then quad-face centres.
            derivs=(tensor[0],tensor[1],tensor[2],tensor[6],tensor[7],tensor[8],
                    tensor[3],tensor[4],tensor[5],tensor[9],tensor[10],tensor[11],
                    tensor[12],tensor[13],tensor[14],tensor[15],tensor[16],tensor[17])
            cols=[[0.0,0.0,0.0] for _ in range(3)]
            for n,d in enumerate(derivs):
                for p in range(3):
                    for a in range(3):
                        cols[p][a]+=points[n][a]*d[p]
            a,b,c=cols
            cross=(b[1]*c[2]-b[2]*c[1],b[2]*c[0]-b[0]*c[2],b[0]*c[1]-b[1]*c[0])
            det=sum(a[k]*cross[k] for k in range(3))
            denom=math.prod(math.sqrt(sum(v*v for v in col)) for col in cols)
            scaled=det/denom if denom>0.0 else 0.0
            min_det=min(min_det,det); min_scaled=min(min_scaled,scaled)
    return min_det,min_scaled

def _quad8_surface_jacobian_metrics(
    points: list[tuple[float, float, float]],
) -> tuple[float, float, bool]:
    """Return minimum QUAD8 surface Jacobian magnitude, tangent scaled Jacobian,
    and sampled normal-reversal flag at a 3x3 Gauss-point grid.

    The unsigned scaled Jacobian is |dX/dxi x dX/deta| /
    (|dX/dxi| |dX/deta|). Sampling does not certify positivity between points.
    """
    gauss = math.sqrt(3.0 / 5.0)
    sample_points = (-gauss, 0.0, gauss)
    min_jacobian = math.inf
    min_scaled = math.inf
    reference_normal = None
    folded = False
    for xi in sample_points:
        for eta in sample_points:
            derivatives = (
                (0.25 * (1.0 - eta) * (2.0 * xi + eta),
                 0.25 * (1.0 - xi) * (xi + 2.0 * eta)),
                (0.25 * (1.0 - eta) * (2.0 * xi - eta),
                 0.25 * (1.0 + xi) * (-xi + 2.0 * eta)),
                (0.25 * (1.0 + eta) * (2.0 * xi + eta),
                 0.25 * (1.0 + xi) * (xi + 2.0 * eta)),
                (0.25 * (1.0 + eta) * (2.0 * xi - eta),
                 0.25 * (1.0 - xi) * (-xi + 2.0 * eta)),
                (-xi * (1.0 - eta), -0.5 * (1.0 - xi * xi)),
                (0.5 * (1.0 - eta * eta), -(1.0 + xi) * eta),
                (-xi * (1.0 + eta), 0.5 * (1.0 - xi * xi)),
                (-0.5 * (1.0 - eta * eta), -(1.0 - xi) * eta),
            )
            tangent_xi = [0.0, 0.0, 0.0]
            tangent_eta = [0.0, 0.0, 0.0]
            for point, (dxi, deta) in zip(points, derivatives):
                for axis in range(3):
                    tangent_xi[axis] += point[axis] * dxi
                    tangent_eta[axis] += point[axis] * deta
            normal = (
                tangent_xi[1] * tangent_eta[2] - tangent_xi[2] * tangent_eta[1],
                tangent_xi[2] * tangent_eta[0] - tangent_xi[0] * tangent_eta[2],
                tangent_xi[0] * tangent_eta[1] - tangent_xi[1] * tangent_eta[0],
            )
            norm_xi = math.sqrt(sum(value * value for value in tangent_xi))
            norm_eta = math.sqrt(sum(value * value for value in tangent_eta))
            jacobian = math.sqrt(sum(value * value for value in normal))
            denominator = norm_xi * norm_eta
            scaled = jacobian / denominator if denominator > 0.0 else 0.0
            if reference_normal is None:
                reference_normal = normal
            elif sum(reference_normal[i] * normal[i] for i in range(3)) < -1e-10 * max(
                math.sqrt(sum(value * value for value in reference_normal)) * jacobian,
                1e-300,
            ):
                folded = True
            min_jacobian = min(min_jacobian, jacobian)
            min_scaled = min(min_scaled, scaled)
    return min_jacobian, min_scaled, folded



def _quad9_surface_jacobian_metrics(points: list[tuple[float, float, float]]) -> tuple[float, float, bool]:
    """Sample the complete quadratic QUAD9 surface mapping at a 3x3 Gauss grid."""
    g = math.sqrt(3.0 / 5.0)
    natural_nodes = ((-1,-1),(1,-1),(1,1),(-1,1),(0,-1),(1,0),(0,1),(-1,0),(0,0))
    minimum = math.inf
    minimum_scaled = math.inf
    reference_normal = None
    folded = False
    for xi in (-g, 0.0, g):
        lx = (0.5*xi*(xi-1.0), 1.0-xi*xi, 0.5*xi*(xi+1.0))
        dx = (xi-0.5, -2.0*xi, xi+0.5)
        for eta in (-g, 0.0, g):
            ly = (0.5*eta*(eta-1.0), 1.0-eta*eta, 0.5*eta*(eta+1.0))
            dy = (eta-0.5, -2.0*eta, eta+0.5)
            tx = [0.0,0.0,0.0]
            ty = [0.0,0.0,0.0]
            for point, (nx, ny) in zip(points, natural_nodes):
                dxi = dx[nx+1] * ly[ny+1]
                deta = lx[nx+1] * dy[ny+1]
                for axis in range(3):
                    tx[axis] += point[axis] * dxi
                    ty[axis] += point[axis] * deta
            normal = (tx[1]*ty[2]-tx[2]*ty[1], tx[2]*ty[0]-tx[0]*ty[2], tx[0]*ty[1]-tx[1]*ty[0])
            nx = math.sqrt(sum(v*v for v in tx))
            ny = math.sqrt(sum(v*v for v in ty))
            jac = math.sqrt(sum(v*v for v in normal))
            scaled = jac/(nx*ny) if nx*ny > 0.0 else 0.0
            if reference_normal is None:
                reference_normal = normal
            elif sum(reference_normal[i]*normal[i] for i in range(3)) < -1e-10 * max(math.sqrt(sum(v*v for v in reference_normal))*jac, 1e-300):
                folded = True
            minimum = min(minimum, jac)
            minimum_scaled = min(minimum_scaled, scaled)
    return minimum, minimum_scaled, folded


def validate_gmsh_msh_file(
    file_path: str | Path,
    *,
    quality_thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Validate ASCII MSH2 structure and selected element quality metrics.

    Quality metrics cover TRI3, TRI6, QUAD4, QUAD8, TET4, TET10, TET20,
    HEX8, HEX20, HEX27, PRISM6, PRISM18, and PYRAMID5. TRI6 uses quadratic
    Lagrange surface interpolation sampled at a 7-point degree-5 Dunavant pattern. PRISM18 uses the quadratic
    triangle/line tensor-product basis sampled at degree-2 triangle points crossed
    with 3-point Gauss locations. HEX27 uses tensor-product quadratic Lagrange
    interpolation sampled at 3x3x3 Gauss points. QUAD4 and QUAD8 use sampled surface
    Jacobians and unsigned tangent metrics; QUAD8 uses a 3x3 grid. TET10 uses
    four degree-2 tetrahedral quadrature samples. TET20 uses cubic Lagrange
    shape functions sampled on a degree-4 barycentric lattice. HEX20 uses
    3x3x3 Gauss-Legendre sample points. PYRAMID5 uses four signed corner-tetra
    quality samples. Sampled positivity is not a full-domain proof. Other recognized
    element types remain connectivity-checked and are explicitly reported as
    not quality-assessed; sampled metrics are not full mesh certification.
    """
    thresholds = {"warn_below": 0.2, "reject_below": 0.1}
    if quality_thresholds is not None:
        if not isinstance(quality_thresholds, dict) or set(quality_thresholds) != set(thresholds):
            raise ValueError("quality_thresholds must contain exactly warn_below and reject_below")
        for key, value in quality_thresholds.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} must be a finite number")
            if not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
                raise ValueError(f"{key} must be between 0 and 1")
            thresholds[key] = float(value)
    if thresholds["reject_below"] >= thresholds["warn_below"]:
        raise ValueError("reject_below must be lower than warn_below")

    path = Path(file_path)
    try:
        if not path.is_file():
            raise OSError("not a regular file")
        raw_bytes = path.read_bytes()
        file_size = len(raw_bytes)
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        lines = raw_bytes.decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return _result(False, "gmsh_msh", [f"Unable to read ASCII Gmsh mesh: {type(exc).__name__}"])
    try:
        format_index = lines.index("$MeshFormat")
        format_parts = lines[format_index + 1].split()
        version = format_parts[0]
        file_type = int(format_parts[1])
    except (ValueError, IndexError):
        return _result(False, "gmsh_msh", ["Gmsh $MeshFormat header is missing or invalid"])
    if not version.startswith("2."):
        return _result(False, "gmsh_msh", ["Only ASCII Gmsh MSH 2.x is currently validated; export as MSH2"])
    if file_type != 0:
        return _result(False, "gmsh_msh", ["Binary Gmsh meshes are not supported by this validator"])

    issues: list[str] = []
    warnings: list[str] = []
    nodes: dict[int, tuple[float, float, float]] = {}
    elements: list[tuple[int, int, list[int]]] = []
    element_ids: set[int] = set()
    try:
        node_marker = lines.index("$Nodes")
        expected_node_count = int(lines[node_marker + 1])
        if expected_node_count < 0:
            raise ValueError("negative node count")
        node_rows = lines[node_marker + 2:node_marker + 2 + expected_node_count]
        if len(node_rows) != expected_node_count:
            raise ValueError("node section is shorter than its declared count")
        for raw in node_rows:
            parts = raw.split()
            if len(parts) != 4:
                raise ValueError("invalid node row")
            node_id = int(parts[0])
            coords = tuple(float(value) for value in parts[1:4])
            if node_id <= 0 or node_id in nodes:
                raise ValueError(f"invalid or duplicate node ID {node_id}")
            if any(not math.isfinite(value) for value in coords):
                raise ValueError("non-finite node coordinate")
            nodes[node_id] = coords
        element_marker = lines.index("$Elements")
        expected_element_count = int(lines[element_marker + 1])
        if expected_element_count < 0:
            raise ValueError("negative element count")
        element_rows = lines[element_marker + 2:element_marker + 2 + expected_element_count]
        if len(element_rows) != expected_element_count:
            raise ValueError("element section is shorter than its declared count")
        element_node_counts = {
            1: 2, 2: 3, 3: 4, 4: 4, 5: 8, 6: 6, 7: 5, 8: 3,
            9: 6, 10: 9, 11: 10, 12: 27, 29: 20, 13: 18, 14: 14, 15: 1,
            16: 8, 17: 20, 18: 15, 19: 13,
        }
        for raw in element_rows:
            parts = [int(value) for value in raw.split()]
            if len(parts) < 3:
                raise ValueError("invalid element row")
            element_id, element_type, tag_count = parts[:3]
            if element_id <= 0 or element_id in element_ids:
                raise ValueError(f"invalid or duplicate element ID {element_id}")
            if tag_count < 0 or len(parts) < 3 + tag_count:
                raise ValueError(f"element {element_id} has an invalid tag count")
            node_ids = parts[3 + tag_count:]
            expected_count = element_node_counts.get(element_type)
            if expected_count is None:
                raise ValueError(f"unsupported Gmsh element type {element_type}")
            if len(node_ids) != expected_count:
                raise ValueError(f"element {element_id} has an invalid node count")
            if len(set(node_ids)) != len(node_ids):
                raise ValueError(f"element {element_id} connectivity contains duplicate node IDs")
            element_ids.add(element_id)
            elements.append((element_id, element_type, node_ids))
    except (ValueError, IndexError) as exc:
        return _result(False, "gmsh_msh", [f"Invalid MSH2 node/element section: {exc}"])

    if not nodes:
        issues.append("Gmsh mesh contains no nodes")
    if not elements:
        issues.append("Gmsh mesh contains no elements")
    missing = sorted({
        node_id for _, _, refs in elements for node_id in refs if node_id not in nodes
    })
    if missing:
        issues.append(f"Gmsh elements reference missing nodes: {missing[:20]}")
    if "$EndNodes" not in lines or "$EndElements" not in lines:
        issues.append("Gmsh node/element end markers are missing")

    element_type_counts: dict[int, int] = {}
    dimension_counts = {"0d": 0, "1d": 0, "2d": 0, "3d": 0}
    dimensions = {
        1: "1d", 8: "1d",
        2: "2d", 3: "2d", 9: "2d", 10: "2d", 16: "2d",
        4: "3d", 5: "3d", 6: "3d", 7: "3d", 11: "3d", 29: "3d",
        12: "3d", 13: "3d", 14: "3d", 17: "3d", 18: "3d", 19: "3d",
        15: "0d",
    }
    for _, element_type, _ in elements:
        element_type_counts[element_type] = element_type_counts.get(element_type, 0) + 1
        dimension_counts[dimensions[element_type]] += 1

    tetra_qualities: list[float] = []
    triangle_qualities: list[float] = []
    tri6_min_jacobians: list[float] = []
    tri6_scaled_jacobians: list[float] = []
    tri6_edge_lengths: list[float] = []
    folded_tri6_count = 0
    degenerate_tri6_count = 0
    quad4_scaled_jacobians: list[float] = []
    quad4_min_jacobians: list[float] = []
    quad4_edge_lengths: list[float] = []
    folded_quad4_count = 0
    degenerate_quad4_count = 0
    quad8_scaled_jacobians: list[float] = []
    quad8_min_jacobians: list[float] = []
    quad8_edge_lengths: list[float] = []
    folded_quad8_count = 0
    degenerate_quad8_count = 0
    quad9_scaled_jacobians: list[float] = []
    quad9_min_jacobians: list[float] = []
    quad9_edge_lengths: list[float] = []
    folded_quad9_count = 0
    degenerate_quad9_count = 0
    hex8_scaled_jacobians: list[float] = []
    hex8_min_jacobians: list[float] = []
    hex8_edge_lengths: list[float] = []
    hex20_scaled_jacobians: list[float] = []
    hex27_scaled_jacobians: list[float] = []
    hex27_min_jacobians: list[float] = []
    hex27_edge_lengths: list[float] = []
    inverted_hex27_count = 0
    degenerate_hex27_count = 0
    hex20_min_jacobians: list[float] = []
    hex20_edge_lengths: list[float] = []
    tet10_scaled_jacobians: list[float] = []
    tet10_min_jacobians: list[float] = []
    tet10_edge_lengths: list[float] = []
    inverted_tet10_count = 0
    degenerate_tet10_count = 0
    tet20_scaled_jacobians: list[float] = []
    tet20_min_jacobians: list[float] = []
    tet20_edge_lengths: list[float] = []
    inverted_tet20_count = 0
    degenerate_tet20_count = 0
    inverted_hex20_count = 0
    degenerate_hex20_count = 0
    prism6_scaled_jacobians: list[float] = []
    prism18_scaled_jacobians: list[float] = []
    prism18_min_jacobians: list[float] = []
    prism18_edge_lengths: list[float] = []
    prism6_min_jacobians: list[float] = []
    prism6_edge_lengths: list[float] = []
    pyramid5_scaled_jacobians: list[float] = []
    pyramid5_min_jacobians: list[float] = []
    pyramid5_edge_lengths: list[float] = []
    inverted_pyramid5_count = 0
    degenerate_pyramid5_count = 0
    inverted_prism6_count = 0
    degenerate_prism6_count = 0
    inverted_prism18_count = 0
    degenerate_prism18_count = 0
    inverted_hex8_count = 0
    degenerate_hex8_count = 0
    inverted_tetra_count = 0
    degenerate_tetra_count = 0
    degenerate_triangle_count = 0
    tetra_edge_lengths: list[float] = []
    triangle_edge_lengths: list[float] = []
    for element_id, element_type, node_ids in elements:
        if any(node_id not in nodes for node_id in node_ids):
            continue
        points = [nodes[node_id] for node_id in node_ids]
        if element_type == 9:
            min_jacobian, min_scaled_jacobian, folded = _tri6_surface_jacobian_metrics(points)
            edge_pairs = ((0, 3), (3, 1), (1, 4), (4, 2), (2, 5), (5, 0))
            edge_lengths = [
                math.sqrt(sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3)))
                for i, j in edge_pairs
            ]
            max_edge = max(edge_lengths, default=0.0)
            tri6_min_jacobians.append(min_jacobian)
            tri6_scaled_jacobians.append(min_scaled_jacobian)
            tri6_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**2 * 1e-12:
                degenerate_tri6_count += 1
                issues.append(f"TRI6 element {element_id} has a zero or near-zero sampled surface Jacobian")
            elif folded:
                folded_tri6_count += 1
                issues.append(f"TRI6 element {element_id} has a folded sampled surface mapping (normal reversal)")
            continue
        if element_type == 10:
            min_jacobian, min_scaled_jacobian, folded = _quad9_surface_jacobian_metrics(points)
            edge_pairs = ((0,4),(4,1),(1,5),(5,2),(2,6),(6,3),(3,7),(7,0))
            edge_lengths = [math.sqrt(sum((points[i][axis]-points[j][axis])**2 for axis in range(3))) for i,j in edge_pairs]
            max_edge = max(edge_lengths, default=0.0)
            quad9_min_jacobians.append(min_jacobian)
            quad9_scaled_jacobians.append(min_scaled_jacobian)
            quad9_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**2 * 1e-12:
                degenerate_quad9_count += 1
                issues.append(f"QUAD9 element {element_id} has a zero or near-zero sampled surface Jacobian")
            elif folded:
                folded_quad9_count += 1
                issues.append(f"QUAD9 element {element_id} has a folded sampled surface mapping (normal reversal)")
            continue
        if element_type == 16:
            min_jacobian, min_scaled_jacobian, folded = _quad8_surface_jacobian_metrics(points)
            edge_pairs = ((0, 4), (4, 1), (1, 5), (5, 2), (2, 6), (6, 3), (3, 7), (7, 0))
            edge_lengths = [
                math.sqrt(sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3)))
                for i, j in edge_pairs
            ]
            max_edge = max(edge_lengths, default=0.0)
            quad8_min_jacobians.append(min_jacobian)
            quad8_scaled_jacobians.append(min_scaled_jacobian)
            quad8_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**2 * 1e-12:
                degenerate_quad8_count += 1
                issues.append(f"QUAD8 element {element_id} has a zero or near-zero sampled surface Jacobian")
            elif folded:
                folded_quad8_count += 1
                issues.append(f"QUAD8 element {element_id} has a folded sampled surface mapping (normal reversal)")
            continue
        if element_type == 3:
            min_jacobian, min_scaled_jacobian, folded = _quad4_surface_jacobian_metrics(points)
            edge_pairs = ((0, 1), (1, 2), (2, 3), (3, 0))
            edge_lengths = [
                math.sqrt(sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3)))
                for i, j in edge_pairs
            ]
            max_edge = max(edge_lengths, default=0.0)
            quad4_min_jacobians.append(min_jacobian)
            quad4_scaled_jacobians.append(min_scaled_jacobian)
            quad4_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**2 * 1e-12:
                degenerate_quad4_count += 1
                issues.append(f"QUAD4 element {element_id} has a zero or near-zero surface Jacobian")
            elif folded:
                folded_quad4_count += 1
                issues.append(f"QUAD4 element {element_id} has a folded surface mapping (normal reversal)")
            continue
        if element_type == 2:
            quality, area, longest_edge = _triangle_mean_ratio(points)
            if longest_edge <= 0.0 or area <= (longest_edge ** 2) * 1e-12:
                degenerate_triangle_count += 1
                issues.append(f"TRI3 element {element_id} is degenerate or has near-zero area")
                continue
            triangle_qualities.append(quality)
            triangle_edge_lengths.extend(
                math.sqrt(sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3)))
                for i, j in ((0, 1), (1, 2), (2, 0))
            )
            continue
        if element_type == 7:
            min_jacobian, min_scaled_jacobian = _pyramid5_corner_tetra_metrics(points)
            edge_pairs = ((0,1),(1,2),(2,3),(3,0),(0,4),(1,4),(2,4),(3,4))
            edge_lengths = [
                math.sqrt(sum((points[i][axis]-points[j][axis])**2 for axis in range(3)))
                for i, j in edge_pairs
            ]
            max_edge = max(edge_lengths, default=0.0)
            pyramid5_min_jacobians.append(min_jacobian)
            pyramid5_scaled_jacobians.append(min_scaled_jacobian)
            pyramid5_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**3 * 1e-12:
                if min_jacobian < -max_edge**3 * 1e-12:
                    inverted_pyramid5_count += 1
                    issues.append(f"PYRAMID5 element {element_id} has a negative corner-tetra determinant")
                else:
                    degenerate_pyramid5_count += 1
                    issues.append(f"PYRAMID5 element {element_id} has a zero or near-zero corner-tetra determinant")
                continue
            continue
        if element_type == 13:
            min_jacobian, min_scaled_jacobian = _prism18_jacobian_metrics(points)
            edge_pairs=((0,6),(6,1),(1,7),(7,2),(2,8),(8,0),
                        (3,9),(9,4),(4,10),(10,5),(5,11),(11,3),
                        (0,12),(12,3),(1,13),(13,4),(2,14),(14,5))
            edge_lengths=[math.sqrt(sum((points[i][a]-points[j][a])**2 for a in range(3))) for i,j in edge_pairs]
            max_edge=max(edge_lengths,default=0.0)
            prism18_min_jacobians.append(min_jacobian)
            prism18_scaled_jacobians.append(min_scaled_jacobian)
            prism18_edge_lengths.extend(edge_lengths)
            if max_edge<=0.0 or min_jacobian<=max_edge**3*1e-12:
                if min_jacobian < -max_edge**3*1e-12:
                    inverted_prism18_count+=1
                    issues.append(f"PRISM18 element {element_id} has a negative sampled Jacobian determinant")
                else:
                    degenerate_prism18_count+=1
                    issues.append(f"PRISM18 element {element_id} has a zero or near-zero sampled Jacobian determinant")
            continue
        if element_type == 6:
            min_jacobian, min_scaled_jacobian = _prism6_jacobian_metrics(points)
            edge_pairs = ((0,1),(1,2),(2,0),(3,4),(4,5),(5,3),(0,3),(1,4),(2,5))
            edge_lengths = [
                math.sqrt(sum((points[i][axis]-points[j][axis])**2 for axis in range(3)))
                for i, j in edge_pairs
            ]
            max_edge = max(edge_lengths, default=0.0)
            prism6_min_jacobians.append(min_jacobian)
            prism6_scaled_jacobians.append(min_scaled_jacobian)
            prism6_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**3 * 1e-12:
                if min_jacobian < -max_edge**3 * 1e-12:
                    inverted_prism6_count += 1
                    issues.append(f"PRISM6 element {element_id} has a negative Jacobian determinant")
                else:
                    degenerate_prism6_count += 1
                    issues.append(f"PRISM6 element {element_id} has a zero or near-zero Jacobian determinant")
                continue
            continue
        if element_type == 11:
            min_jacobian, min_scaled_jacobian = _tet10_jacobian_metrics(points)
            edge_pairs = (
                (0, 4), (4, 1), (1, 5), (5, 2), (2, 6), (6, 0),
                (0, 7), (7, 3), (2, 8), (8, 3), (1, 9), (9, 3),
            )
            edge_lengths = [
                math.sqrt(sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3)))
                for i, j in edge_pairs
            ]
            max_edge = max(edge_lengths, default=0.0)
            tet10_min_jacobians.append(min_jacobian)
            tet10_scaled_jacobians.append(min_scaled_jacobian)
            tet10_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**3 * 1e-12:
                if min_jacobian < -max_edge**3 * 1e-12:
                    inverted_tet10_count += 1
                    issues.append(f"TET10 element {element_id} has a negative sampled Jacobian determinant")
                else:
                    degenerate_tet10_count += 1
                    issues.append(f"TET10 element {element_id} has a zero or near-zero sampled Jacobian determinant")
            continue

        if element_type == 29:
            min_jacobian, min_scaled_jacobian = _tet20_jacobian_metrics(points)
            edge_specs = ((0,1),(1,2),(2,0),(3,0),(3,2),(3,1))
            edge_pairs = []
            for first, second in edge_specs:
                edge_pairs.extend(((first, 4 + 2 * edge_specs.index((first, second))),
                                   (4 + 2 * edge_specs.index((first, second)), 5 + 2 * edge_specs.index((first, second))),
                                   (5 + 2 * edge_specs.index((first, second)), second)))
            edge_lengths = [
                math.sqrt(sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3)))
                for i, j in edge_pairs
            ]
            max_edge = max(edge_lengths, default=0.0)
            tet20_min_jacobians.append(min_jacobian)
            tet20_scaled_jacobians.append(min_scaled_jacobian)
            tet20_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**3 * 1e-12:
                if min_jacobian < -max_edge**3 * 1e-12:
                    inverted_tet20_count += 1
                    issues.append(f"TET20 element {element_id} has a negative sampled Jacobian determinant")
                else:
                    degenerate_tet20_count += 1
                    issues.append(f"TET20 element {element_id} has a zero or near-zero sampled Jacobian determinant")
            continue

        if element_type == 12:
            min_jacobian,min_scaled_jacobian=_hex27_jacobian_metrics(points)
            edge_pairs=((0,8),(8,1),(1,9),(9,2),(2,10),(10,3),(3,11),(11,0),
                        (4,12),(12,5),(5,13),(13,6),(6,14),(14,7),(7,15),(15,4),
                        (0,16),(16,4),(1,17),(17,5),(2,18),(18,6),(3,19),(19,7))
            edge_lengths=[math.sqrt(sum((points[i][a]-points[j][a])**2 for a in range(3))) for i,j in edge_pairs]
            max_edge=max(edge_lengths,default=0.0)
            hex27_min_jacobians.append(min_jacobian)
            hex27_scaled_jacobians.append(min_scaled_jacobian)
            hex27_edge_lengths.extend(edge_lengths)
            if max_edge<=0.0 or min_jacobian<=max_edge**3*1e-12:
                if min_jacobian < -max_edge**3*1e-12:
                    inverted_hex27_count+=1
                    issues.append(f"HEX27 element {element_id} has a negative sampled Jacobian determinant")
                else:
                    degenerate_hex27_count+=1
                    issues.append(f"HEX27 element {element_id} has a zero or near-zero sampled Jacobian determinant")
            continue
        if element_type == 17:
            min_jacobian, min_scaled_jacobian = _hex20_jacobian_metrics(points)
            edge_pairs = (
                (0, 8), (8, 1), (1, 9), (9, 2), (2, 10), (10, 3), (3, 11), (11, 0),
                (4, 12), (12, 5), (5, 13), (13, 6), (6, 14), (14, 7), (7, 15), (15, 4),
                (0, 16), (16, 4), (1, 17), (17, 5), (2, 18), (18, 6), (3, 19), (19, 7),
            )
            edge_lengths = [
                math.sqrt(sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3)))
                for i, j in edge_pairs
            ]
            max_edge = max(edge_lengths, default=0.0)
            hex20_min_jacobians.append(min_jacobian)
            hex20_scaled_jacobians.append(min_scaled_jacobian)
            hex20_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**3 * 1e-12:
                if min_jacobian < -max_edge**3 * 1e-12:
                    inverted_hex20_count += 1
                    issues.append(f"HEX20 element {element_id} has a negative sampled Jacobian determinant")
                else:
                    degenerate_hex20_count += 1
                    issues.append(f"HEX20 element {element_id} has a zero or near-zero sampled Jacobian determinant")
                continue
            continue
        if element_type == 5:
            min_jacobian, min_scaled_jacobian = _hex8_jacobian_metrics(points)
            edge_pairs = ((0,1),(1,2),(2,3),(3,0),(4,5),(5,6),(6,7),(7,4),(0,4),(1,5),(2,6),(3,7))
            edge_lengths = [math.sqrt(sum((points[i][axis]-points[j][axis])**2 for axis in range(3))) for i,j in edge_pairs]
            max_edge = max(edge_lengths, default=0.0)
            hex8_min_jacobians.append(min_jacobian)
            hex8_scaled_jacobians.append(min_scaled_jacobian)
            hex8_edge_lengths.extend(edge_lengths)
            if max_edge <= 0.0 or min_jacobian <= max_edge**3 * 1e-12:
                if min_jacobian < -max_edge**3 * 1e-12:
                    inverted_hex8_count += 1
                    issues.append(f"HEX8 element {element_id} has a negative Jacobian determinant")
                else:
                    degenerate_hex8_count += 1
                    issues.append(f"HEX8 element {element_id} has a zero or near-zero Jacobian determinant")
                continue
            continue
        if element_type != 4:
            continue
        edge_lengths_sq = [
            sum((points[i][axis] - points[j][axis]) ** 2 for axis in range(3))
            for i, j in ((0, 1), (0, 2), (0, 3), (1, 2), (1, 3), (2, 3))
        ]
        max_edge_sq = max(edge_lengths_sq, default=0.0)
        volume = _tetra_signed_volume(points)
        if max_edge_sq <= 0.0 or abs(volume) <= (max_edge_sq ** 1.5) * 1e-12:
            degenerate_tetra_count += 1
            issues.append(f"TET4 element {element_id} is degenerate or has near-zero volume")
            continue
        if volume < 0.0:
            inverted_tetra_count += 1
            issues.append(f"TET4 element {element_id} has inverted node orientation")
            continue
        tetra_qualities.append(_tetra_mean_ratio(points, volume))
        tetra_edge_lengths.extend(math.sqrt(value) for value in edge_lengths_sq)

    if not tetra_qualities and not triangle_qualities and not tri6_scaled_jacobians and not quad4_scaled_jacobians and not quad8_scaled_jacobians and not quad9_scaled_jacobians and not hex8_scaled_jacobians and not hex20_scaled_jacobians and not hex27_scaled_jacobians and not prism6_scaled_jacobians and not prism18_scaled_jacobians and not pyramid5_scaled_jacobians and not tet10_scaled_jacobians and not tet20_scaled_jacobians and elements:
        warnings.append("No supported TRI3/TRI6/QUAD4/QUAD8/QUAD9/TET4/TET10/TET20/HEX8/HEX20/HEX27/PRISM6/PRISM18/PYRAMID5 quality metrics were computed; elements were connectivity-checked only")
    unsupported_3d_types = sorted(
        element_type for element_type, count in element_type_counts.items()
        if count and dimensions[element_type] in {"2d", "3d"} and element_type not in {2, 3, 9, 10, 4, 5, 6, 7, 11, 12, 13, 16, 17, 29}
    )
    if unsupported_3d_types:
        warnings.append(
            "Quality metrics cover TRI3/TRI6/QUAD4/QUAD8/QUAD9/TET4/TET10/TET20/HEX8/HEX20/HEX27/PRISM6/PRISM18/PYRAMID5 only; other surface/volume element types were not quality-assessed"
        )
    quad8_below_warn = sum(value < thresholds["warn_below"] for value in quad8_scaled_jacobians)
    quad8_below_reject = sum(value < thresholds["reject_below"] for value in quad8_scaled_jacobians)
    quad9_below_warn = sum(value < thresholds["warn_below"] for value in quad9_scaled_jacobians)
    quad9_below_reject = sum(value < thresholds["reject_below"] for value in quad9_scaled_jacobians)
    quad4_below_warn = sum(value < thresholds["warn_below"] for value in quad4_scaled_jacobians)
    quad4_below_reject = sum(value < thresholds["reject_below"] for value in quad4_scaled_jacobians)
    below_warn = sum(value < thresholds["warn_below"] for value in tetra_qualities)
    below_reject = sum(value < thresholds["reject_below"] for value in tetra_qualities)
    triangle_below_warn = sum(value < thresholds["warn_below"] for value in triangle_qualities)
    tri6_below_warn = sum(value < thresholds["warn_below"] for value in tri6_scaled_jacobians)
    tri6_below_reject = sum(value < thresholds["reject_below"] for value in tri6_scaled_jacobians)
    triangle_below_reject = sum(value < thresholds["reject_below"] for value in triangle_qualities)
    hex8_below_warn = sum(value < thresholds["warn_below"] for value in hex8_scaled_jacobians)
    hex8_below_reject = sum(value < thresholds["reject_below"] for value in hex8_scaled_jacobians)
    hex20_below_warn = sum(value < thresholds["warn_below"] for value in hex20_scaled_jacobians)
    hex20_below_reject = sum(value < thresholds["reject_below"] for value in hex20_scaled_jacobians)
    hex27_below_warn = sum(value < thresholds["warn_below"] for value in hex27_scaled_jacobians)
    hex27_below_reject = sum(value < thresholds["reject_below"] for value in hex27_scaled_jacobians)
    tet10_below_warn = sum(value < thresholds["warn_below"] for value in tet10_scaled_jacobians)
    tet10_below_reject = sum(value < thresholds["reject_below"] for value in tet10_scaled_jacobians)
    tet20_below_warn = sum(value < thresholds["warn_below"] for value in tet20_scaled_jacobians)
    tet20_below_reject = sum(value < thresholds["reject_below"] for value in tet20_scaled_jacobians)
    prism6_below_warn = sum(value < thresholds["warn_below"] for value in prism6_scaled_jacobians)
    prism6_below_reject = sum(value < thresholds["reject_below"] for value in prism6_scaled_jacobians)
    prism18_below_warn = sum(value < thresholds["warn_below"] for value in prism18_scaled_jacobians)
    prism18_below_reject = sum(value < thresholds["reject_below"] for value in prism18_scaled_jacobians)
    pyramid5_below_warn = sum(value < thresholds["warn_below"] for value in pyramid5_scaled_jacobians)
    pyramid5_below_reject = sum(value < thresholds["reject_below"] for value in pyramid5_scaled_jacobians)
    if below_reject or triangle_below_reject or tri6_below_reject or quad4_below_reject or quad8_below_reject or quad9_below_reject or hex8_below_reject or hex20_below_reject or hex27_below_reject or tet10_below_reject or tet20_below_reject or prism6_below_reject or prism18_below_reject or pyramid5_below_reject:
        issues.append(f"{below_reject + triangle_below_reject + tri6_below_reject + quad4_below_reject + quad8_below_reject + quad9_below_reject + hex8_below_reject + hex20_below_reject + hex27_below_reject + tet10_below_reject + tet20_below_reject + prism6_below_reject + prism18_below_reject + pyramid5_below_reject} TRI3/TRI6/QUAD4/QUAD8/QUAD9/TET4/TET10/TET20/HEX8/HEX20/HEX27/PRISM6/PRISM18/PYRAMID5 element(s) are below the reject quality threshold {thresholds['reject_below']}")
    elif below_warn or triangle_below_warn or tri6_below_warn or quad4_below_warn or quad8_below_warn or quad9_below_warn or hex8_below_warn or hex20_below_warn or hex27_below_warn or tet10_below_warn or tet20_below_warn or prism6_below_warn or prism18_below_warn or pyramid5_below_warn:
        warnings.append(f"{below_warn + triangle_below_warn + tri6_below_warn + quad4_below_warn + quad8_below_warn + quad9_below_warn + hex8_below_warn + hex20_below_warn + hex27_below_warn + tet10_below_warn + tet20_below_warn + prism6_below_warn + prism18_below_warn + pyramid5_below_warn} TRI3/QUAD4/QUAD8/QUAD9/TET4/TET10/TET20/HEX8/HEX20/HEX27/PRISM6/PRISM18/PYRAMID5 element(s) are below the warning quality threshold {thresholds['warn_below']}")

    # Surface topology uses complete edge identity, including midside nodes for
    # quadratic elements. Mixed supported surface element types can share edges.
    used_node_ids = {node_id for _, _, refs in elements for node_id in refs}
    orphan_node_ids = sorted(set(nodes) - used_node_ids)
    if orphan_node_ids:
        warnings.append(f"Mesh contains {len(orphan_node_ids)} orphan node(s) not referenced by any element")

    seen_connectivity: set[tuple[int, tuple[int, ...]]] = set()
    duplicate_element_ids: list[int] = []
    for element_id, element_type, node_ids in elements:
        key = (element_type, tuple(sorted(node_ids)))
        if key in seen_connectivity:
            duplicate_element_ids.append(element_id)
        else:
            seen_connectivity.add(key)
    if duplicate_element_ids:
        issues.append(f"Mesh contains {len(duplicate_element_ids)} duplicate element(s)")

    def _incidence_and_components(
        records: list[tuple[int, list[int]]],
        entity_builder: Any,
    ) -> tuple[int, int, int]:
        incidence: dict[tuple[int, ...], list[int]] = {}
        for element_id, node_ids in records:
            for entity in entity_builder(node_ids):
                incidence.setdefault(tuple(sorted(entity)), []).append(element_id)
        adjacency: dict[int, set[int]] = {element_id: set() for element_id, _ in records}
        for owners in incidence.values():
            if len(owners) > 1:
                for owner in owners:
                    adjacency[owner].update(other for other in owners if other != owner)
        remaining = set(adjacency)
        components = 0
        while remaining:
            components += 1
            stack = [remaining.pop()]
            while stack:
                current = stack.pop()
                neighbours = adjacency[current] & remaining
                remaining.difference_update(neighbours)
                stack.extend(neighbours)
        boundary_count = sum(len(owners) == 1 for owners in incidence.values())
        nonmanifold_count = sum(len(owners) > 2 for owners in incidence.values())
        return boundary_count, nonmanifold_count, components

    tri3_records = [
        (element_id, node_ids) for element_id, element_type, node_ids in elements
        if element_type == 2 and all(node_id in nodes for node_id in node_ids)
    ]
    surface_records = [
        (element_id, [element_type, *node_ids])
        for element_id, element_type, node_ids in elements
        if element_type in {2, 9, 3, 16, 10} and all(node_id in nodes for node_id in node_ids)
    ]
    tetra_records = [
        (element_id, [element_type, *node_ids])
        for element_id, element_type, node_ids in elements
        if element_type in {4, 11, 29} and all(node_id in nodes for node_id in node_ids)
    ]
    hex_records = [
        (element_id, [element_type, *node_ids])
        for element_id, element_type, node_ids in elements
        if element_type in {5, 17, 12} and all(node_id in nodes for node_id in node_ids)
    ]
    prism_records = [
        (element_id, [element_type, *node_ids])
        for element_id, element_type, node_ids in elements
        if element_type in {6, 13} and all(node_id in nodes for node_id in node_ids)
    ]
    pyramid_records = [
        (element_id, [element_type, *node_ids])
        for element_id, element_type, node_ids in elements
        if element_type == 7 and all(node_id in nodes for node_id in node_ids)
    ]

    def _surface_edges(payload: list[int]) -> tuple[tuple[int, ...], ...]:
        element_type, *ids = payload
        if element_type == 2:  # TRI3
            return ((ids[0], ids[1]), (ids[1], ids[2]), (ids[2], ids[0]))
        if element_type == 9:  # TRI6: corner nodes followed by edge midsides
            return ((ids[0], ids[1], ids[3]), (ids[1], ids[2], ids[4]), (ids[2], ids[0], ids[5]))
        if element_type == 3:  # QUAD4
            return ((ids[0], ids[1]), (ids[1], ids[2]), (ids[2], ids[3]), (ids[3], ids[0]))
        if element_type in {16, 10}:  # QUAD8 / QUAD9, same edge-node ordering
            return (
                (ids[0], ids[1], ids[4]), (ids[1], ids[2], ids[5]),
                (ids[2], ids[3], ids[6]), (ids[3], ids[0], ids[7]),
            )
        return ()

    surface_boundary_edges, surface_nonmanifold_edges, surface_components = _incidence_and_components(
        surface_records, _surface_edges,
    )
    tri3_boundary_edges, tri3_nonmanifold_edges, tri3_components = _incidence_and_components(
        tri3_records,
        lambda ids: ((ids[0], ids[1]), (ids[1], ids[2]), (ids[2], ids[0])),
    )
    def _tetra_faces(payload: list[int]) -> tuple[tuple[int, ...], ...]:
        element_type, *ids = payload
        # Gmsh tetrahedron corner-face and edge ordering (0-based).
        faces = ((0, 2, 1), (0, 1, 3), (0, 3, 2), (3, 1, 2))
        edges = ((0, 1), (1, 2), (2, 0), (3, 0), (3, 2), (3, 1))
        edge_node_count = 1 if element_type == 11 else (2 if element_type == 29 else 0)
        face_entities = []
        for face_index, corners in enumerate(faces):
            face_set = set(corners)
            face_nodes = [ids[index] for index in corners]
            if edge_node_count:
                for edge_index, (first, second) in enumerate(edges):
                    if first in face_set and second in face_set:
                        start = 4 + edge_index * edge_node_count
                        face_nodes.extend(ids[start:start + edge_node_count])
            if element_type == 29:
                # Gmsh type 29 stores one cubic triangular face node after
                # the 12 edge nodes, in the same recursive face ordering.
                face_nodes.append(ids[16 + face_index])
            face_entities.append(tuple(face_nodes))
        return tuple(face_entities)

    tetra_boundary_faces, tetra_nonmanifold_faces, tetra_components = _incidence_and_components(
        tetra_records, _tetra_faces,
    )
    def _hex_faces(payload: list[int]) -> tuple[tuple[int, ...], ...]:
        element_type, *ids = payload
        # Gmsh HEX corner, edge, and face-node ordering (0-based).
        faces = (
            (0, 1, 2, 3), (4, 5, 6, 7),
            (0, 1, 5, 4), (1, 2, 6, 5),
            (2, 3, 7, 6), (0, 3, 7, 4),
        )
        edges = (
            (0, 1), (1, 2), (2, 3), (3, 0),
            (4, 5), (5, 6), (6, 7), (7, 4),
            (0, 4), (1, 5), (2, 6), (3, 7),
        )
        has_edge_nodes = element_type in {17, 12}
        face_entities = []
        for face_index, corners in enumerate(faces):
            face_set = set(corners)
            face_nodes = [ids[index] for index in corners]
            if has_edge_nodes:
                for edge_index, (first, second) in enumerate(edges):
                    if first in face_set and second in face_set:
                        face_nodes.append(ids[8 + edge_index])
            if element_type == 12:
                # Gmsh HEX27 stores six face centres after the 12 edge nodes.
                face_nodes.append(ids[20 + face_index])
            face_entities.append(tuple(face_nodes))
        return tuple(face_entities)

    hex_boundary_faces, hex_nonmanifold_faces, hex_components = _incidence_and_components(
        hex_records, _hex_faces,
    )
    if surface_nonmanifold_edges:
        issues.append(f"Supported surface mesh has {surface_nonmanifold_edges} non-manifold edge(s) shared by more than two elements")
    if tetra_nonmanifold_faces:
        issues.append(f"Supported TET4/TET10/TET20 volume mesh has {tetra_nonmanifold_faces} non-manifold face(s) shared by more than two tetrahedra")
    def _prism_faces(payload: list[int]) -> tuple[tuple[int, ...], ...]:
        element_type, *ids = payload
        # Gmsh PRISM6/PRISM18 corner and edge ordering (0-based).
        faces = (
            (0, 2, 1), (3, 4, 5),
            (0, 1, 4, 3), (1, 2, 5, 4), (2, 0, 3, 5),
        )
        edges = (
            (0, 1), (1, 2), (2, 0),
            (3, 4), (4, 5), (5, 3),
            (0, 3), (1, 4), (2, 5),
        )
        face_entities = []
        for face_index, corners in enumerate(faces):
            face_set = set(corners)
            face_nodes = [ids[index] for index in corners]
            if element_type == 13:
                for edge_index, (first, second) in enumerate(edges):
                    if first in face_set and second in face_set:
                        face_nodes.append(ids[6 + edge_index])
                # PRISM18 has centres on its three quadrilateral side faces.
                if face_index >= 2:
                    face_nodes.append(ids[15 + face_index - 2])
            face_entities.append(tuple(face_nodes))
        return tuple(face_entities)

    prism_boundary_faces, prism_nonmanifold_faces, prism_components = _incidence_and_components(
        prism_records, _prism_faces,
    )
    if hex_nonmanifold_faces:
        issues.append(f"Supported HEX8/HEX20/HEX27 volume mesh has {hex_nonmanifold_faces} non-manifold face(s) shared by more than two hexahedra")
    if prism_nonmanifold_faces:
        issues.append(f"Supported PRISM6/PRISM18 volume mesh has {prism_nonmanifold_faces} non-manifold face(s) shared by more than two prisms")

    def _pyramid_faces(payload: list[int]) -> tuple[tuple[int, ...], ...]:
        element_type, *ids = payload
        if element_type == 7:
            # Gmsh PYRAMID5: quadrilateral base followed by four triangular sides.
            return (
                (ids[0], ids[1], ids[2], ids[3]),
                (ids[0], ids[1], ids[4]),
                (ids[1], ids[2], ids[4]),
                (ids[2], ids[3], ids[4]),
                (ids[3], ids[0], ids[4]),
            )
        return ()

    pyramid_boundary_faces, pyramid_nonmanifold_faces, pyramid_components = _incidence_and_components(
        pyramid_records, _pyramid_faces,
    )

    # Unified volume topology intentionally combines element families. A shared
    # face is matched by its complete node identity, including high-order nodes.
    volume_records = tetra_records + hex_records + prism_records + pyramid_records

    def _volume_faces(payload: list[int]) -> tuple[tuple[int, ...], ...]:
        element_type = payload[0]
        if element_type in {4, 11, 29}:
            return _tetra_faces(payload)
        if element_type in {5, 17, 12}:
            return _hex_faces(payload)
        if element_type in {6, 13}:
            return _prism_faces(payload)
        if element_type == 7:
            return _pyramid_faces(payload)
        return ()

    mixed_volume_boundary_faces, mixed_volume_nonmanifold_faces, mixed_volume_components = (
        _incidence_and_components(volume_records, _volume_faces)
    )

    # Compare high-order node ownership on a face independently of the sorted
    # face-node key. This catches a shared node set whose midside nodes have
    # been assigned to different geometric edges, without assuming straight
    # edges or midpoint coordinates (curved elements remain valid).
    def _volume_face_associations(payload: list[int]) -> list[tuple[tuple[int, ...], tuple[Any, ...], tuple[int, ...]]]:
        element_type, *ids = payload
        if element_type in {4, 11, 29}:
            faces = ((0, 2, 1), (0, 1, 3), (0, 3, 2), (3, 1, 2))
            edges = ((0, 1), (1, 2), (2, 0), (3, 0), (3, 2), (3, 1))
            edge_count = 1 if element_type == 11 else (2 if element_type == 29 else 0)
            edge_start = 4
            face_centres = element_type == 29
        elif element_type in {5, 17, 12}:
            faces = ((0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4),
                     (1, 2, 6, 5), (2, 3, 7, 6), (0, 3, 7, 4))
            edges = ((0, 1), (1, 2), (2, 3), (3, 0), (4, 5), (5, 6),
                     (6, 7), (7, 4), (0, 4), (1, 5), (2, 6), (3, 7))
            edge_count = 1 if element_type in {17, 12} else 0
            edge_start = 8
            face_centres = element_type == 12
        elif element_type in {6, 13}:
            faces = ((0, 2, 1), (3, 4, 5), (0, 1, 4, 3),
                     (1, 2, 5, 4), (2, 0, 3, 5))
            edges = ((0, 1), (1, 2), (2, 0), (3, 4), (4, 5), (5, 3),
                     (0, 3), (1, 4), (2, 5))
            edge_count = 1 if element_type == 13 else 0
            edge_start = 6
            face_centres = element_type == 13
        else:
            return []

        result = []
        for face_index, corners in enumerate(faces):
            corner_ids = tuple(sorted(ids[index] for index in corners))
            corner_set = set(corners)
            edge_associations = []
            for edge_index, (first, second) in enumerate(edges):
                if first in corner_set and second in corner_set and edge_count:
                    node_ids = tuple(sorted(ids[edge_start + edge_index * edge_count:
                                                edge_start + (edge_index + 1) * edge_count]))
                    edge_associations.append((tuple(sorted((ids[first], ids[second]))), node_ids))
            interior = ()
            if element_type == 29:
                interior = (ids[16 + face_index],)
            elif element_type == 12:
                interior = (ids[20 + face_index],)
            elif element_type == 13 and face_index >= 2:
                interior = (ids[15 + face_index - 2],)
            result.append((corner_ids, tuple(sorted(edge_associations)), tuple(sorted(interior))))
        return result

    face_association_owners: dict[tuple[int, ...], list[tuple[tuple[Any, ...], int]]] = {}
    for element_id, payload in volume_records:
        for corner_key, edge_map, interior_nodes in _volume_face_associations(payload):
            face_association_owners.setdefault(corner_key, []).append(
                ((edge_map, interior_nodes), element_id)
            )
    high_order_face_conformity_errors = 0
    for owners in face_association_owners.values():
        for index, (signature, _) in enumerate(owners):
            for other_signature, _ in owners[index + 1:]:
                # Linear/high-order interfaces are intentionally kept separate
                # by the complete-node incidence key above.
                if signature != other_signature and (
                    len(signature[0]) == len(other_signature[0])
                    and len(signature[1]) == len(other_signature[1])
                ):
                    high_order_face_conformity_errors += 1
                    break
    if high_order_face_conformity_errors:
        issues.append(
            f"Combined supported volume mesh has {high_order_face_conformity_errors} "
            "high-order face(s) with inconsistent edge/face node associations"
        )
    if mixed_volume_nonmanifold_faces:
        issues.append(
            f"Combined supported volume mesh has {mixed_volume_nonmanifold_faces} "
            "non-manifold face(s) shared by more than two volume elements"
        )
    if pyramid_nonmanifold_faces:
        issues.append(f"Supported PYRAMID5 volume mesh has {pyramid_nonmanifold_faces} non-manifold face(s) shared by more than two pyramids")

    quality_assessment_types = [
        name for name, values in (
            ("TRI3", triangle_qualities),
            ("TRI6", tri6_scaled_jacobians),
            ("QUAD4", quad4_scaled_jacobians),
            ("QUAD8", quad8_scaled_jacobians),
            ("QUAD9", quad9_scaled_jacobians),
            ("TET4", tetra_qualities),
            ("TET10", tet10_scaled_jacobians),
            ("TET20", tet20_scaled_jacobians),
            ("HEX8", hex8_scaled_jacobians),
            ("HEX20", hex20_scaled_jacobians),
            ("HEX27", hex27_scaled_jacobians),
            ("PRISM6", prism6_scaled_jacobians),
            ("PRISM18", prism18_scaled_jacobians),
            ("PYRAMID5", pyramid5_scaled_jacobians),
        ) if values
    ]
    quality_assessment = (
        "_".join(quality_assessment_types) + ("_only" if len(quality_assessment_types) == 1 else "")
        if quality_assessment_types else "connectivity_only"
    )
    quality_gate = "REJECT" if issues else ("WARN" if warnings else "PASS")
    return _result(
        quality_gate != "REJECT", "gmsh_msh", issues,
        status="passed" if quality_gate == "PASS" else (
            "warning" if quality_gate == "WARN" else "rejected"
        ),
        quality_gate=quality_gate,
        warnings=warnings,
        file_size_bytes=file_size,
        sha256=sha256,
        node_count=len(nodes), element_count=len(elements),
        declared_node_count=expected_node_count,
        declared_element_count=expected_element_count,
        missing_node_references=missing,
        element_type_counts={str(key): value for key, value in sorted(element_type_counts.items())},
        element_dimension_counts=dimension_counts,
        tetra4_count=element_type_counts.get(4, 0),
        triangle3_count=element_type_counts.get(2, 0),
        quad4_count=element_type_counts.get(3, 0),
        quad8_count=element_type_counts.get(16, 0),
        quad9_count=element_type_counts.get(10, 0),
        quad9_surface_jacobian_metric="minimum_surface_jacobian_magnitude_at_3x3_gauss_sample_points",
        min_quad9_surface_jacobian=min(quad9_min_jacobians) if quad9_min_jacobians else None,
        quad9_scaled_jacobian_metric="minimum_unsigned_tangent_angle_sine_at_3x3_gauss_sample_points",
        min_quad9_scaled_jacobian=min(quad9_scaled_jacobians) if quad9_scaled_jacobians else None,
        average_quad9_scaled_jacobian=sum(quad9_scaled_jacobians)/len(quad9_scaled_jacobians) if quad9_scaled_jacobians else None,
        quad9_elements_below_warning=quad9_below_warn,
        quad9_elements_below_reject=quad9_below_reject,
        folded_quad9_count=folded_quad9_count,
        degenerate_quad9_count=degenerate_quad9_count,
        min_quad9_edge_length=min(quad9_edge_lengths) if quad9_edge_lengths else None,
        max_quad9_edge_length=max(quad9_edge_lengths) if quad9_edge_lengths else None,
        quad8_surface_jacobian_metric="minimum_surface_jacobian_magnitude_at_3x3_gauss_sample_points",
        min_quad8_surface_jacobian=min(quad8_min_jacobians) if quad8_min_jacobians else None,
        quad8_scaled_jacobian_metric="minimum_unsigned_tangent_angle_sine_at_3x3_gauss_sample_points",
        min_quad8_scaled_jacobian=min(quad8_scaled_jacobians) if quad8_scaled_jacobians else None,
        average_quad8_scaled_jacobian=sum(quad8_scaled_jacobians)/len(quad8_scaled_jacobians) if quad8_scaled_jacobians else None,
        quad8_elements_below_warning=quad8_below_warn,
        quad8_elements_below_reject=quad8_below_reject,
        folded_quad8_count=folded_quad8_count,
        degenerate_quad8_count=degenerate_quad8_count,
        min_quad8_edge_length=min(quad8_edge_lengths) if quad8_edge_lengths else None,
        max_quad8_edge_length=max(quad8_edge_lengths) if quad8_edge_lengths else None,
        quad4_surface_jacobian_metric="minimum_surface_jacobian_magnitude_at_2x2_gauss_points",
        min_quad4_surface_jacobian=min(quad4_min_jacobians) if quad4_min_jacobians else None,
        quad4_scaled_jacobian_metric="minimum_unsigned_tangent_angle_sine_at_2x2_gauss_points",
        min_quad4_scaled_jacobian=min(quad4_scaled_jacobians) if quad4_scaled_jacobians else None,
        average_quad4_scaled_jacobian=sum(quad4_scaled_jacobians)/len(quad4_scaled_jacobians) if quad4_scaled_jacobians else None,
        quad4_elements_below_warning=quad4_below_warn,
        quad4_elements_below_reject=quad4_below_reject,
        folded_quad4_count=folded_quad4_count,
        degenerate_quad4_count=degenerate_quad4_count,
        min_quad4_edge_length=min(quad4_edge_lengths) if quad4_edge_lengths else None,
        max_quad4_edge_length=max(quad4_edge_lengths) if quad4_edge_lengths else None,
        hex8_count=element_type_counts.get(5, 0),
        prism6_count=element_type_counts.get(6, 0),
        prism18_count=element_type_counts.get(13, 0),
        pyramid5_count=element_type_counts.get(7, 0),
        pyramid5_corner_tetra_metric="minimum_signed_determinant_over_four_base_corner_tetrahedra",
        min_pyramid5_corner_tetra_determinant=min(pyramid5_min_jacobians) if pyramid5_min_jacobians else None,
        pyramid5_scaled_jacobian_metric="minimum_signed_scaled_jacobian_over_four_base_corner_tetrahedra",
        min_pyramid5_scaled_jacobian=min(pyramid5_scaled_jacobians) if pyramid5_scaled_jacobians else None,
        average_pyramid5_scaled_jacobian=sum(pyramid5_scaled_jacobians)/len(pyramid5_scaled_jacobians) if pyramid5_scaled_jacobians else None,
        pyramid5_elements_below_warning=pyramid5_below_warn,
        pyramid5_elements_below_reject=pyramid5_below_reject,
        inverted_pyramid5_count=inverted_pyramid5_count,
        degenerate_pyramid5_count=degenerate_pyramid5_count,
        prism18_jacobian_metric="minimum_determinant_at_degree2_triangle_x_3point_line_gauss_samples",
        min_prism18_jacobian_determinant=min(prism18_min_jacobians) if prism18_min_jacobians else None,
        prism18_scaled_jacobian_metric="minimum_signed_scaled_jacobian_at_degree2_triangle_x_3point_line_gauss_samples",
        min_prism18_scaled_jacobian=min(prism18_scaled_jacobians) if prism18_scaled_jacobians else None,
        average_prism18_scaled_jacobian=sum(prism18_scaled_jacobians)/len(prism18_scaled_jacobians) if prism18_scaled_jacobians else None,
        prism18_elements_below_warning=prism18_below_warn,
        prism18_elements_below_reject=prism18_below_reject,
        inverted_prism18_count=inverted_prism18_count,
        degenerate_prism18_count=degenerate_prism18_count,
        min_prism18_edge_length=min(prism18_edge_lengths) if prism18_edge_lengths else None,
        max_prism18_edge_length=max(prism18_edge_lengths) if prism18_edge_lengths else None,
        prism6_jacobian_metric="minimum_determinant_at_degree2_triangle_x_2point_line_gauss_samples",
        min_prism6_jacobian_determinant=min(prism6_min_jacobians) if prism6_min_jacobians else None,
        prism6_scaled_jacobian_metric="minimum_signed_scaled_jacobian_at_triangle_gauss_x_line_gauss_samples",
        min_prism6_scaled_jacobian=min(prism6_scaled_jacobians) if prism6_scaled_jacobians else None,
        average_prism6_scaled_jacobian=sum(prism6_scaled_jacobians)/len(prism6_scaled_jacobians) if prism6_scaled_jacobians else None,
        prism6_elements_below_warning=prism6_below_warn,
        prism6_elements_below_reject=prism6_below_reject,
        inverted_prism6_count=inverted_prism6_count,
        degenerate_prism6_count=degenerate_prism6_count,
        hex20_count=element_type_counts.get(17, 0),
        hex27_count=element_type_counts.get(12, 0),
        hex27_jacobian_metric="minimum_determinant_at_3x3x3_gauss_legendre_sample_points",
        min_hex27_jacobian_determinant=min(hex27_min_jacobians) if hex27_min_jacobians else None,
        hex27_scaled_jacobian_metric="minimum_signed_scaled_jacobian_at_3x3x3_gauss_legendre_sample_points",
        min_hex27_scaled_jacobian=min(hex27_scaled_jacobians) if hex27_scaled_jacobians else None,
        average_hex27_scaled_jacobian=sum(hex27_scaled_jacobians)/len(hex27_scaled_jacobians) if hex27_scaled_jacobians else None,
        hex27_elements_below_warning=hex27_below_warn,
        hex27_elements_below_reject=hex27_below_reject,
        inverted_hex27_count=inverted_hex27_count,
        degenerate_hex27_count=degenerate_hex27_count,
        min_hex27_edge_length=min(hex27_edge_lengths) if hex27_edge_lengths else None,
        max_hex27_edge_length=max(hex27_edge_lengths) if hex27_edge_lengths else None,
        hex20_jacobian_metric="minimum_determinant_at_3x3x3_gauss_legendre_sample_points",
        min_hex20_jacobian_determinant=min(hex20_min_jacobians) if hex20_min_jacobians else None,
        hex20_scaled_jacobian_metric="minimum_signed_scaled_jacobian_at_3x3x3_gauss_legendre_sample_points",
        min_hex20_scaled_jacobian=min(hex20_scaled_jacobians) if hex20_scaled_jacobians else None,
        average_hex20_scaled_jacobian=sum(hex20_scaled_jacobians) / len(hex20_scaled_jacobians) if hex20_scaled_jacobians else None,
        hex20_elements_below_warning=hex20_below_warn,
        hex20_elements_below_reject=hex20_below_reject,
        inverted_hex20_count=inverted_hex20_count,
        degenerate_hex20_count=degenerate_hex20_count,
        min_hex20_edge_length=min(hex20_edge_lengths) if hex20_edge_lengths else None,
        max_hex20_edge_length=max(hex20_edge_lengths) if hex20_edge_lengths else None,
        hex8_jacobian_metric="minimum_determinant_at_2x2x2_gauss_points",
        min_hex8_jacobian_determinant=min(hex8_min_jacobians) if hex8_min_jacobians else None,
        hex8_scaled_jacobian_metric="minimum_signed_scaled_jacobian_at_2x2x2_gauss_points",
        min_hex8_scaled_jacobian=min(hex8_scaled_jacobians) if hex8_scaled_jacobians else None,
        average_hex8_scaled_jacobian=sum(hex8_scaled_jacobians)/len(hex8_scaled_jacobians) if hex8_scaled_jacobians else None,
        hex8_elements_below_warning=hex8_below_warn,
        hex8_elements_below_reject=hex8_below_reject,
        inverted_hex8_count=inverted_hex8_count,
        degenerate_hex8_count=degenerate_hex8_count,
        tri6_count=element_type_counts.get(9, 0),
        tri6_surface_jacobian_metric="minimum_surface_jacobian_magnitude_at_7_point_degree5_dunavant_samples",
        min_tri6_surface_jacobian=min(tri6_min_jacobians) if tri6_min_jacobians else None,
        tri6_scaled_jacobian_metric="minimum_unsigned_tangent_angle_sine_at_7_point_degree5_dunavant_samples",
        min_tri6_scaled_jacobian=min(tri6_scaled_jacobians) if tri6_scaled_jacobians else None,
        average_tri6_scaled_jacobian=sum(tri6_scaled_jacobians) / len(tri6_scaled_jacobians) if tri6_scaled_jacobians else None,
        tri6_elements_below_warning=tri6_below_warn,
        tri6_elements_below_reject=tri6_below_reject,
        folded_tri6_count=folded_tri6_count,
        degenerate_tri6_count=degenerate_tri6_count,
        min_tri6_edge_length=min(tri6_edge_lengths) if tri6_edge_lengths else None,
        max_tri6_edge_length=max(tri6_edge_lengths) if tri6_edge_lengths else None,
        triangle_quality_metric="mean_ratio_0_to_1",
        min_triangle_mean_ratio=min(triangle_qualities) if triangle_qualities else None,
        average_triangle_mean_ratio=(
            sum(triangle_qualities) / len(triangle_qualities) if triangle_qualities else None
        ),
        triangle_elements_below_warning=triangle_below_warn,
        triangle_elements_below_reject=triangle_below_reject,
        degenerate_triangle_count=degenerate_triangle_count,
        min_triangle_edge_length=min(triangle_edge_lengths) if triangle_edge_lengths else None,
        max_triangle_edge_length=max(triangle_edge_lengths) if triangle_edge_lengths else None,
        tetra_quality_metric="mean_ratio_0_to_1",
        tet10_count=element_type_counts.get(11, 0),
        tet20_count=element_type_counts.get(29, 0),
        tet20_jacobian_metric="minimum_determinant_at_degree4_barycentric_lattice_sample_points",
        min_tet20_jacobian_determinant=min(tet20_min_jacobians) if tet20_min_jacobians else None,
        tet20_scaled_jacobian_metric="minimum_signed_scaled_jacobian_at_degree4_barycentric_lattice_sample_points",
        min_tet20_scaled_jacobian=min(tet20_scaled_jacobians) if tet20_scaled_jacobians else None,
        average_tet20_scaled_jacobian=sum(tet20_scaled_jacobians) / len(tet20_scaled_jacobians) if tet20_scaled_jacobians else None,
        tet20_elements_below_warning=tet20_below_warn,
        tet20_elements_below_reject=tet20_below_reject,
        inverted_tet20_count=inverted_tet20_count,
        degenerate_tet20_count=degenerate_tet20_count,
        min_tet20_edge_length=min(tet20_edge_lengths) if tet20_edge_lengths else None,
        max_tet20_edge_length=max(tet20_edge_lengths) if tet20_edge_lengths else None,
        tet10_jacobian_metric="minimum_determinant_at_four_degree2_tetra_quadrature_samples",
        min_tet10_jacobian_determinant=min(tet10_min_jacobians) if tet10_min_jacobians else None,
        tet10_scaled_jacobian_metric="minimum_signed_scaled_jacobian_at_four_degree2_tetra_quadrature_samples",
        min_tet10_scaled_jacobian=min(tet10_scaled_jacobians) if tet10_scaled_jacobians else None,
        average_tet10_scaled_jacobian=sum(tet10_scaled_jacobians) / len(tet10_scaled_jacobians) if tet10_scaled_jacobians else None,
        tet10_elements_below_warning=tet10_below_warn,
        tet10_elements_below_reject=tet10_below_reject,
        inverted_tet10_count=inverted_tet10_count,
        degenerate_tet10_count=degenerate_tet10_count,
        min_tet10_edge_length=min(tet10_edge_lengths) if tet10_edge_lengths else None,
        max_tet10_edge_length=max(tet10_edge_lengths) if tet10_edge_lengths else None,
        min_tetra_mean_ratio=min(tetra_qualities) if tetra_qualities else None,
        average_tetra_mean_ratio=(
            sum(tetra_qualities) / len(tetra_qualities) if tetra_qualities else None
        ),
        tetra_elements_below_warning=below_warn,
        tetra_elements_below_reject=below_reject,
        inverted_tetra_count=inverted_tetra_count,
        degenerate_tetra_count=degenerate_tetra_count,
        min_tetra_edge_length=min(tetra_edge_lengths) if tetra_edge_lengths else None,
        max_tetra_edge_length=max(tetra_edge_lengths) if tetra_edge_lengths else None,
        min_hex8_edge_length=min(hex8_edge_lengths) if hex8_edge_lengths else None,
        max_hex8_edge_length=max(hex8_edge_lengths) if hex8_edge_lengths else None,
        min_pyramid5_edge_length=min(pyramid5_edge_lengths) if pyramid5_edge_lengths else None,
        max_pyramid5_edge_length=max(pyramid5_edge_lengths) if pyramid5_edge_lengths else None,
        min_element_edge_length=min(tetra_edge_lengths + tet10_edge_lengths + tet20_edge_lengths + hex27_edge_lengths + prism18_edge_lengths + triangle_edge_lengths + tri6_edge_lengths + quad4_edge_lengths + quad8_edge_lengths + quad9_edge_lengths + hex8_edge_lengths + hex20_edge_lengths + prism6_edge_lengths + pyramid5_edge_lengths) if tetra_edge_lengths or tet10_edge_lengths or tet20_edge_lengths or hex27_edge_lengths or prism18_edge_lengths or triangle_edge_lengths or tri6_edge_lengths or quad4_edge_lengths or quad8_edge_lengths or quad9_edge_lengths or hex8_edge_lengths or hex20_edge_lengths or prism6_edge_lengths or pyramid5_edge_lengths else None,
        max_element_edge_length=max(tetra_edge_lengths + tet10_edge_lengths + tet20_edge_lengths + hex27_edge_lengths + prism18_edge_lengths + triangle_edge_lengths + tri6_edge_lengths + quad4_edge_lengths + quad8_edge_lengths + quad9_edge_lengths + hex8_edge_lengths + hex20_edge_lengths + prism6_edge_lengths + pyramid5_edge_lengths) if tetra_edge_lengths or tet10_edge_lengths or tet20_edge_lengths or hex27_edge_lengths or prism18_edge_lengths or triangle_edge_lengths or quad4_edge_lengths or quad8_edge_lengths or quad9_edge_lengths or hex8_edge_lengths or hex20_edge_lengths or prism6_edge_lengths or pyramid5_edge_lengths else None,
        quality_thresholds=thresholds,
        quality_assessment=quality_assessment,
        quality_metrics_unavailable_element_types=unsupported_3d_types,
        topology_assessment="TRI3_TRI6_QUAD4_QUAD8_QUAD9_surface_edges_TET4_TET10_TET20_HEX8_HEX20_HEX27_PRISM6_PRISM18_PYRAMID5_volume_faces_MIXED_VOLUME_FACES",
        surface_topology_element_types=["TRI3", "TRI6", "QUAD4", "QUAD8", "QUAD9"],
        surface_boundary_edge_count=surface_boundary_edges,
        surface_nonmanifold_edge_count=surface_nonmanifold_edges,
        surface_connected_component_count=surface_components,
        tetra_topology_element_types=["TET4", "TET10", "TET20"],
        hex_topology_element_types=["HEX8", "HEX20", "HEX27"],
        hex_volume_boundary_face_count=hex_boundary_faces,
        hex_volume_nonmanifold_face_count=hex_nonmanifold_faces,
        hex_volume_connected_component_count=hex_components,
        prism_topology_element_types=["PRISM6", "PRISM18"],
        prism_volume_boundary_face_count=prism_boundary_faces,
        prism_volume_nonmanifold_face_count=prism_nonmanifold_faces,
        prism_volume_connected_component_count=prism_components,
        pyramid_topology_element_types=["PYRAMID5"],
        pyramid_volume_boundary_face_count=pyramid_boundary_faces,
        pyramid_volume_nonmanifold_face_count=pyramid_nonmanifold_faces,
        pyramid_volume_connected_component_count=pyramid_components,
        mixed_volume_topology_element_types=["TET4", "TET10", "TET20", "HEX8", "HEX20", "HEX27", "PRISM6", "PRISM18", "PYRAMID5"],
        mixed_volume_boundary_face_count=mixed_volume_boundary_faces,
        mixed_volume_nonmanifold_face_count=mixed_volume_nonmanifold_faces,
        mixed_volume_connected_component_count=mixed_volume_components,
        high_order_face_conformity_error_count=high_order_face_conformity_errors,
        orphan_node_count=len(orphan_node_ids),
        orphan_node_ids=orphan_node_ids[:100],
        duplicate_element_count=len(duplicate_element_ids),
        duplicate_element_ids=duplicate_element_ids[:100],
        triangle_surface_boundary_edge_count=tri3_boundary_edges,
        triangle_surface_nonmanifold_edge_count=tri3_nonmanifold_edges,
        triangle_surface_connected_component_count=tri3_components,
        tetra_volume_boundary_face_count=tetra_boundary_faces,
        tetra_volume_nonmanifold_face_count=tetra_nonmanifold_faces,
        tetra_volume_connected_component_count=tetra_components,
        self_intersection="not_checked",
    )

def validate_gcode_file(
    file_path: str | Path, *, machine_start_requested: bool = False
) -> dict[str, Any]:
    if machine_start_requested:
        raise PermissionError("G-code validation never starts or controls a CNC machine")
    path = Path(file_path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return _result(False, "gcode_syntax", [f"Unable to read UTF-8 G-code: {type(exc).__name__}"])
    issues: list[str] = []
    review_codes: set[str] = set()
    motion_lines = 0
    has_end = False
    program_ended = False
    seen_line_numbers: set[int] = set()
    allowed_letters = set("NGMXYZABCUVWIJKRFSTPQL")
    axis_letters = set("XYZABCUVWIJKRFSTPQL")
    review_g_codes = {28, 41, 42, 43, 54, 55, 56, 57, 58, 59, 81, 82, 83, 84, 85, 86, 87, 88, 89, 92}
    for line_number, raw in enumerate(lines, 1):
        line = re.sub(r"\([^)]*\)", "", raw).split(";", 1)[0].strip().upper()
        if not line or line == "%":
            continue
        if program_ended:
            issues.append(f"Line {line_number}: executable content appears after program end")
            continue
        if "#" in line or re.search(r"\bO\d+", line):
            issues.append(f"Line {line_number}: macro variables and subprogram labels require separate review")
            continue
        matches = list(_GCODE_TOKEN.finditer(line))
        residue = _GCODE_TOKEN.sub("", line)
        residue = re.sub(r"[\s%]", "", residue)
        if residue:
            issues.append(f"Line {line_number}: unrecognized G-code token(s): {residue[:40]}")
        codes = []
        address_counts: dict[str, int] = {}
        address_values: dict[str, list[float]] = {}
        for match in matches:
            letter = match.group(1)
            try:
                value = float(match.group(2))
            except ValueError:
                issues.append(f"Line {line_number}: invalid numeric token")
                continue
            if not math.isfinite(value):
                issues.append(f"Line {line_number}: non-finite numeric value")
                continue
            if letter not in allowed_letters:
                issues.append(f"Line {line_number}: unsupported address letter {letter}")
                continue
            address_counts[letter] = address_counts.get(letter, 0) + 1
            address_values.setdefault(letter, []).append(value)
            if letter in {"G", "M"}:
                if not value.is_integer():
                    issues.append(f"Line {line_number}: decimal {letter}-codes are not supported")
                    continue
                code = int(value)
                if letter == "G" and code not in _GCODE_G:
                    issues.append(f"Line {line_number}: unsupported G-code G{code}")
                elif letter == "M" and code not in _GCODE_M:
                    issues.append(f"Line {line_number}: unsupported M-code M{code}")
                else:
                    codes.append((letter, code))
                    if letter == "M" and code in {3, 4, 6, 7, 8}:
                        review_codes.add(f"M{code}")
                    if letter == "G" and code in review_g_codes:
                        review_codes.add(f"G{code}")
                    if letter == "M" and code in {2, 30}:
                        has_end = True
                        program_ended = True
            elif letter == "N":
                if not value.is_integer() or value <= 0:
                    issues.append(f"Line {line_number}: N line number must be a positive integer")
                elif int(value) in seen_line_numbers:
                    issues.append(f"Line {line_number}: duplicate N line number {int(value)}")
                else:
                    seen_line_numbers.add(int(value))

        duplicates = sorted(letter for letter, count in address_counts.items()
                            if letter in axis_letters and count > 1)
        if duplicates:
            issues.append(
                f"Line {line_number}: duplicate axis or modal address word(s): {', '.join(duplicates)}"
            )
        g_codes = {code for letter, code in codes if letter == "G"}
        modal_groups = (
            {0, 1, 2, 3}, {17, 18, 19}, {20, 21}, {40, 41, 42},
            {54, 55, 56, 57, 58, 59}, {80, 81, 82, 83, 84, 85, 86, 87, 88, 89},
            {90, 91},
        )
        if any(len(g_codes & group) > 1 for group in modal_groups):
            issues.append(f"Line {line_number}: conflicting modal G-codes appear on one line")
        m_codes = {code for letter, code in codes if letter == "M"}
        if m_codes & {2, 30} and len(codes) > 1:
            issues.append(f"Line {line_number}: program end M2/M30 must be on a separate block")
        m_conflict_groups = ({3, 4, 5}, {8, 9}, {2, 30})
        if any(len(m_codes & group) > 1 for group in m_conflict_groups):
            issues.append(f"Line {line_number}: conflicting modal M-codes appear on one line")
        for address in ("F", "S"):
            if address in address_values and any(value <= 0 for value in address_values[address]):
                issues.append(f"Line {line_number}: {address} values must be positive")
        if "T" in address_values and any(
            value <= 0 or not value.is_integer() for value in address_values["T"]
        ):
            issues.append(f"Line {line_number}: T tool numbers must be positive integers")
        if any(letter == "M" and code in {3, 4} for letter, code in codes) and "S" not in address_values:
            issues.append(f"Line {line_number}: spindle start requires an explicit S speed")
        if any(letter == "M" and code == 6 for letter, code in codes) and "T" not in address_values:
            issues.append(f"Line {line_number}: tool change M6 requires an explicit T tool number")
        if any(letter == "G" and code in {2, 3} for letter, code in codes):
            if not ({"I", "J", "K"} & set(address_values)) and "R" not in address_values:
                issues.append(f"Line {line_number}: arc motion G2/G3 requires I/J/K offsets or R radius")
        if any(letter == "G" and code in {0, 1, 2, 3} for letter, code in codes):
            motion_lines += 1
    if motion_lines == 0:
        issues.append("G-code contains no supported motion blocks")
    if not has_end:
        issues.append("G-code is missing M2 or M30 program end")
    return _result(
        not issues, "gcode_syntax", issues,
        motion_lines=motion_lines,
        operator_review_required=bool(review_codes),
        operator_review_codes=sorted(review_codes),
        machine_execution_allowed=False,
    )


_CALCULIX_ELEMENT_NODES = {
    "C3D4": 4, "C3D8": 8, "C3D10": 10, "C3D20": 20,
    "CPS3": 3, "CPS4": 4, "CPS6": 6, "CPS8": 8,
    "S3": 3, "S4": 4, "S6": 6, "S8": 8,
    "B31": 2, "B32": 3, "T3D2": 2, "T3D3": 3,
}


def validate_calculix_input(file_path: str | Path) -> dict[str, Any]:
    path = Path(file_path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return _result(False, "calculix_inp", [f"Unable to read CalculiX input: {type(exc).__name__}"])
    nodes: set[int] = set()
    elements: list[tuple[int, list[int]]] = []
    element_ids: set[int] = set()
    in_nodes = False
    in_elements = False
    current_element_type: str | None = None
    expected_node_count: int | None = None
    step_open = False
    has_step = False
    has_end_step = False
    has_boundary = False
    has_load = False
    has_frequency = False
    issues: list[str] = []
    for line_number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("**"):
            continue
        if line.startswith("*"):
            keyword = line.split(",", 1)[0].strip().upper()
            in_nodes = keyword == "*NODE"
            in_elements = keyword == "*ELEMENT"
            current_element_type = None
            expected_node_count = None
            if in_elements:
                type_match = re.search(r"\bTYPE\s*=\s*([A-Z0-9]+)", line.upper())
                if type_match:
                    current_element_type = type_match.group(1)
                    expected_node_count = _CALCULIX_ELEMENT_NODES.get(current_element_type)
                if expected_node_count is None:
                    issues.append(f"Line {line_number}: unsupported or missing CalculiX element TYPE")
            if keyword == "*STEP":
                if step_open:
                    issues.append(f"Line {line_number}: nested *STEP blocks are not supported")
                step_open = True
                has_step = True
            elif keyword == "*END STEP":
                if not step_open:
                    issues.append(f"Line {line_number}: *END STEP has no matching *STEP")
                step_open = False
                has_end_step = True
            elif keyword == "*BOUNDARY":
                has_boundary = True
            elif keyword == "*FREQUENCY":
                has_frequency = True
                if not step_open:
                    issues.append(f"Line {line_number}: *FREQUENCY must be inside a *STEP")
            elif keyword in {"*CLOAD", "*DLOAD", "*DSLOAD"}:
                has_load = True
            continue
        parts = [part.strip() for part in line.split(",") if part.strip()]
        try:
            if in_nodes:
                if len(parts) < 4:
                    raise ValueError("node row requires ID and three coordinates")
                node_id = int(parts[0])
                coords = [float(value) for value in parts[1:4]]
                if node_id <= 0:
                    raise ValueError("node ID must be positive")
                if node_id in nodes:
                    raise ValueError(f"duplicate node ID {node_id}")
                if any(not math.isfinite(value) for value in coords):
                    raise ValueError("node coordinates must be finite")
                nodes.add(node_id)
            elif in_elements:
                if len(parts) < 3 or expected_node_count is None:
                    raise ValueError("element row has no supported element type or connectivity")
                element_id = int(parts[0])
                node_ids = [int(value) for value in parts[1:]]
                if element_id <= 0:
                    raise ValueError("element ID must be positive")
                if element_id in element_ids:
                    raise ValueError(f"duplicate element ID {element_id}")
                if len(node_ids) != expected_node_count:
                    raise ValueError(
                        f"{current_element_type} requires {expected_node_count} node IDs"
                    )
                if any(node_id <= 0 for node_id in node_ids):
                    raise ValueError("element node IDs must be positive")
                if len(set(node_ids)) != len(node_ids):
                    raise ValueError("element connectivity contains duplicate node IDs")
                element_ids.add(element_id)
                elements.append((element_id, node_ids))
        except ValueError as exc:
            issues.append(f"Line {line_number}: invalid node or element data ({exc})")
    if not nodes:
        issues.append("No valid *NODE data found")
    if not elements:
        issues.append("No valid *ELEMENT data found")
    if not has_step or not has_end_step or step_open:
        issues.append("A complete *STEP / *END STEP block is required")
    if not has_boundary:
        issues.append("No *BOUNDARY condition found")
    if not has_load and not has_frequency:
        issues.append("No supported load block (*CLOAD, *DLOAD or *DSLOAD) or *FREQUENCY step found")
    missing_nodes = sorted({
        node_id for _, refs in elements for node_id in refs if node_id not in nodes
    })
    if missing_nodes:
        issues.append(f"Elements reference missing node IDs: {missing_nodes[:20]}")
    return _result(
        not issues, "calculix_inp", issues,
        node_count=len(nodes),
        element_count=len(elements),
        missing_node_references=missing_nodes,
        solver_execution_performed=False,
        engineering_approval="not_granted",
    )


def validate_engineering_file(file_path: str | Path) -> dict[str, Any]:
    ext = Path(file_path).suffix.lower()
    if ext in {".step", ".stp"}:
        return validate_step_file(file_path)
    if ext == ".stl":
        return validate_stl_file(file_path)
    if ext == ".obj":
        return validate_obj_file(file_path)
    if ext == ".msh":
        return validate_gmsh_msh_file(file_path)
    if ext in {".gcode", ".nc", ".tap", ".ngc"}:
        return validate_gcode_file(file_path)
    if ext == ".inp":
        return validate_calculix_input(file_path)
    return _result(
        True, "format_only", [],
        deep_validation="pending_domain_validator",
        note="No domain-specific validator is registered for this extension.",
    )
