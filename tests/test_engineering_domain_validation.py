from pathlib import Path

import math

import pytest

from src.engineering import domain_validation


def test_step_validator_rejects_file_over_size_limit(tmp_path, monkeypatch):
    oversized = tmp_path / "oversized.step"
    oversized.write_bytes(b"x" * 16)
    monkeypatch.setattr(domain_validation, "_MAX_STEP_FILE_BYTES", 8)

    result = domain_validation.validate_step_file(oversized)

    assert result["ok"] is False
    assert "size limit" in result["issues"][0]
    assert result["file_size_bytes"] == 16


def test_step_validator_rejects_excessive_entity_count(tmp_path, monkeypatch):
    step = tmp_path / "many_entities.step"
    step.write_text(
        "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
        "#1=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "#2=CARTESIAN_POINT('',(1.,0.,0.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(domain_validation, "_MAX_STEP_ENTITY_COUNT", 1)

    result = domain_validation.validate_step_file(step)

    assert result["ok"] is False
    assert "entity count" in result["issues"][0]
    assert result["entity_count"] == 2


@pytest.mark.parametrize(
    ("unit_record", "expected_unit", "expected_scale"),
    [
        ("SI_UNIT(.MILLI.,.METRE.)", "millimetre", 1.0),
        ("SI_UNIT($,.METRE.)", "metre", 1000.0),
        ("SI_UNIT(.CENTI.,.METRE.)", "centimetre", 10.0),
        ("CONVERSION_BASED_UNIT('INCH',#2)", "inch", 25.4),
        ("CONVERSION_BASED_UNIT('FOOT',#2)", "foot", 304.8),
    ],
)
def test_step_validator_detects_supported_length_units(
    tmp_path, unit_record, expected_unit, expected_scale
):
    step = tmp_path / "units.step"
    step.write_text(
        "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
        f"#1=({unit_record});\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )

    result = domain_validation.validate_step_file(step)

    assert result["ok"] is True
    assert result["length_unit"] == expected_unit
    assert result["scale_to_mm"] == pytest.approx(expected_scale)
    assert result["target_length_unit"] == "mm"


def test_step_validator_rejects_missing_length_unit(tmp_path):
    step = tmp_path / "unitless.step"
    step.write_text(
        "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
        "#1=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )

    result = domain_validation.validate_step_file(step)

    assert result["ok"] is False
    assert "length unit" in result["issues"][0]


def test_step_validator_rejects_conflicting_length_units(tmp_path):
    step = tmp_path / "conflicting_units.step"
    step.write_text(
        "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
        "#1=(SI_UNIT(.MILLI.,.METRE.) SI_UNIT($,.METRE.));\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )

    result = domain_validation.validate_step_file(step)

    assert result["ok"] is False
    assert "conflicting" in result["issues"][0]


def test_step_header_validation_requires_exchange_markers_and_entities(tmp_path):
    valid = tmp_path / "part.step"
    valid.write_text(
        "ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('test'),'2;1');\nENDSEC;\n"
        "DATA;\n#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    result = domain_validation.validate_step_file(valid)
    assert result["ok"] is True
    assert result["entity_count"] == 2
    assert result["length_unit"] == "millimetre"
    assert result["scale_to_mm"] == 1.0
    assert result["geometry_validation"] == "pending_occt_or_cad_kernel"

    invalid = tmp_path / "invalid.step"
    invalid.write_text("not a STEP exchange file", encoding="utf-8")
    assert domain_validation.validate_step_file(invalid)["ok"] is False


def test_stl_validator_checks_triangles_and_degenerate_geometry(tmp_path):
    valid = tmp_path / "valid.stl"
    valid.write_text(
        "solid triangle\n"
        "facet normal 0 0 1\nouter loop\n"
        "vertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\n"
        "endloop\nendfacet\nendsolid triangle\n",
        encoding="utf-8",
    )
    result = domain_validation.validate_stl_file(valid)
    assert result["ok"] is True
    assert result["triangle_count"] == 1
    assert result["warnings"]  # planar STL is a warning, not an automatic rejection

    degenerate = tmp_path / "degenerate.stl"
    degenerate.write_text(
        "solid bad\nfacet normal 0 0 1\nouter loop\n"
        "vertex 0 0 0\nvertex 0 0 0\nvertex 0 0 0\n"
        "endloop\nendfacet\nendsolid bad\n",
        encoding="utf-8",
    )
    rejected = domain_validation.validate_stl_file(degenerate)
    assert rejected["ok"] is False
    assert rejected["degenerate_triangle_count"] == 1


def test_gcode_validator_flags_operator_actions_and_rejects_unknown_codes(tmp_path):
    safe = tmp_path / "safe.nc"
    safe.write_text(
        "G21\nG90\nG0 X0 Y0 Z5\nG1 X10 Y0 F100\nM5\nM30\n",
        encoding="utf-8",
    )
    result = domain_validation.validate_gcode_file(safe)
    assert result["ok"] is True
    assert result["machine_execution_allowed"] is False
    assert result["operator_review_required"] is False

    review = tmp_path / "review.nc"
    review.write_text("G21\nG0 X0 Y0\nM3 S1200\nM30\n", encoding="utf-8")
    review_result = domain_validation.validate_gcode_file(review)
    assert review_result["ok"] is True
    assert review_result["operator_review_required"] is True
    assert "M3" in review_result["operator_review_codes"]

    invalid = tmp_path / "invalid.nc"
    invalid.write_text("G65 P1000\nG1 X1\n", encoding="utf-8")
    invalid_result = domain_validation.validate_gcode_file(invalid)
    assert invalid_result["ok"] is False
    assert any("unsupported G-code" in issue for issue in invalid_result["issues"])

    with pytest.raises(PermissionError, match="never starts"):
        domain_validation.validate_gcode_file(safe, machine_start_requested=True)


def test_calculix_input_validator_checks_nodes_elements_steps_loads_and_boundaries(tmp_path):
    valid = tmp_path / "valid.inp"
    valid.write_text(
        "*NODE\n"
        "1, 0, 0, 0\n2, 1, 0, 0\n3, 0, 1, 0\n4, 0, 0, 1\n"
        "*ELEMENT, TYPE=C3D4\n1, 1, 2, 3, 4\n"
        "*STEP\n*STATIC\n*CLOAD\n1, 1, 100.0\n"
        "*BOUNDARY\n1, 1, 3\n*END STEP\n",
        encoding="utf-8",
    )
    result = domain_validation.validate_calculix_input(valid)
    assert result["ok"] is True
    assert result["node_count"] == 4
    assert result["element_count"] == 1
    assert result["solver_execution_performed"] is False

    invalid = tmp_path / "invalid.inp"
    invalid.write_text(
        "*NODE\n1, 0, 0, 0\n*ELEMENT, TYPE=C3D4\n1, 1, 2, 3, 4\n",
        encoding="utf-8",
    )
    rejected = domain_validation.validate_calculix_input(invalid)
    assert rejected["ok"] is False
    assert rejected["missing_node_references"] == [2, 3, 4]


def test_domain_validator_dispatches_by_extension(tmp_path):
    path = tmp_path / "valid.nc"
    path.write_text("G0 X0\nM30\n", encoding="utf-8")
    result = domain_validation.validate_engineering_file(path)
    assert result["validator"] == "gcode_syntax"


def test_obj_validator_checks_face_indices_and_triangle_quality(tmp_path):
    valid = tmp_path / "part.obj"
    valid.write_text(
        "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n",
        encoding="utf-8",
    )
    result = domain_validation.validate_obj_file(valid)
    assert result["ok"] is True
    assert result["vertex_count"] == 3
    assert result["face_count"] == 1

    invalid = tmp_path / "invalid.obj"
    invalid.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 4\n", encoding="utf-8")
    rejected = domain_validation.validate_obj_file(invalid)
    assert rejected["ok"] is False
    assert any("missing vertex" in issue for issue in rejected["issues"])


def test_gmsh_msh2_validator_checks_declared_counts_and_node_references(tmp_path):
    valid = tmp_path / "valid.msh"
    valid.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n4\n1 0 0 0\n2 1 0 0\n3 0 1 0\n4 0 0 1\n$EndNodes\n"
        "$Elements\n1\n1 4 2 1 1 1 2 3 4\n$EndElements\n",
        encoding="utf-8",
    )
    result = domain_validation.validate_gmsh_msh_file(valid)
    assert result["ok"] is True
    assert result["node_count"] == 4
    assert result["element_count"] == 1

    invalid = tmp_path / "invalid.msh"
    invalid.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        "$Nodes\n3\n1 0 0 0\n2 1 0 0\n3 0 1 0\n$EndNodes\n"
        "$Elements\n1\n1 4 2 1 1 1 2 3 4\n$EndElements\n",
        encoding="utf-8",
    )
    rejected = domain_validation.validate_gmsh_msh_file(invalid)
    assert rejected["ok"] is False
    assert rejected["missing_node_references"] == [4]



@pytest.mark.parametrize(
    "node_rows,element_header,element_row,expected_issue",
    [
        ("1, 0, 0, 0\n1, 1, 0, 0\n2, 0, 1, 0\n3, 0, 0, 1\n",
         "*ELEMENT, TYPE=C3D4", "1, 1, 2, 3, 4", "duplicate node ID"),
        ("1, 0, 0, 0\n2, 1, 0, 0\n3, 0, 1, 0\n4, 0, 0, 1\n",
         "*ELEMENT, TYPE=C3D4", "1, 1, 2, 3", "requires 4 node IDs"),
        ("1, 0, 0, 0\n2, 1, 0, 0\n3, 0, 1, 0\n4, 0, 0, 1\n",
         "*ELEMENT, TYPE=UNKNOWN", "1, 1, 2, 3, 4", "unsupported or missing"),
    ],
)
def test_calculix_validator_rejects_duplicate_or_invalid_element_topology(
    tmp_path, node_rows, element_header, element_row, expected_issue
):
    path = tmp_path / "invalid-topology.inp"
    path.write_text(
        "*NODE\n" + node_rows + element_header + "\n" + element_row + "\n"
        "*STEP\n*STATIC\n*CLOAD\n1, 1, 100\n"
        "*BOUNDARY\n1, 1, 3\n*END STEP\n",
        encoding="utf-8",
    )
    result = domain_validation.validate_calculix_input(path)
    assert result["ok"] is False
    assert any(expected_issue in issue for issue in result["issues"])


def test_calculix_validator_rejects_duplicate_element_ids_and_unbalanced_steps(tmp_path):
    path = tmp_path / "duplicate-elements.inp"
    path.write_text(
        "*NODE\n"
        "1, 0, 0, 0\n2, 1, 0, 0\n3, 0, 1, 0\n4, 0, 0, 1\n"
        "*ELEMENT, TYPE=C3D4\n1, 1, 2, 3, 4\n1, 1, 2, 3, 4\n"
        "*STEP\n*STATIC\n*CLOAD\n1, 1, 100\n"
        "*BOUNDARY\n1, 1, 3\n",
        encoding="utf-8",
    )
    result = domain_validation.validate_calculix_input(path)
    assert result["ok"] is False
    assert any("duplicate element ID" in issue for issue in result["issues"])
    assert any("complete *STEP" in issue for issue in result["issues"])



@pytest.mark.parametrize(
    "program,expected_issue",
    [
        ("%\nG21 G90 G0 X0 Y0\nG1 X10 X20 F100\nM30\n%", "duplicate axis"),
        ("%\nG21 G90 G0 G1 X10 F100\nM30\n%", "conflicting modal G-codes"),
        ("%\nG21 G90 G0 X0 Y0\nM3\nM30\n%", "spindle start requires"),
        ("%\nG21 G90 G0 X0 Y0\nM3 S0\nM30\n%", "S values must be positive"),
        ("%\nG21 G90 G0 X0 Y0\nM3 S1000 M5\nM30\n%", "conflicting modal M-codes"),
        ("%\nG21 G90 G0 X0 Y0\nG1 X10 M30\n%", "program end M2/M30 must be on a separate block"),
        ("%\nG21 G90 G0 X0 Y0\nM6\nM30\n%", "tool change M6 requires"),
        ("%\nG21 G90 G0 X0 Y0\nG2 X10 Y10\nM30\n%", "arc motion G2/G3 requires"),
        ("%\nG21 G90 G0 X0 Y0\nM30\nG1 X10 F100\n%", "after program end"),
    ],
)
def test_gcode_validator_rejects_duplicate_conflicting_or_incomplete_commands(
    tmp_path, program, expected_issue
):
    path = tmp_path / "unsafe.nc"
    path.write_text(program, encoding="utf-8")
    result = domain_validation.validate_gcode_file(path)
    assert result["ok"] is False
    assert any(expected_issue in issue for issue in result["issues"])


def test_gcode_validator_marks_machine_specific_commands_for_operator_review(tmp_path):
    path = tmp_path / "operator-review.nc"
    path.write_text(
        "%\nG21 G90 G0 X0 Y0\nG28 X0 Y0\nM3 S1200\nM6 T2\nM30\n%",
        encoding="utf-8",
    )
    result = domain_validation.validate_gcode_file(path)
    assert result["ok"] is True
    assert result["operator_review_required"] is True
    assert {"G28", "M3", "M6"}.issubset(set(result["operator_review_codes"]))
    assert result["machine_execution_allowed"] is False


def _write_step_structure_fixture(path, data_records=None, header="HEADER;\nFILE_DESCRIPTION(('test'),'2;1');\nENDSEC;\n"):
    records = data_records if data_records is not None else (
        "#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
    )
    path.write_text(
        "ISO-10303-21;\n" + header + "DATA;\n" + records
        + "ENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "contents, expected_issue",
    [
        (
            "ISO-10303-21;\nDATA;\n#1=(SI_UNIT(.MILLI.,.METRE.));\n"
            "ENDSEC;\nHEADER;\nENDSEC;\nEND-ISO-10303-21;\n",
            "out of order",
        ),
        (
            "ISO-10303-21;\nHEADER;\nENDSEC;\nHEADER;\nENDSEC;\nDATA;\n"
            "#1=(SI_UNIT(.MILLI.,.METRE.));\nENDSEC;\nEND-ISO-10303-21;\n",
            "exactly one HEADER",
        ),
        (
            "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
            "#1=(SI_UNIT(.MILLI.,.METRE.));\nEND-ISO-10303-21;\n",
            "two ENDSEC",
        ),
        (
            "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n",
            "DATA section is empty",
        ),
        (
            "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
            "#1=(SI_UNIT(.MILLI.,.METRE.));\n#1=CARTESIAN_POINT('',(0.,0.,0.));\n"
            "ENDSEC;\nEND-ISO-10303-21;\n",
            "duplicate entity IDs",
        ),
        (
            "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
            "#1=(SI_UNIT(.MILLI.,.METRE.))\n"
            "ENDSEC;\nEND-ISO-10303-21;\n",
            "missing its semicolon",
        ),
        (
            "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
            "#1=CARTESIAN_POINT('unterminated,(0.,0.,0.));\n"
            "ENDSEC;\nEND-ISO-10303-21;\n",
            "unterminated quoted string",
        ),
    ],
)
def test_step_validator_fails_closed_on_malformed_exchange_structure(
    tmp_path, contents, expected_issue
):
    path = tmp_path / "malformed.step"
    path.write_text(contents, encoding="utf-8")

    result = domain_validation.validate_step_file(path)

    assert result["ok"] is False
    assert any(expected_issue in issue for issue in result["issues"])


def test_step_validator_accepts_multiline_entity_and_semicolon_inside_string(tmp_path):
    path = tmp_path / "multiline.step"
    _write_step_structure_fixture(
        path,
        "#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('name; with semicolon',\n"
        " (0.,0.,0.));\n",
    )

    result = domain_validation.validate_step_file(path)

    assert result["ok"] is True
    assert result["entity_count"] == 2


@pytest.mark.parametrize(
    "entity_record, expected_issue",
    [
        ("#0=(SI_UNIT(.MILLI.,.METRE.));\n", "must be positive"),
        ("#1=;\n", "invalid entity instance body"),
        ("#1=NOT_AN_ENTITY;\n", "invalid entity instance body"),
    ],
)
def test_step_validator_rejects_invalid_entity_ids_and_instance_bodies(
    tmp_path, entity_record, expected_issue
):
    path = tmp_path / "invalid-entity.step"
    _write_step_structure_fixture(
        path,
        entity_record + "#2=CARTESIAN_POINT('',(0.,0.,0.));\n",
    )

    result = domain_validation.validate_step_file(path)

    assert result["ok"] is False
    assert any(expected_issue in issue for issue in result["issues"])



def test_step_validator_rejects_missing_entity_references(tmp_path):
    path = tmp_path / "missing-reference.step"
    _write_step_structure_fixture(
        path,
        "#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('',#999);\n",
    )

    result = domain_validation.validate_step_file(path)

    assert result["ok"] is False
    assert "missing entity IDs" in result["issues"][0]
    assert result["missing_entity_references"] == [999]


def test_step_validator_accepts_resolved_references_and_ignores_string_contents(tmp_path):
    path = tmp_path / "resolved-reference.step"
    _write_step_structure_fixture(
        path,
        "#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('literal #999',(0.,0.,0.));\n"
        "#3=AXIS1('',#2);\n",
    )

    result = domain_validation.validate_step_file(path)

    assert result["ok"] is True
    assert result["entity_count"] == 3


def _write_gmsh_tet4(path, points, connectivity="1 2 3 4"):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 4 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def test_gmsh_tet4_quality_gate_reports_metrics_and_sha256(tmp_path):
    mesh = tmp_path / "regular-tet.msh"
    _write_gmsh_tet4(
        mesh,
        [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["tetra4_count"] == 1
    assert result["min_tetra_mean_ratio"] is not None
    assert 0.0 < result["min_tetra_mean_ratio"] <= 1.0
    assert len(result["sha256"]) == 64
    assert result["quality_assessment"] == "TET4_only"


def test_gmsh_tet4_quality_gate_rejects_inverted_orientation(tmp_path):
    mesh = tmp_path / "inverted-tet.msh"
    _write_gmsh_tet4(
        mesh,
        [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)],
        connectivity="1 3 2 4",
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["inverted_tetra_count"] == 1
    assert any("inverted" in issue for issue in result["issues"])


def test_gmsh_tet4_quality_gate_rejects_degenerate_element(tmp_path):
    mesh = tmp_path / "flat-tet.msh"
    _write_gmsh_tet4(
        mesh,
        [(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 0)],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_tetra_count"] == 1


def test_gmsh_tet4_quality_gate_supports_configurable_warning_threshold(tmp_path):
    mesh = tmp_path / "warning-tet.msh"
    _write_gmsh_tet4(
        mesh,
        [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)],
    )

    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 1.0, "reject_below": 0.1}
    )

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["status"] == "warning"
    assert result["tetra_elements_below_warning"] == 1


def test_gmsh_quality_thresholds_reject_invalid_configuration(tmp_path):
    mesh = tmp_path / "valid-tet.msh"
    _write_gmsh_tet4(
        mesh,
        [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)],
    )

    with pytest.raises(ValueError, match="lower than"):
        domain_validation.validate_gmsh_msh_file(
            mesh, quality_thresholds={"warn_below": 0.1, "reject_below": 0.2}
        )


def test_gmsh_hex_mesh_is_not_marked_quality_pass_without_hex_metrics(tmp_path):
    mesh = tmp_path / "hex-only.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
        (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1),
    ]
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    mesh.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n8\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n1 5 2 1 1 1 2 3 4 5 6 7 8\n$EndElements\n",
        encoding="utf-8",
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["element_type_counts"] == {"5": 1}
    assert result["quality_assessment"] == "HEX8_only"
    assert result["hex8_count"] == 1
    assert result["min_hex8_jacobian_determinant"] == pytest.approx(0.125, abs=1e-12)
    assert result["min_hex8_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_tet4_mean_ratio_is_one_for_regular_tetrahedron(tmp_path):
    mesh = tmp_path / "equilateral-tet.msh"
    _write_gmsh_tet4(
        mesh,
        [
            (0.0, 0.0, 0.0),
            (1.0, 0.0, 0.0),
            (0.5, math.sqrt(3.0) / 2.0, 0.0),
            (0.5, math.sqrt(3.0) / 6.0, math.sqrt(2.0 / 3.0)),
        ],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["quality_gate"] == "PASS"
    assert result["min_tetra_mean_ratio"] == pytest.approx(1.0, abs=1e-12)


def _write_gmsh_tri3(path, points, connectivity="1 2 3"):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 2 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def test_gmsh_tri3_quality_gate_reports_surface_metrics(tmp_path):
    mesh = tmp_path / "equilateral-triangle.msh"
    _write_gmsh_tri3(
        mesh,
        [(0, 0, 0), (1, 0, 0), (0.5, math.sqrt(3.0) / 2.0, 0)],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["triangle3_count"] == 1
    assert result["min_triangle_mean_ratio"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "TRI3_only"


def test_gmsh_tri3_quality_gate_rejects_degenerate_surface_triangle(tmp_path):
    mesh = tmp_path / "flat-line-triangle.msh"
    _write_gmsh_tri3(mesh, [(0, 0, 0), (1, 0, 0), (2, 0, 0)])

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_triangle_count"] == 1


def test_gmsh_quadrilateral_surface_receives_quad4_quality_validation(tmp_path):
    mesh = tmp_path / "quad-surface.msh"
    points = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    mesh.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n4\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n1 3 2 1 1 1 2 3 4\n$EndElements\n",
        encoding="utf-8",
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quad4_count"] == 1
    assert result["min_quad4_scaled_jacobian"] == pytest.approx(1.0)
    assert result["quality_metrics_unavailable_element_types"] == []
    assert result["quality_assessment"] == "QUAD4_only"


def _write_gmsh_mesh(path, points, elements):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    element_rows = "\n".join(
        f"{element_id} {element_type} 2 1 1 {connectivity}"
        for element_id, element_type, connectivity in elements
    )
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        f"$Elements\n{len(elements)}\n{element_rows}\n$EndElements\n",
        encoding="utf-8",
    )


def test_gmsh_topology_reports_surface_boundaries_components_and_orphan_nodes(tmp_path):
    mesh = tmp_path / "surface-topology.msh"
    _write_gmsh_mesh(
        mesh,
        [
            (0, 0, 0), (1, 0, 0), (0, 1, 0),
            (3, 0, 0), (4, 0, 0), (3, 1, 0),
            (8, 8, 8),
        ],
        [(1, 2, "1 2 3"), (2, 2, "4 5 6")],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["orphan_node_count"] == 1
    assert result["orphan_node_ids"] == [7]
    assert result["triangle_surface_boundary_edge_count"] == 6
    assert result["triangle_surface_connected_component_count"] == 2


def test_gmsh_topology_rejects_duplicate_surface_elements(tmp_path):
    mesh = tmp_path / "duplicate-triangles.msh"
    _write_gmsh_mesh(
        mesh,
        [(0, 0, 0), (1, 0, 0), (0, 1, 0)],
        [(1, 2, "1 2 3"), (2, 2, "3 2 1")],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["duplicate_element_count"] == 1
    assert result["duplicate_element_ids"] == [2]


def test_gmsh_topology_rejects_nonmanifold_triangle_edge(tmp_path):
    mesh = tmp_path / "nonmanifold-surface.msh"
    _write_gmsh_mesh(
        mesh,
        [
            (0, 0, 0), (1, 0, 0), (0, 1, 0),
            (0, -1, 0), (0, 0, 1),
        ],
        [
            (1, 2, "1 2 3"),
            (2, 2, "2 1 4"),
            (3, 2, "1 2 5"),
        ],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["triangle_surface_nonmanifold_edge_count"] == 1
    assert result["triangle_surface_connected_component_count"] == 1


def test_gmsh_topology_counts_shared_tetra_faces_and_components(tmp_path):
    mesh = tmp_path / "two-tetrahedra.msh"
    _write_gmsh_mesh(
        mesh,
        [
            (0, 0, 0), (1, 0, 0), (0, 1, 0),
            (0, 0, 1), (0, 0, -1),
        ],
        [(1, 4, "1 2 3 4"), (2, 4, "1 3 2 5")],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["tetra_volume_boundary_face_count"] == 6
    assert result["tetra_volume_nonmanifold_face_count"] == 0
    assert result["tetra_volume_connected_component_count"] == 1


def _write_gmsh_hex8(path, points, connectivity="1 2 3 4 5 6 7 8"):
    node_rows = "\n".join(f"{i} {x} {y} {z}" for i, (x, y, z) in enumerate(points, 1))
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 5 2 1 1 {connectivity}\n$EndElements\n",
        encoding="utf-8",
    )


def _unit_hex_points():
    return [
        (0,0,0), (1,0,0), (1,1,0), (0,1,0),
        (0,0,1), (1,0,1), (1,1,1), (0,1,1),
    ]


def test_gmsh_hex8_quality_reports_positive_gauss_jacobian_and_scaled_jacobian(tmp_path):
    mesh = tmp_path / "unit-hex.msh"
    _write_gmsh_hex8(mesh, _unit_hex_points())

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["hex8_count"] == 1
    assert result["min_hex8_jacobian_determinant"] == pytest.approx(0.125, abs=1e-12)
    assert result["min_hex8_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "HEX8_only"


def test_gmsh_hex8_quality_rejects_inverted_node_order(tmp_path):
    mesh = tmp_path / "inverted-hex.msh"
    _write_gmsh_hex8(mesh, _unit_hex_points(), connectivity="2 1 3 4 6 5 7 8")

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["inverted_hex8_count"] == 1
    assert any("negative Jacobian" in issue for issue in result["issues"])


def test_gmsh_hex8_quality_rejects_degenerate_mapping(tmp_path):
    mesh = tmp_path / "flat-hex.msh"
    points = [(x, y, 0) for x, y, _ in _unit_hex_points()]
    _write_gmsh_hex8(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_hex8_count"] == 1


def test_gmsh_hex8_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh = tmp_path / "warped-hex-warning.msh"
    points = _unit_hex_points()
    points[6] = (1.2, 1.0, 1.0)
    _write_gmsh_hex8(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 1.0, "reject_below": 0.1}
    )

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_hex8_scaled_jacobian"] < 1.0
    assert result["hex8_elements_below_warning"] == 1


def _write_gmsh_prism6(path, points, connectivity="1 2 3 4 5 6"):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 6 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_prism_points():
    return [
        (0, 0, 0), (1, 0, 0), (0, 1, 0),
        (0, 0, 1), (1, 0, 1), (0, 1, 1),
    ]


def test_gmsh_prism6_quality_reports_positive_jacobian_and_scaled_jacobian(tmp_path):
    mesh = tmp_path / "unit-prism.msh"
    _write_gmsh_prism6(mesh, _unit_prism_points())

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["prism6_count"] == 1
    assert result["min_prism6_jacobian_determinant"] == pytest.approx(0.5, abs=1e-12)
    assert result["min_prism6_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "PRISM6_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_prism6_quality_rejects_inverted_node_order(tmp_path):
    mesh = tmp_path / "inverted-prism.msh"
    _write_gmsh_prism6(
        mesh, _unit_prism_points(), connectivity="1 3 2 4 6 5"
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["inverted_prism6_count"] == 1
    assert any("negative Jacobian" in issue for issue in result["issues"])


def test_gmsh_prism6_quality_rejects_degenerate_mapping(tmp_path):
    mesh = tmp_path / "flat-prism.msh"
    points = [(x, y, 0) for x, y, _ in _unit_prism_points()]
    _write_gmsh_prism6(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_prism6_count"] == 1


def test_gmsh_prism6_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh = tmp_path / "warped-prism-warning.msh"
    points = _unit_prism_points()
    points[4] = (1.2, 0, 1)
    _write_gmsh_prism6(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 1.0, "reject_below": 0.1}
    )

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_prism6_scaled_jacobian"] < 1.0
    assert result["prism6_elements_below_warning"] == 1

def _write_gmsh_pyramid5(path, points, connectivity="1 2 3 4 5"):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 7 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_pyramid_points():
    return [
        (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
        (0.5, 0.5, 1),
    ]


def test_gmsh_pyramid5_quality_reports_corner_tetra_metrics(tmp_path):
    mesh = tmp_path / "unit-pyramid.msh"
    _write_gmsh_pyramid5(mesh, _unit_pyramid_points())

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["pyramid5_count"] == 1
    assert result["min_pyramid5_corner_tetra_determinant"] == pytest.approx(1.0, abs=1e-12)
    assert result["min_pyramid5_scaled_jacobian"] == pytest.approx(
        math.sqrt(2.0 / 3.0), abs=1e-12
    )
    assert result["quality_assessment"] == "PYRAMID5_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_pyramid5_quality_rejects_inverted_base_orientation(tmp_path):
    mesh = tmp_path / "inverted-pyramid.msh"
    _write_gmsh_pyramid5(
        mesh, _unit_pyramid_points(), connectivity="1 4 3 2 5"
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["inverted_pyramid5_count"] == 1
    assert any("negative corner-tetra determinant" in issue for issue in result["issues"])


def test_gmsh_pyramid5_quality_rejects_degenerate_apex_mapping(tmp_path):
    mesh = tmp_path / "flat-pyramid.msh"
    points = _unit_pyramid_points()
    points[4] = (0.5, 0.5, 0.0)
    _write_gmsh_pyramid5(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_pyramid5_count"] == 1


def test_gmsh_pyramid5_quality_gate_warns_on_low_corner_scaled_jacobian(tmp_path):
    mesh = tmp_path / "warped-pyramid-warning.msh"
    points = _unit_pyramid_points()
    points[4] = (0.9, 0.5, 1.0)
    _write_gmsh_pyramid5(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 0.7, "reject_below": 0.1}
    )

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_pyramid5_scaled_jacobian"] < 0.7
    assert result["pyramid5_elements_below_warning"] == 1


def test_gmsh_quality_assessment_includes_pyramid5_in_mixed_mesh(tmp_path):
    mesh = tmp_path / "mixed-tet-pyramid.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1),
        (3, 0, 0), (4, 0, 0), (4, 1, 0), (3, 1, 0), (3.5, 0.5, 1),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 4, "1 2 3 4"), (2, 7, "5 6 7 8 9")],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quality_assessment"] == "TET4_PYRAMID5"
    assert result["quality_metrics_unavailable_element_types"] == []



# QUAD4 surface quality validation (Gmsh element type 3).
def _write_gmsh_quad4(path, points, connectivity="1 2 3 4"):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 3 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_quad4_points():
    return [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]


def test_gmsh_quad4_quality_reports_surface_jacobian_and_scaled_jacobian(tmp_path):
    mesh = tmp_path / "unit-quad.msh"
    _write_gmsh_quad4(mesh, _unit_quad4_points())
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quad4_count"] == 1
    assert result["min_quad4_surface_jacobian"] == pytest.approx(0.25, abs=1e-12)
    assert result["min_quad4_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "QUAD4_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_quad4_quality_rejects_degenerate_surface_mapping(tmp_path):
    mesh = tmp_path / "flat-line-quad.msh"
    _write_gmsh_quad4(mesh, [(0, 0, 0), (1, 0, 0), (2, 0, 0), (3, 0, 0)])
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_quad4_count"] == 1


def test_gmsh_quad4_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh = tmp_path / "skewed-quad-warning.msh"
    _write_gmsh_quad4(mesh, [(0, 0, 0), (1, 0, 0), (2, 0.1, 0), (1, 0.1, 0)])
    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 0.2, "reject_below": 0.01}
    )
    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_quad4_scaled_jacobian"] < 0.2
    assert result["quad4_elements_below_warning"] == 1


def test_gmsh_quad4_quality_rejects_folded_bilinear_mapping(tmp_path):
    mesh = tmp_path / "folded-quad.msh"
    _write_gmsh_quad4(mesh, [(0, 0, 0), (-1, 1, 2), (2, 1, 1), (-2, 0, -1)])
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["folded_quad4_count"] == 1
    assert any("folded surface mapping" in issue for issue in result["issues"])


def test_gmsh_quality_assessment_includes_quad4_in_mixed_surface_mesh(tmp_path):
    mesh = tmp_path / "mixed-tri-quad.msh"
    points = [(0, 0, 0), (1, 0, 0), (0, 1, 0), (3, 0, 0), (4, 0, 0), (4, 1, 0), (3, 1, 0)]
    _write_gmsh_mesh(mesh, points, [(1, 2, "1 2 3"), (2, 3, "4 5 6 7")])
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quality_assessment"] == "TRI3_QUAD4"
    assert result["quality_metrics_unavailable_element_types"] == []


# QUAD8 quadratic surface quality validation (Gmsh element type 16).
def _write_gmsh_quad8(path, points, connectivity="1 2 3 4 5 6 7 8"):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 16 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_quad8_points():
    return [
        (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
        (0.5, 0, 0), (1, 0.5, 0), (0.5, 1, 0), (0, 0.5, 0),
    ]


def test_gmsh_quad8_quality_reports_quadratic_surface_jacobian(tmp_path):
    mesh = tmp_path / "unit-quad8.msh"
    _write_gmsh_quad8(mesh, _unit_quad8_points())
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quad8_count"] == 1
    assert result["min_quad8_surface_jacobian"] == pytest.approx(0.25, abs=1e-12)
    assert result["min_quad8_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "QUAD8_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_quad8_quality_rejects_degenerate_surface_mapping(tmp_path):
    mesh = tmp_path / "degenerate-quad8.msh"
    points = [(float(i), 0.0, 0.0) for i in range(8)]
    _write_gmsh_quad8(mesh, points)
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_quad8_count"] == 1


def test_gmsh_quad8_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh = tmp_path / "skewed-quad8.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (2, 0.1, 0), (1, 0.1, 0),
        (0.5, 0, 0), (1.5, 0.05, 0), (1.5, 0.1, 0), (0.5, 0.05, 0),
    ]
    _write_gmsh_quad8(mesh, points)
    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 0.2, "reject_below": 0.01}
    )
    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_quad8_scaled_jacobian"] < 0.2
    assert result["quad8_elements_below_warning"] == 1


def test_gmsh_quad8_quality_rejects_folded_surface_mapping(tmp_path):
    mesh = tmp_path / "folded-quad8.msh"
    corners = [(0, 0, 0), (-1, 1, 2), (2, 1, 1), (-2, 0, -1)]
    mids = [
        tuple((corners[0][i] + corners[1][i]) / 2 for i in range(3)),
        tuple((corners[1][i] + corners[2][i]) / 2 for i in range(3)),
        tuple((corners[2][i] + corners[3][i]) / 2 for i in range(3)),
        tuple((corners[3][i] + corners[0][i]) / 2 for i in range(3)),
    ]
    _write_gmsh_quad8(mesh, corners + mids)
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["folded_quad8_count"] == 1
    assert any("folded sampled surface mapping" in issue for issue in result["issues"])


def test_gmsh_quality_assessment_includes_quad8_in_mixed_surface_mesh(tmp_path):
    mesh = tmp_path / "mixed-tri-quad8.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0),
        (3, 0, 0), (4, 0, 0), (4, 1, 0), (3, 1, 0),
        (3.5, 0, 0), (4, 0.5, 0), (3.5, 1, 0), (3, 0.5, 0),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 2, "1 2 3"), (2, 16, "4 5 6 7 8 9 10 11")],
    )
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quality_assessment"] == "TRI3_QUAD8"
    assert result["quality_metrics_unavailable_element_types"] == []



# HEX27 quadratic hexahedral quality validation (Gmsh element type 12).
def _write_gmsh_hex27(path, points, connectivity=None):
    node_rows="\n".join(f"{i} {x} {y} {z}" for i,(x,y,z) in enumerate(points,1))
    if connectivity is None: connectivity=" ".join(str(i) for i in range(1,28))
    path.write_text("$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"+f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"+"$Elements\n1\n"+f"1 12 2 1 1 {connectivity}\n$EndElements\n",encoding="utf-8")


def _unit_hex27_points(offset=(0.0,0.0,0.0)):
    refs=((-1,-1,-1),(1,-1,-1),(1,1,-1),(-1,1,-1),(-1,-1,1),(1,-1,1),(1,1,1),(-1,1,1),
    (0,-1,-1),(1,0,-1),(0,1,-1),(-1,0,-1),(0,-1,1),(1,0,1),(0,1,1),(-1,0,1),
    (-1,-1,0),(1,-1,0),(1,1,0),(-1,1,0),(0,0,-1),(0,0,1),(0,-1,0),(1,0,0),(0,1,0),(-1,0,0),(0,0,0))
    return [((x+1)/2+offset[0],(y+1)/2+offset[1],(z+1)/2+offset[2]) for x,y,z in refs]


def test_gmsh_hex27_quality_reports_quadratic_tensor_jacobian_metrics(tmp_path):
    mesh=tmp_path/"unit-hex27.msh"; _write_gmsh_hex27(mesh,_unit_hex27_points())
    result=domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True and result["quality_gate"]=="PASS"
    assert result["hex27_count"]==1
    assert result["min_hex27_jacobian_determinant"]==pytest.approx(0.125,abs=1e-12)
    assert result["min_hex27_scaled_jacobian"]==pytest.approx(1.0,abs=1e-12)
    assert result["quality_assessment"]=="HEX27_only"
    assert result["quality_metrics_unavailable_element_types"]==[]


def test_gmsh_hex27_quality_rejects_inverted_mapping(tmp_path):
    mesh=tmp_path/"inverted-hex27.msh"; _write_gmsh_hex27(mesh,[(-x,y,z) for x,y,z in _unit_hex27_points()])
    result=domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False and result["quality_gate"]=="REJECT"
    assert result["inverted_hex27_count"]==1 and result["min_hex27_jacobian_determinant"]<0.0


def test_gmsh_hex27_quality_rejects_degenerate_mapping(tmp_path):
    mesh=tmp_path/"flat-hex27.msh"; _write_gmsh_hex27(mesh,[(x,y,0.0) for x,y,_ in _unit_hex27_points()])
    result=domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False and result["quality_gate"]=="REJECT"
    assert result["degenerate_hex27_count"]==1


def test_gmsh_hex27_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh=tmp_path/"warped-hex27-warning.msh"; points=_unit_hex27_points(); points[8]=(0.5,0.0,0.08)
    _write_gmsh_hex27(mesh,points)
    result=domain_validation.validate_gmsh_msh_file(mesh,quality_thresholds={"warn_below":1.0,"reject_below":0.1})
    assert result["ok"] is True and result["quality_gate"]=="WARN"
    assert result["min_hex27_scaled_jacobian"]<1.0 and result["hex27_elements_below_warning"]==1


def test_gmsh_quality_assessment_includes_hex27_in_mixed_volume_mesh(tmp_path):
    mesh=tmp_path/"mixed-tet4-hex27.msh"
    points=[(0,0,0),(1,0,0),(0,1,0),(0,0,1),*_unit_hex27_points(offset=(3.0,0.0,0.0))]
    _write_gmsh_mesh(mesh,points,[(1,4,"1 2 3 4"),(2,12," ".join(str(i) for i in range(5,32)))])
    result=domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True and result["quality_gate"]=="PASS"
    assert result["quality_assessment"]=="TET4_HEX27"
    assert result["quality_metrics_unavailable_element_types"]==[]


# HEX20 quadratic hexahedral quality validation (Gmsh element type 17).
def _write_gmsh_hex20(path, points, connectivity=None):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    if connectivity is None:
        connectivity = " ".join(str(index) for index in range(1, 21))
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 17 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_hex20_points(offset=(0.0, 0.0, 0.0)):
    base = [
        (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
        (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1),
        (0.5, 0, 0), (1, 0.5, 0), (0.5, 1, 0), (0, 0.5, 0),
        (0.5, 0, 1), (1, 0.5, 1), (0.5, 1, 1), (0, 0.5, 1),
        (0, 0, 0.5), (1, 0, 0.5), (1, 1, 0.5), (0, 1, 0.5),
    ]
    return [
        (x + offset[0], y + offset[1], z + offset[2])
        for x, y, z in base
    ]


def test_gmsh_hex20_quality_reports_quadratic_gauss_jacobian_metrics(tmp_path):
    mesh = tmp_path / "unit-hex20.msh"
    _write_gmsh_hex20(mesh, _unit_hex20_points())

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["hex20_count"] == 1
    assert result["min_hex20_jacobian_determinant"] == pytest.approx(0.125, abs=1e-12)
    assert result["min_hex20_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "HEX20_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_hex20_quality_rejects_inverted_mapping(tmp_path):
    mesh = tmp_path / "inverted-hex20.msh"
    points = [(-x, y, z) for x, y, z in _unit_hex20_points()]
    _write_gmsh_hex20(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["inverted_hex20_count"] == 1
    assert result["min_hex20_jacobian_determinant"] < 0.0
    assert any("negative sampled Jacobian determinant" in issue for issue in result["issues"])


def test_gmsh_hex20_quality_rejects_degenerate_mapping(tmp_path):
    mesh = tmp_path / "flat-hex20.msh"
    points = [(x, y, 0.0) for x, y, _ in _unit_hex20_points()]
    _write_gmsh_hex20(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_hex20_count"] == 1


def test_gmsh_hex20_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh = tmp_path / "warped-hex20-warning.msh"
    points = _unit_hex20_points()
    points[8] = (0.5, 0.0, 0.08)
    _write_gmsh_hex20(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 1.0, "reject_below": 0.1}
    )

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_hex20_scaled_jacobian"] < 1.0
    assert result["hex20_elements_below_warning"] == 1


def test_gmsh_quality_assessment_includes_hex20_in_mixed_volume_mesh(tmp_path):
    mesh = tmp_path / "mixed-tet-hex20.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1),
        *_unit_hex20_points(offset=(3.0, 0.0, 0.0)),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 4, "1 2 3 4"), (2, 17, " ".join(str(index) for index in range(5, 25)))],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quality_assessment"] == "TET4_HEX20"
    assert result["quality_metrics_unavailable_element_types"] == []



# TET20 cubic tetrahedral quality validation (Gmsh element type 29).
def _write_gmsh_tet20(path, points, connectivity=None):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    if connectivity is None:
        connectivity = " ".join(str(index) for index in range(1, 21))
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 29 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_tet20_points(offset=(0.0, 0.0, 0.0)):
    corners = [(0,0,0),(1,0,0),(0,1,0),(0,0,1)]
    edges = ((0,1),(1,2),(2,0),(3,0),(3,2),(3,1))
    points = list(corners)
    for first, second in edges:
        a, b = corners[first], corners[second]
        points.extend([
            tuple((2*a[k]+b[k])/3 for k in range(3)),
            tuple((a[k]+2*b[k])/3 for k in range(3)),
        ])
    faces = ((0,2,1),(0,1,3),(0,3,2),(3,1,2))
    for face in faces:
        points.append(tuple(sum(corners[index][axis] for index in face)/3 for axis in range(3)))
    return [
        (x+offset[0], y+offset[1], z+offset[2])
        for x,y,z in points
    ]


def test_gmsh_tet20_quality_reports_cubic_lagrange_jacobian_metrics(tmp_path):
    mesh = tmp_path / "unit-tet20.msh"
    _write_gmsh_tet20(mesh, _unit_tet20_points())
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["tet20_count"] == 1
    assert result["min_tet20_jacobian_determinant"] == pytest.approx(1.0, abs=1e-12)
    assert result["min_tet20_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "TET20_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_tet20_quality_rejects_inverted_mapping(tmp_path):
    mesh = tmp_path / "inverted-tet20.msh"
    points = [(-x,y,z) for x,y,z in _unit_tet20_points()]
    _write_gmsh_tet20(mesh, points)
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["inverted_tet20_count"] == 1
    assert result["min_tet20_jacobian_determinant"] < 0.0


def test_gmsh_tet20_quality_rejects_degenerate_mapping(tmp_path):
    mesh = tmp_path / "flat-tet20.msh"
    points = [(x,y,0.0) for x,y,_ in _unit_tet20_points()]
    _write_gmsh_tet20(mesh, points)
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_tet20_count"] == 1


def test_gmsh_tet20_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh = tmp_path / "warped-tet20-warning.msh"
    points = _unit_tet20_points()
    points[4] = (points[4][0], points[4][1], points[4][2] + 0.08)
    _write_gmsh_tet20(mesh, points)
    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 1.0, "reject_below": 0.1}
    )
    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_tet20_scaled_jacobian"] < 1.0
    assert result["tet20_elements_below_warning"] == 1


def test_gmsh_quality_assessment_includes_tet20_in_mixed_volume_mesh(tmp_path):
    mesh = tmp_path / "mixed-tet4-tet20.msh"
    points = [
        (0,0,0),(1,0,0),(0,1,0),(0,0,1),
        *_unit_tet20_points(offset=(3.0,0.0,0.0)),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1,4,"1 2 3 4"),(2,29," ".join(str(index) for index in range(5,25)))],
    )
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quality_assessment"] == "TET4_TET20"
    assert result["quality_metrics_unavailable_element_types"] == []


# TET10 quadratic tetrahedral quality validation (Gmsh element type 11).
def _write_gmsh_tet10(path, points, connectivity=None):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    if connectivity is None:
        connectivity = " ".join(str(index) for index in range(1, 11))
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 11 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_tet10_points(offset=(0.0, 0.0, 0.0)):
    base = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1),
        (0.5, 0, 0), (0.5, 0.5, 0), (0, 0.5, 0),
        (0, 0, 0.5), (0, 0.5, 0.5), (0.5, 0, 0.5),
    ]
    return [
        (x + offset[0], y + offset[1], z + offset[2])
        for x, y, z in base
    ]


def test_gmsh_tet10_quality_reports_quadratic_gauss_jacobian_metrics(tmp_path):
    mesh = tmp_path / "unit-tet10.msh"
    _write_gmsh_tet10(mesh, _unit_tet10_points())

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["tet10_count"] == 1
    assert result["min_tet10_jacobian_determinant"] == pytest.approx(1.0, abs=1e-12)
    assert result["min_tet10_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "TET10_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_tet10_quality_rejects_inverted_mapping(tmp_path):
    mesh = tmp_path / "inverted-tet10.msh"
    points = [(-x, y, z) for x, y, z in _unit_tet10_points()]
    _write_gmsh_tet10(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["inverted_tet10_count"] == 1
    assert result["min_tet10_jacobian_determinant"] < 0.0
    assert any("negative sampled Jacobian determinant" in issue for issue in result["issues"])


def test_gmsh_tet10_quality_rejects_degenerate_mapping(tmp_path):
    mesh = tmp_path / "flat-tet10.msh"
    points = [(x, y, 0.0) for x, y, _ in _unit_tet10_points()]
    _write_gmsh_tet10(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_tet10_count"] == 1


def test_gmsh_tet10_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh = tmp_path / "warped-tet10-warning.msh"
    points = _unit_tet10_points()
    points[4] = (0.5, 0.0, 0.12)
    _write_gmsh_tet10(mesh, points)

    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 1.0, "reject_below": 0.1}
    )

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_tet10_scaled_jacobian"] < 1.0
    assert result["tet10_elements_below_warning"] == 1


def test_gmsh_quality_assessment_includes_tet10_in_mixed_volume_mesh(tmp_path):
    mesh = tmp_path / "mixed-tet4-tet10.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1),
        *_unit_tet10_points(offset=(3.0, 0.0, 0.0)),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 4, "1 2 3 4"), (2, 11, " ".join(str(index) for index in range(5, 15)))],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quality_assessment"] == "TET4_TET10"
    assert result["quality_metrics_unavailable_element_types"] == []


# PYRAMID13 remains connectivity-checked but quality-unavailable until its
# Gmsh reference mapping can be evaluated with verified shape functions.
def test_gmsh_pyramid13_is_explicitly_reported_as_quality_unsupported(tmp_path):
    mesh = tmp_path / "pyramid13.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0.5, 0.5, 1),
        (0.5, 0, 0), (0, 0.5, 0), (0.5, 0.5, 0), (1, 0.5, 0),
        (0.75, 0.25, 0.5), (0.5, 0.5, 0.5), (0.25, 0.75, 0.5),
        (0.25, 0.25, 0.5),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 19, " ".join(str(index) for index in range(1, 14)))],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["element_type_counts"]["19"] == 1
    assert result["quality_assessment"] == "connectivity_only"
    assert result["quality_metrics_unavailable_element_types"] == [19]
    assert any("not quality-assessed" in warning for warning in result["warnings"])


def test_gmsh_tri6_quadratic_surface_jacobian_is_assessed(tmp_path):
    mesh = tmp_path / "tri6.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0),
        (0.5, 0, 0), (0.5, 0.5, 0), (0, 0.5, 0),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 9, " ".join(str(index) for index in range(1, 7)))],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quality_assessment"] == "TRI6_only"
    assert result["quality_metrics_unavailable_element_types"] == []
    assert result["tri6_count"] == 1
    assert result["min_tri6_surface_jacobian"] == pytest.approx(1.0)
    assert result["min_tri6_scaled_jacobian"] == pytest.approx(1.0)
    assert result["folded_tri6_count"] == 0
    assert result["degenerate_tri6_count"] == 0


def test_gmsh_tri6_degenerate_surface_is_rejected(tmp_path):
    mesh = tmp_path / "tri6_degenerate.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (2, 0, 0),
        (0.5, 0, 0), (1.5, 0, 0), (1, 0, 0),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 9, " ".join(str(index) for index in range(1, 7)))],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_tri6_count"] == 1
    assert any("TRI6 element 1" in issue and "near-zero" in issue for issue in result["issues"])


def test_gmsh_tri6_sampled_normal_reversal_is_rejected(tmp_path):
    mesh = tmp_path / "tri6_folded.msh"
    # Move the (0-1) midside node across the reference edge enough to make
    # the quadratic mapping's signed normal change sign over the sample set.
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0),
        (0.5, 1.0, 0), (0.5, 0.5, 0), (0, 0.5, 0),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 9, " ".join(str(index) for index in range(1, 7)))],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["folded_tri6_count"] == 1
    assert any("normal reversal" in issue for issue in result["issues"])


# PRISM15 is connectivity-checked but quality-unavailable until its
# Gmsh serendipity-prism mapping is independently verified.
def test_gmsh_prism15_is_explicitly_reported_as_quality_unsupported(tmp_path):
    mesh = tmp_path / "prism15.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0),
        (0, 0, 1), (1, 0, 1), (0, 1, 1),
        (0.5, 0, 0), (0, 0, 0.5), (0, 0.5, 0),
        (0.5, 0.5, 0), (1, 0, 0.5), (0, 1, 0.5),
        (0.5, 0, 1), (0, 0.5, 1), (0.5, 0.5, 1),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 18, " ".join(str(index) for index in range(1, 16)))],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["element_type_counts"]["18"] == 1
    assert result["quality_assessment"] == "connectivity_only"
    assert result["quality_metrics_unavailable_element_types"] == [18]
    assert any("not quality-assessed" in warning for warning in result["warnings"])


# PYRAMID14 includes the quadrilateral base-face center; quality remains
# unsupported until its Gmsh reference mapping is independently verified.
def test_gmsh_pyramid14_is_explicitly_reported_as_quality_unsupported(tmp_path):
    mesh = tmp_path / "pyramid14.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0.5, 0.5, 1),
        (0.5, 0, 0), (0, 0.5, 0), (0.25, 0.25, 0.5), (1, 0.5, 0),
        (0.75, 0.25, 0.5), (0.5, 1, 0), (0.75, 0.75, 0.5),
        (0.25, 0.75, 0.5), (0.5, 0.5, 0),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1, 14, " ".join(str(index) for index in range(1, 15)))],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["element_type_counts"]["14"] == 1
    assert result["quality_assessment"] == "connectivity_only"
    assert result["quality_metrics_unavailable_element_types"] == [14]
    assert any("not quality-assessed" in warning for warning in result["warnings"])


# PRISM18 quadratic prism quality validation (Gmsh element type 13).
def _write_gmsh_prism18(path, points, connectivity=None):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    if connectivity is None:
        connectivity = " ".join(str(index) for index in range(1, 19))
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        f"1 13 2 1 1 {connectivity}\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_prism18_points(offset=(0.0, 0.0, 0.0)):
    base = [
        (0,0,0),(1,0,0),(0,1,0),(0,0,1),(1,0,1),(0,1,1),
        (0.5,0,0),(0.5,0.5,0),(0,0.5,0),
        (0.5,0,1),(0.5,0.5,1),(0,0.5,1),
        (0,0,0.5),(1,0,0.5),(0,1,0.5),
        (0.5,0,0.5),(0.5,0.5,0.5),(0,0.5,0.5),
    ]
    return [
        (x+offset[0], y+offset[1], z+offset[2])
        for x,y,z in base
    ]


def test_gmsh_prism18_quality_reports_quadratic_jacobian_metrics(tmp_path):
    mesh = tmp_path / "unit-prism18.msh"
    _write_gmsh_prism18(mesh, _unit_prism18_points())
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["prism18_count"] == 1
    assert result["min_prism18_jacobian_determinant"] == pytest.approx(0.5, abs=1e-12)
    assert result["min_prism18_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "PRISM18_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_prism18_quality_rejects_inverted_mapping(tmp_path):
    mesh = tmp_path / "inverted-prism18.msh"
    points = [(-x,y,z) for x,y,z in _unit_prism18_points()]
    _write_gmsh_prism18(mesh, points)
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["inverted_prism18_count"] == 1
    assert result["min_prism18_jacobian_determinant"] < 0.0


def test_gmsh_prism18_quality_rejects_degenerate_mapping(tmp_path):
    mesh = tmp_path / "flat-prism18.msh"
    points = [(x,y,0.0) for x,y,_ in _unit_prism18_points()]
    _write_gmsh_prism18(mesh, points)
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_prism18_count"] == 1


def test_gmsh_prism18_quality_gate_warns_on_low_scaled_jacobian(tmp_path):
    mesh = tmp_path / "warped-prism18-warning.msh"
    points = _unit_prism18_points()
    points[6] = (0.5,0.0,0.08)
    _write_gmsh_prism18(mesh, points)
    result = domain_validation.validate_gmsh_msh_file(
        mesh, quality_thresholds={"warn_below": 1.0, "reject_below": 0.1}
    )
    assert result["ok"] is True
    assert result["quality_gate"] == "WARN"
    assert result["min_prism18_scaled_jacobian"] < 1.0
    assert result["prism18_elements_below_warning"] == 1


def test_gmsh_quality_assessment_includes_prism18_in_mixed_volume_mesh(tmp_path):
    mesh = tmp_path / "mixed-tet4-prism18.msh"
    points = [
        (0,0,0),(1,0,0),(0,1,0),(0,0,1),
        *_unit_prism18_points(offset=(3.0,0.0,0.0)),
    ]
    _write_gmsh_mesh(
        mesh, points,
        [(1,4,"1 2 3 4"),(2,13," ".join(str(i) for i in range(5,23)))],
    )
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quality_assessment"] == "TET4_PRISM18"
    assert result["quality_metrics_unavailable_element_types"] == []


# QUAD9 complete quadratic surface quality validation (Gmsh element type 10).
def _write_gmsh_quad9(path, points):
    node_rows = "\n".join(
        f"{index} {x} {y} {z}" for index, (x, y, z) in enumerate(points, 1)
    )
    path.write_text(
        "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"
        f"$Nodes\n{len(points)}\n{node_rows}\n$EndNodes\n"
        "$Elements\n1\n"
        "1 10 2 1 1 1 2 3 4 5 6 7 8 9\n"
        "$EndElements\n",
        encoding="utf-8",
    )


def _unit_quad9_points():
    return [
        (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
        (0.5, 0, 0), (1, 0.5, 0), (0.5, 1, 0), (0, 0.5, 0),
        (0.5, 0.5, 0),
    ]


def test_gmsh_quad9_quality_reports_complete_quadratic_surface_jacobian(tmp_path):
    mesh = tmp_path / "unit-quad9.msh"
    _write_gmsh_quad9(mesh, _unit_quad9_points())
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is True
    assert result["quality_gate"] == "PASS"
    assert result["quad9_count"] == 1
    assert result["min_quad9_surface_jacobian"] == pytest.approx(0.25, abs=1e-12)
    assert result["min_quad9_scaled_jacobian"] == pytest.approx(1.0, abs=1e-12)
    assert result["quality_assessment"] == "QUAD9_only"
    assert result["quality_metrics_unavailable_element_types"] == []


def test_gmsh_quad9_quality_rejects_degenerate_surface_mapping(tmp_path):
    mesh = tmp_path / "degenerate-quad9.msh"
    _write_gmsh_quad9(mesh, [(float(i), 0.0, 0.0) for i in range(9)])
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["degenerate_quad9_count"] == 1


def test_gmsh_quad9_quality_rejects_sampled_normal_reversal(tmp_path):
    mesh = tmp_path / "folded-quad9.msh"
    corners = [(0, 0, 0), (-1, 1, 2), (2, 1, 1), (-2, 0, -1)]
    mids = [
        tuple((corners[0][i] + corners[1][i]) / 2 for i in range(3)),
        tuple((corners[1][i] + corners[2][i]) / 2 for i in range(3)),
        tuple((corners[2][i] + corners[3][i]) / 2 for i in range(3)),
        tuple((corners[3][i] + corners[0][i]) / 2 for i in range(3)),
    ]
    center = tuple(sum(point[i] for point in corners) / 4 for i in range(3))
    _write_gmsh_quad9(mesh, corners + mids + [center])
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["ok"] is False
    assert result["quality_gate"] == "REJECT"
    assert result["folded_quad9_count"] == 1
    assert any("folded sampled surface mapping" in issue for issue in result["issues"])


def test_gmsh_surface_topology_connects_adjacent_quad4_elements(tmp_path):
    mesh = tmp_path / "adjacent-quad4.msh"
    _write_gmsh_mesh(
        mesh,
        [
            (0, 0, 0), (1, 0, 0), (2, 0, 0),
            (0, 1, 0), (1, 1, 0), (2, 1, 0),
        ],
        [(1, 3, "1 2 5 4"), (2, 3, "2 3 6 5")],
    )
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["surface_boundary_edge_count"] == 6
    assert result["surface_nonmanifold_edge_count"] == 0
    assert result["surface_connected_component_count"] == 1
    assert "QUAD4" in result["surface_topology_element_types"]


def test_gmsh_surface_topology_matches_quadratic_quad8_quad9_shared_edge(tmp_path):
    mesh = tmp_path / "mixed-quad8-quad9.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
        (0.5, 0, 0), (1, 0.5, 0), (0.5, 1, 0), (0, 0.5, 0),
        (2, 0, 0), (2, 1, 0),
        (1.5, 0, 0), (2, 0.5, 0), (1.5, 1, 0), (1.5, 0.5, 0),
    ]
    _write_gmsh_mesh(
        mesh,
        points,
        [
            (1, 16, "1 2 3 4 5 6 7 8"),
            (2, 10, "2 9 10 3 11 12 13 6 14"),
        ],
    )
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["surface_boundary_edge_count"] == 6
    assert result["surface_nonmanifold_edge_count"] == 0
    assert result["surface_connected_component_count"] == 1
    assert "QUAD8" in result["surface_topology_element_types"]
    assert "QUAD9" in result["surface_topology_element_types"]


def test_gmsh_surface_topology_detects_nonmanifold_tri6_edge_with_midside_node(tmp_path):
    mesh = tmp_path / "nonmanifold-tri6.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0), (0.5, 0, 0),
        (0, -1, 0), (0, 0, 1),
        (0, 0.5, 0), (0.5, 0.5, 0),
        (0, -0.5, 0), (0.5, -0.5, 0),
        (0, 0, 0.5), (0.5, 0, 0.5),
    ]
    _write_gmsh_mesh(
        mesh,
        points,
        [
            (1, 9, "1 2 3 4 8 7"),
            (2, 9, "2 1 5 4 9 10"),
            (3, 9, "1 2 6 4 12 11"),
        ],
    )
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["surface_nonmanifold_edge_count"] == 1
    assert result["surface_connected_component_count"] == 1
    assert any("non-manifold edge" in issue for issue in result["issues"])

# High-order tetrahedral topology: complete face-node identity for TET10/TET20.
def _write_adjacent_high_order_tetrahedra(path, element_type, reference_points):
    physical_tetrahedra = [
        ((0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)),
        ((0, 0, 0), (0, 1, 0), (1, 0, 0), (0, 0, -1)),
    ]
    node_ids = {}
    points = []
    element_rows = []
    for element_index, corners in enumerate(physical_tetrahedra, 1):
        connectivity = []
        for x, y, z in reference_points:
            point = tuple(
                corners[0][axis]
                + x * (corners[1][axis] - corners[0][axis])
                + y * (corners[2][axis] - corners[0][axis])
                + z * (corners[3][axis] - corners[0][axis])
                for axis in range(3)
            )
            key = tuple(round(value, 10) for value in point)
            if key not in node_ids:
                node_ids[key] = len(points) + 1
                points.append(point)
            connectivity.append(node_ids[key])
        element_rows.append((element_index, element_type, " ".join(map(str, connectivity))))
    _write_gmsh_mesh(path, points, element_rows)


def test_gmsh_tet10_topology_matches_shared_face_including_all_midside_nodes(tmp_path):
    mesh = tmp_path / "adjacent-tet10.msh"
    _write_adjacent_high_order_tetrahedra(mesh, 11, _unit_tet10_points())
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["tetra_volume_boundary_face_count"] == 6
    assert result["tetra_volume_nonmanifold_face_count"] == 0
    assert result["tetra_volume_connected_component_count"] == 1
    assert result["tetra_topology_element_types"] == ["TET4", "TET10", "TET20"]


def test_gmsh_tet20_topology_matches_shared_face_including_edge_and_face_nodes(tmp_path):
    mesh = tmp_path / "adjacent-tet20.msh"
    _write_adjacent_high_order_tetrahedra(mesh, 29, _unit_tet20_points())
    result = domain_validation.validate_gmsh_msh_file(mesh)
    assert result["tetra_volume_boundary_face_count"] == 6
    assert result["tetra_volume_nonmanifold_face_count"] == 0
    assert result["tetra_volume_connected_component_count"] == 1



# HEX20/HEX27 volume topology must match shared faces by corner, edge, and face nodes.
def _write_adjacent_high_order_hexes(path, element_type, points_factory, *, split_shared_face_nodes=False):
    points = []
    point_ids = {}
    elements = []
    shared_face_edge_local_indices = {11, 15, 16, 19}
    if element_type == 12:
        shared_face_edge_local_indices.add(25)

    for element_index, offset in enumerate(((0.0, 0.0, 0.0), (1.0, 0.0, 0.0))):
        connectivity = []
        for local_index, (x, y, z) in enumerate(points_factory(offset=offset)):
            key = (round(x, 9), round(y, 9), round(z, 9))
            split_node = (
                split_shared_face_nodes
                and element_index == 1
                and local_index in shared_face_edge_local_indices
            )
            if key not in point_ids or split_node:
                point_ids[key] = len(points) + 1
                points.append((x, y, z))
            connectivity.append(point_ids[key])
        elements.append((
            element_index + 1,
            element_type,
            " ".join(str(node_id) for node_id in connectivity),
        ))

    _write_gmsh_mesh(path, points, elements)


@pytest.mark.parametrize(
    ("element_type", "points_factory", "expected_type"),
    [
        (17, _unit_hex20_points, "HEX20"),
        (12, _unit_hex27_points, "HEX27"),
    ],
)
def test_gmsh_high_order_hex_topology_matches_shared_face_including_all_face_nodes(
    tmp_path, element_type, points_factory, expected_type
):
    mesh = tmp_path / f"adjacent-{expected_type.lower()}.msh"
    _write_adjacent_high_order_hexes(mesh, element_type, points_factory)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["hex_volume_boundary_face_count"] == 10
    assert result["hex_volume_nonmanifold_face_count"] == 0
    assert result["hex_volume_connected_component_count"] == 1
    assert result["hex_topology_element_types"] == ["HEX8", "HEX20", "HEX27"]


@pytest.mark.parametrize(
    ("element_type", "points_factory"),
    [
        (17, _unit_hex20_points),
        (12, _unit_hex27_points),
    ],
)
def test_gmsh_high_order_hex_topology_does_not_merge_faces_with_different_high_order_nodes(
    tmp_path, element_type, points_factory
):
    mesh = tmp_path / f"split-face-{element_type}.msh"
    _write_adjacent_high_order_hexes(
        mesh, element_type, points_factory, split_shared_face_nodes=True
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["hex_volume_boundary_face_count"] == 12
    assert result["hex_volume_nonmanifold_face_count"] == 0
    assert result["hex_volume_connected_component_count"] == 2


# PRISM6/PRISM18 volume topology: adjacent wedges share one quadrilateral side.
def _write_adjacent_prisms(path, element_type, *, split_shared_face_nodes=False):
    points = []
    point_ids = {}
    elements = []
    local_points = (
        _unit_prism_points()
        if element_type == 6
        else _unit_prism18_points()
    )
    shared_face_local_indices = {8, 12, 14, 17}
    for element_index in range(2):
        connectivity = []
        for local_index, (x, y, z) in enumerate(local_points):
            if element_index == 0:
                mapped = (x, y, z)
            else:
                # Adjacent triangle: (1,0), (1,1), (0,1), sharing edge 1-2.
                mapped = (1.0 - y, x + y, z)
            key = tuple(round(value, 9) for value in mapped)
            split_node = (
                split_shared_face_nodes
                and element_index == 1
                and local_index in shared_face_local_indices
            )
            if key not in point_ids or split_node:
                point_ids[key] = len(points) + 1
                points.append(mapped)
            connectivity.append(point_ids[key])
        elements.append((
            element_index + 1,
            element_type,
            " ".join(str(node_id) for node_id in connectivity),
        ))
    _write_gmsh_mesh(path, points, elements)


@pytest.mark.parametrize(
    ("element_type", "expected_type"),
    [(6, "PRISM6"), (13, "PRISM18")],
)
def test_gmsh_prism_topology_matches_shared_quad_face_including_high_order_nodes(
    tmp_path, element_type, expected_type
):
    mesh = tmp_path / f"adjacent-{expected_type.lower()}.msh"
    _write_adjacent_prisms(mesh, element_type)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["prism_volume_boundary_face_count"] == 8
    assert result["prism_volume_nonmanifold_face_count"] == 0
    assert result["prism_volume_connected_component_count"] == 1
    assert result["prism_topology_element_types"] == ["PRISM6", "PRISM18"]


def test_gmsh_prism18_topology_does_not_merge_quad_face_with_different_high_order_nodes(
    tmp_path,
):
    mesh = tmp_path / "split-prism18-shared-face.msh"
    _write_adjacent_prisms(mesh, 13, split_shared_face_nodes=True)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["prism_volume_boundary_face_count"] == 10
    assert result["prism_volume_nonmanifold_face_count"] == 0
    assert result["prism_volume_connected_component_count"] == 2


# PYRAMID5 topology: validate shared quadrilateral bases and triangular side faces.
def _write_adjacent_pyramids(path, shared_face):
    if shared_face == "quad":
        points = [
            (0,0,0),(1,0,0),(1,1,0),(0,1,0),
            (0.5,0.5,1),(0.5,0.5,-1),
        ]
        connectivity = ("1 2 3 4 5", "1 2 3 4 6")
    elif shared_face == "triangle":
        points = [
            (0,0,0),(1,0,0),(1,1,0),(0,1,0),(0.5,0.5,1),
            (1,-1,0),(0,-1,0),
        ]
        connectivity = ("1 2 3 4 5", "1 2 6 7 5")
    else:
        raise ValueError("unsupported shared face")
    elements = [
        (1, 7, connectivity[0]),
        (2, 7, connectivity[1]),
    ]
    _write_gmsh_mesh(path, points, elements)


@pytest.mark.parametrize("shared_face", ["quad", "triangle"])
def test_gmsh_pyramid5_topology_matches_shared_faces(tmp_path, shared_face):
    mesh = tmp_path / f"adjacent-pyramid5-{shared_face}.msh"
    _write_adjacent_pyramids(mesh, shared_face)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["pyramid_topology_element_types"] == ["PYRAMID5"]
    assert result["pyramid_volume_boundary_face_count"] == 8
    assert result["pyramid_volume_nonmanifold_face_count"] == 0
    assert result["pyramid_volume_connected_component_count"] == 1


# Unified volume topology connects conforming faces across element families.
def test_gmsh_mixed_tetrahedron_pyramid_shared_triangular_face(tmp_path):
    mesh = tmp_path / "mixed-tet4-pyramid5-shared-triangle.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0.5, 0.5, 1), (0.5, 0.5, -1),
        (1, -1, 0), (0, -1, 0),
    ]
    _write_gmsh_mesh(
        mesh,
        points,
        [
            (1, 4, "1 2 4 3"),
            (2, 7, "1 6 5 2 3"),
        ],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["mixed_volume_topology_element_types"] == [
        "TET4", "TET10", "TET20", "HEX8", "HEX20", "HEX27",
        "PRISM6", "PRISM18", "PYRAMID5",
    ]
    assert result["mixed_volume_boundary_face_count"] == 7
    assert result["mixed_volume_nonmanifold_face_count"] == 0
    assert result["mixed_volume_connected_component_count"] == 1
    assert result["tetra_volume_connected_component_count"] == 1
    assert result["pyramid_volume_connected_component_count"] == 1



def _append_high_order_element(points, coordinate_ids, element_type, corners, edges, face_centres=()):
    def node_id(point):
        key = tuple(round(value, 9) for value in point)
        if key not in coordinate_ids:
            coordinate_ids[key] = len(points) + 1
            points.append(point)
        return coordinate_ids[key]

    connectivity = [node_id(point) for point in corners]
    for first, second in edges:
        connectivity.append(node_id(tuple(
            (corners[first][axis] + corners[second][axis]) / 2.0
            for axis in range(3)
        )))
    for face in face_centres:
        connectivity.append(node_id(tuple(
            sum(corners[index][axis] for index in face) / len(face)
            for axis in range(3)
        )))
    return (element_type, " ".join(str(value) for value in connectivity))


def _write_mixed_high_order_tet10_prism18(path):
    points = []
    coordinate_ids = {}
    tet_corners = [(0,0,0), (0,1,0), (1,0,0), (0,0,-1)]
    tet_edges = ((0,1),(1,2),(2,0),(3,0),(3,2),(3,1))
    tet = _append_high_order_element(points, coordinate_ids, 11, tet_corners, tet_edges)

    prism_corners = [(0,0,0),(1,0,0),(0,1,0),(0,0,1),(1,0,1),(0,1,1)]
    prism_edges = ((0,1),(1,2),(2,0),(3,4),(4,5),(5,3),(0,3),(1,4),(2,5))
    prism_faces = ((0,1,4,3),(1,2,5,4),(2,0,3,5))
    prism = _append_high_order_element(points, coordinate_ids, 13, prism_corners, prism_edges, prism_faces)
    _write_gmsh_mesh(path, points, [(1, tet[0], tet[1]), (2, prism[0], prism[1])])


def _write_mixed_high_order_hex27_prism18(path):
    points = []
    coordinate_ids = {}
    # Positive-orientation HEX27 occupying y >= 0.
    hex_corners = [
        (0,0,0),(1,0,0),(1,1,0),(0,1,0),
        (0,0,1),(1,0,1),(1,1,1),(0,1,1),
    ]
    hex_edges = (
        (0,1),(1,2),(2,3),(3,0),(4,5),(5,6),
        (6,7),(7,4),(0,4),(1,5),(2,6),(3,7),
    )
    hex_faces = (
        (0,1,2,3),(4,5,6,7),(0,1,5,4),
        (1,2,6,5),(2,3,7,6),(0,3,7,4),
    )
    hexahedron = _append_high_order_element(points, coordinate_ids, 12, hex_corners, hex_edges, hex_faces)

    # Positive-orientation PRISM18 occupying y <= 0 and sharing y=0 face.
    prism_corners = [(0,0,0),(0,-1,0),(1,0,0),(0,0,1),(0,-1,1),(1,0,1)]
    prism_edges = ((0,1),(1,2),(2,0),(3,4),(4,5),(5,3),(0,3),(1,4),(2,5))
    prism_faces = ((0,1,4,3),(1,2,5,4),(2,0,3,5))
    prism = _append_high_order_element(points, coordinate_ids, 13, prism_corners, prism_edges, prism_faces)
    # Gmsh HEX27 has one volume-centre node after its six face centres.
    centre = tuple(sum(point[axis] for point in hex_corners) / 8.0 for axis in range(3))
    if tuple(round(value, 9) for value in centre) not in coordinate_ids:
        coordinate_ids[tuple(round(value, 9) for value in centre)] = len(points) + 1
        points.append(centre)
    hex_connectivity = hexahedron[1] + " " + str(coordinate_ids[tuple(round(value, 9) for value in centre)])
    _write_gmsh_mesh(path, points, [(1, hexahedron[0], hex_connectivity), (2, prism[0], prism[1])])


def test_gmsh_mixed_tet10_prism18_matches_shared_high_order_triangle(tmp_path):
    mesh = tmp_path / "mixed-tet10-prism18-shared-triangle.msh"
    _write_mixed_high_order_tet10_prism18(mesh)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True

    assert result["mixed_volume_boundary_face_count"] == 7
    assert result["mixed_volume_nonmanifold_face_count"] == 0
    assert result["mixed_volume_connected_component_count"] == 1


def test_gmsh_mixed_hex27_prism18_matches_shared_high_order_quad(tmp_path):
    mesh = tmp_path / "mixed-hex27-prism18-shared-quad.msh"
    _write_mixed_high_order_hex27_prism18(mesh)

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True

    assert result["mixed_volume_boundary_face_count"] == 9
    assert result["mixed_volume_nonmanifold_face_count"] == 0
    assert result["mixed_volume_connected_component_count"] == 1



def test_gmsh_high_order_element_rejects_missing_midside_node(tmp_path):
    mesh = tmp_path / "tet10-missing-midside-node.msh"
    points = [
        (0,0,0),(1,0,0),(0,1,0),(0,0,1),
        (0.5,0,0),(0.5,0.5,0),(0,0.5,0),
        (0,0,0.5),(0.5,0,0.5),(0,0.5,0.5),
    ]
    # Gmsh TET10 requires all ten corner/edge nodes; this row omits one.
    _write_gmsh_mesh(mesh, points, [(1, 11, "1 2 3 4 5 6 7 8 9")])

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert any("invalid node count" in issue for issue in result["issues"])


def test_gmsh_high_order_element_rejects_duplicate_face_node_ids(tmp_path):
    mesh = tmp_path / "tet10-duplicate-face-node.msh"
    points = [
        (0,0,0),(1,0,0),(0,1,0),(0,0,1),
        (0.5,0,0),(0.5,0.5,0),(0,0.5,0),
        (0,0,0.5),(0.5,0,0.5),(0,0.5,0.5),
    ]
    # Node 5 is repeated in place of the second edge node on the first face.
    _write_gmsh_mesh(mesh, points, [(1, 11, "1 2 3 4 5 5 7 8 9 10")])

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert any("connectivity contains duplicate node IDs" in issue for issue in result["issues"])


def test_gmsh_high_order_shared_face_rejects_midside_nodes_assigned_to_wrong_edges(tmp_path):
    mesh = tmp_path / "mixed-hex27-prism18-misassociated-face-edge-nodes.msh"
    _write_mixed_high_order_hex27_prism18(mesh)
    lines = mesh.read_text().splitlines()
    element_marker = lines.index("$Elements")
    rows_start = element_marker + 2
    hex_parts = lines[rows_start].split()
    # HEX27 face y=0 is local face 5. Swap two of its edge-node IDs while
    # retaining the exact same face-node set, simulating incorrect association.
    connectivity_start = 3 + int(hex_parts[2])
    connectivity = hex_parts[connectivity_start:]
    edge_pairs = ((3, 0), (0, 4), (4, 7), (7, 3))
    hex_edges = ((0,1),(1,2),(2,3),(3,0),(4,5),(5,6),
                 (6,7),(7,4),(0,4),(1,5),(2,6),(3,7))
    edge_positions = []
    for pair in edge_pairs:
        edge_positions.append(8 + next(i for i, edge in enumerate(hex_edges) if set(edge) == set(pair)))
    connectivity[edge_positions[0]], connectivity[edge_positions[1]] = (
        connectivity[edge_positions[1]], connectivity[edge_positions[0]]
    )
    hex_parts[connectivity_start:] = connectivity
    lines[rows_start] = " ".join(hex_parts)
    mesh.write_text("\n".join(lines) + "\n")

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is False
    assert result["high_order_face_conformity_error_count"] == 1
    assert any("inconsistent edge/face node associations" in issue for issue in result["issues"])


def test_gmsh_mixed_linear_and_quadratic_faces_are_not_merged(tmp_path):
    mesh = tmp_path / "mixed-hex8-prism18-incompatible-order.msh"
    points = []
    coordinate_ids = {}
    hex_corners = [
        (0,0,0),(1,0,0),(1,1,0),(0,1,0),
        (0,0,1),(1,0,1),(1,1,1),(0,1,1),
    ]
    hex_edges = (
        (0,1),(1,2),(2,3),(3,0),(4,5),(5,6),
        (6,7),(7,4),(0,4),(1,5),(2,6),(3,7),
    )
    hex_faces = (
        (0,1,2,3),(4,5,6,7),(0,1,5,4),
        (1,2,6,5),(2,3,7,6),(0,3,7,4),
    )
    hex27 = _append_high_order_element(points, coordinate_ids, 12, hex_corners, hex_edges, hex_faces)
    prism_corners = [(0,0,0),(0,-1,0),(1,0,0),(0,0,1),(0,-1,1),(1,0,1)]
    prism_edges = ((0,1),(1,2),(2,0),(3,4),(4,5),(5,3),(0,3),(1,4),(2,5))
    prism_faces = ((0,1,4,3),(1,2,5,4),(2,0,3,5))
    prism = _append_high_order_element(points, coordinate_ids, 13, prism_corners, prism_edges, prism_faces)
    # Use only HEX8 corner connectivity against the quadratic PRISM18 face.
    hex8_connectivity = " ".join(hex27[1].split()[:8])
    _write_gmsh_mesh(mesh, points, [(1, 5, hex8_connectivity), (2, prism[0], prism[1])])

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["ok"] is True
    assert result["mixed_volume_boundary_face_count"] == 11
    assert result["mixed_volume_nonmanifold_face_count"] == 0
    assert result["mixed_volume_connected_component_count"] == 2


def test_gmsh_mixed_volume_topology_keeps_disconnected_families_separate(tmp_path):
    mesh = tmp_path / "mixed-disconnected-tet4-pyramid5.msh"
    points = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1),
        (3, 0, 0), (4, 0, 0), (3.5, 1, 0), (3.5, 0.5, 1),
        (4, 1, 0), (3, 1, 0),
    ]
    _write_gmsh_mesh(
        mesh,
        points,
        [
            (1, 4, "1 2 3 4"),
            (2, 7, "5 6 9 10 8"),
        ],
    )

    result = domain_validation.validate_gmsh_msh_file(mesh)

    assert result["mixed_volume_boundary_face_count"] == 9
    assert result["mixed_volume_nonmanifold_face_count"] == 0
    assert result["mixed_volume_connected_component_count"] == 2
