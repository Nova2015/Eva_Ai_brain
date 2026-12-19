import hashlib
from pathlib import Path

import pytest

@pytest.fixture(autouse=True)
def _governance_db(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))


from src.data_governance import get_record, list_audit_events
from src.engineering import freecad_adapter


def _single_hex8_boundary_surface():
    from src.engineering.topology_optimization_3d import (
        build_topology_optimization_3d_boundary_surface,
    )

    return build_topology_optimization_3d_boundary_surface(
        {
            "analysis_type": "3D_solid",
            "element_type": "HEX8",
            "mesh": {"nx": 1, "ny": 1, "nz": 1, "domain_mm": [10, 20, 30]},
            "density_grid_z_y_x": [[[0.9]]],
        },
        density_threshold=0.5,
    )


def test_freecad_macro_builds_validated_faceted_solid_and_step_export(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    surface = _single_hex8_boundary_surface()
    manifest = freecad_adapter.build_freecad_macro(
        [
            {"op": "create_faceted_solid", "name": "TopologySolid", **surface},
            {"op": "export_step", "objects": ["TopologySolid"], "filename": "topology.step"},
        ],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
    )
    macro = Path(manifest["macro_path"]).read_text(encoding="utf-8")

    assert manifest["status"] == "prepared_for_review"
    assert manifest["execution_performed"] is False
    assert manifest["machine_start_allowed"] is False
    assert manifest["operations"][0]["op"] == "create_faceted_solid"
    assert manifest["operations"][0]["vertex_count"] == 8
    assert manifest["operations"][0]["triangle_count"] == 12
    assert "Part.makePolygon" in macro
    assert "Part.Face" in macro
    assert "Part.makeShell" in macro
    assert "Part.makeSolid" in macro
    assert "isClosed()" in macro
    assert "len(_eva_solid_TopologySolid.Solids) != 1" in macro
    assert "Part.export([doc.getObject(" in macro
    assert '"_eva_export.step"' in macro
    assert "topology.step" in macro


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("watertight", False, "watertight and manifold"),
        ("manifold", False, "watertight and manifold"),
        ("orientation", "inward", "outward orientation"),
        ("solid_component_count", 2, "exactly one connected"),
        ("surface_format", "unknown", "Unsupported topology boundary"),
        ("unit_system", "inch", "millimetres"),
    ],
)
def test_freecad_faceted_solid_rejects_untrusted_surface_metadata(
    tmp_path, monkeypatch, field, value, message
):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    surface = _single_hex8_boundary_surface()
    surface[field] = value
    with pytest.raises(ValueError, match=message):
        freecad_adapter.build_freecad_macro(
            [{"op": "create_faceted_solid", "name": "TopologySolid", **surface}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )


def test_freecad_faceted_solid_rejects_open_or_invalid_triangle_indices(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    surface = _single_hex8_boundary_surface()
    surface["triangles"] = surface["triangles"][:-1]
    with pytest.raises(ValueError, match="closed two-manifold"):
        freecad_adapter.build_freecad_macro(
            [{"op": "create_faceted_solid", "name": "TopologySolid", **surface}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )

    surface = _single_hex8_boundary_surface()
    surface["triangles"][0] = [0, 1, 999]
    with pytest.raises(ValueError, match="indices are invalid"):
        freecad_adapter.build_freecad_macro(
            [{"op": "create_faceted_solid", "name": "TopologySolid", **surface}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )


def test_freecad_faceted_solid_requires_explicit_owner_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    surface = _single_hex8_boundary_surface()
    with pytest.raises(PermissionError, match="Explicit approval"):
        freecad_adapter.build_freecad_macro(
            [{"op": "create_faceted_solid", "name": "TopologySolid", **surface}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=False,
        )



def test_freecad_macro_generation_is_structured_approved_and_not_executed(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    operations = [
        {"op": "create_box", "name": "Base", "length_mm": 100, "width_mm": 50, "height_mm": 2.5},
        {"op": "create_cylinder", "name": "Boss", "radius_mm": 5, "height_mm": 10,
         "position_mm": [10, 10, 2.5]},
        {"op": "boolean_cut", "name": "CutResult", "base": "Base", "tool": "Boss"},
    ]

    with pytest.raises(PermissionError, match="Explicit approval"):
        freecad_adapter.build_freecad_macro(
            operations, owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=False
        )

    manifest = freecad_adapter.build_freecad_macro(
        operations, document_name="Door_Trim", owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True
    )
    macro_path = Path(manifest["macro_path"])
    macro_text = macro_path.read_text(encoding="utf-8")
    assert manifest["status"] == "prepared_for_review"
    assert manifest["execution_performed"] is False
    assert manifest["machine_start_allowed"] is False
    assert manifest["created_by"] == "owner-1"
    assert hashlib.sha256(macro_path.read_bytes()).hexdigest() == manifest["sha256"]
    governed_macro = get_record(manifest["macro_data_id"])
    assert governed_macro["owner_id"] == "owner-1"
    assert governed_macro["workspace_id"] == "cad"
    assert governed_macro["sha256"] == manifest["sha256"]
    events = list_audit_events(manifest["macro_data_id"])
    assert events[-1]["action"] == "freecad_macro_prepared"
    assert "Part.makeBox" in macro_text
    assert "EVA_GEOMETRY_VALIDATION_OK:Base" in macro_text
    assert "_eva_expected_volume = 12500.0" in macro_text
    assert "abs(_eva_actual_volume - _eva_expected_volume)" in macro_text
    assert "Part.makeCylinder" in macro_text
    assert "Part::Cut" in macro_text
    assert "Import.export" not in macro_text
    assert "doc.saveAs" not in macro_text
    assert "import Import" not in macro_text
    assert "os.system" not in macro_text
    assert "subprocess" not in macro_text
    assert not (tmp_path / "engineering" / "exports" / "door_trim.step").exists()
    assert not (tmp_path / "engineering" / "exports" / "door_trim.FCStd").exists()




def test_freecad_macro_generation_validates_multiple_boxes_with_unique_variables(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(
        "EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering")
    )

    operations = [
        {
            "op": "create_box",
            "name": "Base",
            "length_mm": 100,
            "width_mm": 50,
            "height_mm": 2.5,
            "position_mm": [0, 0, 0],
        },
        {
            "op": "create_box",
            "name": "Rib",
            "length_mm": 20,
            "width_mm": 10,
            "height_mm": 3,
            "position_mm": [10, 20, 2.5],
        },
        {
            "op": "create_box",
            "name": "Boss",
            "length_mm": 5,
            "width_mm": 5,
            "height_mm": 4,
            "position_mm": [30, 40, 5.5],
        },
    ]

    manifest = freecad_adapter.build_freecad_macro(
        operations,
        document_name="Multi_Box_Test",
        owner_id="owner-1",
        workspace_id="cad",
        actor_id="owner-1",
        approved=True,
    )

    macro_text = Path(manifest["macro_path"]).read_text(encoding="utf-8")

    assert "EVA_GEOMETRY_VALIDATION_OK:Base" in macro_text
    assert "EVA_GEOMETRY_VALIDATION_OK:Rib" in macro_text
    assert "EVA_GEOMETRY_VALIDATION_OK:Boss" in macro_text

    assert "_eva_expected_volume = 12500.0" in macro_text
    assert "_eva_expected_volume_1 = 600.0" in macro_text
    assert "_eva_expected_volume_2 = 100.0" in macro_text

    assert "_eva_actual_volume = float(Base.Shape.Volume)" in macro_text
    assert "_eva_actual_volume_1 = float(Rib.Shape.Volume)" in macro_text
    assert "_eva_actual_volume_2 = float(Boss.Shape.Volume)" in macro_text

    expected_boxes = [
        ("", "Base", 100.0, 50.0, 2.5, 0.0, 0.0, 0.0),
        ("_1", "Rib", 20.0, 10.0, 3.0, 10.0, 20.0, 2.5),
        ("_2", "Boss", 5.0, 5.0, 4.0, 30.0, 40.0, 5.5),
    ]
    for suffix, name, xlen, ylen, zlen, xmin, ymin, zmin in expected_boxes:
        bbox = f"_eva_bbox{suffix}"
        assert f"{name}.Shape = Part.makeBox(" in macro_text
        assert f"App.Vector({xmin}, {ymin}, {zmin})" in macro_text
        for variable, attribute, expected in (
            ("xlength", "XLength", xlen),
            ("ylength", "YLength", ylen),
            ("zlength", "ZLength", zlen),
            ("xmin", "XMin", xmin),
            ("ymin", "YMin", ymin),
            ("zmin", "ZMin", zmin),
        ):
            actual = f"_eva_actual_{variable}{suffix}"
            assert f"{actual} = float({bbox}.{attribute})" in macro_text
            assert (
                f"abs({actual} - {expected}) > "
                f"max(1e-7, abs({expected}) * 1e-9)"
            ) in macro_text

        expected_bounds = [xlen, ylen, zlen, xmin, ymin, zmin]
        actual_bounds = [
            f"_eva_actual_{axis}{suffix}"
            for axis in ("xlength", "ylength", "zlength", "xmin", "ymin", "zmin")
        ]
        assert f":expected_bounds=' + repr({expected_bounds!r})" in macro_text
        actual_bounds_expr = "[" + ", ".join(actual_bounds) + "]"
        assert f":actual_bounds=' + repr({actual_bounds_expr})" in macro_text

    assert [
        (item["name"], item["position_mm"])
        for item in manifest["operations"]
    ] == [
        ("Base", [0.0, 0.0, 0.0]),
        ("Rib", [10.0, 20.0, 2.5]),
        ("Boss", [30.0, 40.0, 5.5]),
    ]

    assert manifest["execution_performed"] is False
    assert manifest["status"] == "prepared_for_review"
@pytest.mark.parametrize(
    "operation",
    [
        {"op": "execute_python", "code": "import os; os.remove('x')"},
        {"op": "create_box", "name": "Bad Name", "length_mm": 1, "width_mm": 1, "height_mm": 1},
        {"op": "create_box", "name": "Box", "length_mm": -1, "width_mm": 1, "height_mm": 1},
        {"op": "export_step", "objects": ["Unknown"], "filename": "part.step"},
        {"op": "save_document", "filename": "../../outside.FCStd"},
    ],
)

def test_freecad_macro_rejects_untrusted_or_invalid_operations(tmp_path, monkeypatch, operation):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    with pytest.raises(ValueError):
        freecad_adapter.build_freecad_macro(
            [operation], owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True
        )


def test_freecad_boolean_cut_requires_existing_objects_and_limits_operation_count(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    with pytest.raises(ValueError, match="earlier objects"):
        freecad_adapter.build_freecad_macro(
            [{"op": "boolean_cut", "name": "Cut", "base": "Base", "tool": "Tool"}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )
    with pytest.raises(ValueError, match="at most 100"):
        freecad_adapter.build_freecad_macro(
            [{"op": "create_box", "name": f"Box{i}", "length_mm": 1,
              "width_mm": 1, "height_mm": 1} for i in range(101)],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )



def test_auth_dependency_rejects_missing_and_invalid_bearer_credentials(monkeypatch):
    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials
    from src import auth_dependency

    with pytest.raises(HTTPException) as missing:
        auth_dependency.get_user_id(None)
    assert missing.value.status_code == 401

    monkeypatch.setenv("SECRET_KEY", "test-secret")
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="invalid"
    )
    with pytest.raises(HTTPException) as invalid:
        auth_dependency.get_user_id(credentials)
    assert invalid.value.status_code == 401


def test_auth_dependency_returns_jwt_user_identity(monkeypatch):
    from jose import jwt
    from src import auth_dependency
    from fastapi.security import HTTPAuthorizationCredentials

    monkeypatch.setenv("SECRET_KEY", "test-secret")
    token = jwt.encode(
        {"user_id": "owner-1"}, "test-secret", algorithm="HS256"
    )
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=token
    )
    assert auth_dependency.get_user_id(credentials) == "owner-1"



def test_freecad_macro_api_requires_authentication_and_approval(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from src.engineering import routes

    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    request = routes.FreeCADMacroRequest(
        operations=[
            {"op": "create_box", "name": "Base", "length_mm": 10,
             "width_mm": 10, "height_mm": 2},
        ],
        workspace_id="cad",
        approved=False,
    )
    with pytest.raises(HTTPException) as auth_error:
        routes.engineering_build_freecad_macro(request, user_id="anonymous")
    assert auth_error.value.status_code == 401

    with pytest.raises(HTTPException) as approval_error:
        routes.engineering_build_freecad_macro(request, user_id="owner-1")
    assert approval_error.value.status_code == 403

    request.approved = True
    result = routes.engineering_build_freecad_macro(request, user_id="owner-1")
    assert result["macro"]["status"] == "prepared_for_review"
    assert result["execution_performed"] is False
    assert result["machine_started"] is False



@pytest.mark.parametrize(
    "operation",
    [
        {"op": {"unexpected": "mapping"}},
        {"op": "create_box", "name": "BoolBox", "length_mm": True,
         "width_mm": 1, "height_mm": 1},
    ],
)
def test_freecad_macro_rejects_non_string_operations_and_boolean_dimensions(
    tmp_path, monkeypatch, operation
):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    with pytest.raises(ValueError):
        freecad_adapter.build_freecad_macro(
            [operation], owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True
        )



def test_freecad_macro_supports_sphere_cone_and_boolean_combinations(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    manifest = freecad_adapter.build_freecad_macro(
        [
            {"op": "create_sphere", "name": "Ball", "radius_mm": 4,
             "center_mm": [1, 2, 3]},
            {"op": "create_cone", "name": "Taper", "radius1_mm": 5,
             "radius2_mm": 2, "height_mm": 12},
            {"op": "boolean_fuse", "name": "Union", "base": "Ball", "tool": "Taper"},
            {"op": "boolean_common", "name": "Overlap", "base": "Ball", "tool": "Taper"},
        ],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
    )
    macro = Path(manifest["macro_path"]).read_text(encoding="utf-8")
    assert "Part.makeSphere" in macro
    assert "Part.makeCone" in macro
    assert "Part::Fuse" in macro
    assert "Part::Common" in macro
    assert [item["op"] for item in manifest["operations"]] == [
        "create_sphere", "create_cone", "boolean_fuse", "boolean_common",
    ]


def test_freecad_macro_rejects_negative_cone_radius_and_boolean_reference_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    with pytest.raises(ValueError, match="non-negative"):
        freecad_adapter.build_freecad_macro(
            [{"op": "create_cone", "name": "Taper", "radius1_mm": 5,
              "radius2_mm": -1, "height_mm": 10}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )
    with pytest.raises(ValueError, match="earlier objects"):
        freecad_adapter.build_freecad_macro(
            [
                {"op": "create_box", "name": "Base", "length_mm": 2,
                 "width_mm": 2, "height_mm": 2},
                {"op": "boolean_fuse", "name": "Union", "base": "Base", "tool": "Missing"},
            ],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )


def test_freecad_cylinder_rejects_boolean_position_coordinates(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))

    with pytest.raises(ValueError, match=r"Cyl\.position_mm\.x must be numeric"):
        freecad_adapter.build_freecad_macro(
            [{
                "op": "create_cylinder",
                "name": "Cyl",
                "radius_mm": 2,
                "height_mm": 5,
                "position_mm": [True, 0, 0],
            }],
            owner_id="owner-1",
            workspace_id="cad",
            actor_id="owner-1",
            approved=True,
        )


def test_freecad_macro_allows_governed_step_export_but_keeps_document_save_disabled(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    with pytest.raises(ValueError, match="save_document remains disabled"):
        freecad_adapter.build_freecad_macro(
            [{"op": "save_document", "filename": "part.FCStd"}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )

    manifest = freecad_adapter.build_freecad_macro(
        [
            {"op": "create_box", "name": "Box", "length_mm": 10,
             "width_mm": 10, "height_mm": 2},
            {"op": "export_step", "objects": ["Box"], "filename": "part.step"},
        ],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
    )
    macro = Path(manifest["macro_path"]).read_text(encoding="utf-8")
    assert "# EVA_STEP_EXPORT_NAME:part.step" in macro
    assert 'Part.export([doc.getObject("Box")], "_eva_export.step")' in macro


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows reparse-point protection")
def test_freecad_macro_directory_rejects_junction(tmp_path, monkeypatch):
    import subprocess

    root = tmp_path / "engineering"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    junction = root / "macros"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"Could not create Windows junction: {result.stderr}")
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(root))
    with pytest.raises(ValueError, match="Reparse-point"):
        freecad_adapter.build_freecad_macro(
            [{"op": "create_box", "name": "Box", "length_mm": 1,
              "width_mm": 1, "height_mm": 1}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows directory handle semantics")
def test_freecad_macro_directory_cannot_be_renamed_while_locked(tmp_path):
    root = tmp_path / "engineering"
    macro_dir = root / "macros"
    macro_dir.mkdir(parents=True)
    with freecad_adapter._locked_macro_directory(root):
        with pytest.raises(OSError):
            macro_dir.rename(root / "macros_moved")
    assert macro_dir.is_dir()


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows ancestor reparse-point protection")
def test_freecad_macro_rejects_ancestor_junction(tmp_path, monkeypatch):
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    junction = tmp_path / "redirect"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"Could not create Windows junction: {result.stderr}")

    root = junction / "engineering"
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(root))
    with pytest.raises(ValueError, match="Reparse-point"):
        freecad_adapter.build_freecad_macro(
            [{"op": "create_box", "name": "Box", "length_mm": 1,
              "width_mm": 1, "height_mm": 1}],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )
    assert not (outside / "engineering").exists()


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows directory handle semantics")
def test_freecad_output_root_ancestor_cannot_be_renamed_while_locked(tmp_path):
    root = tmp_path / "engineering" / "nested"
    ancestor = tmp_path
    moved = tmp_path.with_name(tmp_path.name + "_moved")

    with freecad_adapter._locked_macro_directory(root):
        with pytest.raises(OSError):
            ancestor.rename(moved)

    assert ancestor.is_dir()
    assert not moved.exists()


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows file sharing semantics")
def test_freecad_macro_file_is_readable_but_not_writable_while_handle_is_held(tmp_path):
    import ctypes
    from ctypes import wintypes

    filename = "locked.FCMacro"
    path = tmp_path / filename
    held_handles = []
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    try:
        freecad_adapter._write_exclusive(
            tmp_path, None, filename, "safe macro content\n", held_handles
        )

        # Governance registration must still be able to read and hash the file.
        assert path.read_text(encoding="utf-8") == "safe macro content\n"

        # A competing writer must be denied until the original handle is closed.
        with pytest.raises(PermissionError):
            with path.open("ab") as competing_writer:
                competing_writer.write(b"tampered")
    finally:
        for handle in reversed(held_handles):
            close_handle(wintypes.HANDLE(handle))


def test_freecad_exports_directory_uses_secure_lock_and_exclusive_writer(tmp_path):
    root = tmp_path / "engineering"
    with freecad_adapter._locked_output_directory(root, "exports") as (
        export_dir, directory_fd, held_handles,
    ):
        assert export_dir == root / "exports"
        assert export_dir.is_dir()
        freecad_adapter._write_exclusive(
            export_dir, directory_fd, "part.step", "ISO-10303-21;\\nEND-ISO-10303-21;\n",
            held_handles,
        )
        assert (export_dir / "part.step").read_text(encoding="utf-8").startswith(
            "ISO-10303-21;"
        )
        with pytest.raises((FileExistsError, OSError)):
            freecad_adapter._write_exclusive(
                export_dir, directory_fd, "part.step", "overwrite",
                held_handles,
            )


def test_freecad_secure_output_directory_rejects_unknown_directory(tmp_path):
    with pytest.raises(ValueError, match="Unsupported secure FreeCAD output directory"):
        with freecad_adapter._locked_output_directory(tmp_path / "engineering", "other"):
            pass


@pytest.mark.skipif(__import__("os").name != "nt", reason="POSIX no-follow directory semantics")
def test_freecad_exports_directory_rejects_symlink(tmp_path):
    root = tmp_path / "engineering"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "exports").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating Windows symlinks requires elevated privilege or Developer Mode")
        raise
    with pytest.raises(OSError):
        with freecad_adapter._locked_output_directory(root, "exports"):
            pass


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows directory handle semantics")
def test_freecad_exports_directory_cannot_be_renamed_while_locked(tmp_path):
    root = tmp_path / "engineering"
    export_dir = root / "exports"
    export_dir.mkdir(parents=True)
    with freecad_adapter._locked_output_directory(root, "exports"):
        with pytest.raises(OSError):
            export_dir.rename(root / "exports_moved")
    assert export_dir.is_dir()


@pytest.mark.skipif(__import__("os").name != "nt", reason="Windows reparse-point protection")
def test_freecad_exports_directory_rejects_junction(tmp_path):
    import subprocess

    root = tmp_path / "engineering"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    junction = root / "exports"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        pytest.skip(f"Could not create Windows junction: {result.stderr}")
    with pytest.raises(ValueError, match="Reparse-point"):
        with freecad_adapter._locked_output_directory(root, "exports"):
            pass


def _minimal_valid_step_text():
    return (
        "ISO-10303-21;\n"
        "HEADER;\n"
        "FILE_DESCRIPTION(('EVA test'),'2;1');\n"
        "ENDSEC;\n"
        "DATA;\n"
        "#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "ENDSEC;\n"
        "END-ISO-10303-21;\n"
    )


def test_freecad_step_export_is_validated_governed_and_exclusively_published(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    staged_dir = tmp_path / "private-run"
    staged_dir.mkdir()
    staged = staged_dir / "_eva_export.step"
    staged.write_text(_minimal_valid_step_text(), encoding="ascii")

    result = freecad_adapter.publish_freecad_step_export(
        staged, "DoorTrim.step", owner_id="owner-1",
        workspace_id="cad", actor_id="owner-1",
    )

    published = Path(result["path"])
    assert result["status"] == "published"
    assert result["validation"]["ok"] is True
    assert result["filename"] == "DoorTrim.step"
    assert hashlib.sha256(published.read_bytes()).hexdigest() == result["sha256"]
    record = get_record(result["data_id"])
    assert record["owner_id"] == "owner-1"
    assert record["workspace_id"] == "cad"
    assert record["classification"] == "confidential"
    assert list_audit_events(result["data_id"])[-1]["action"] == "freecad_step_export_published"


@pytest.mark.parametrize("filename", ["../escape.step", "subdir/part.step", "C:\\\\temp\\\\part.step", ".hidden.step", "part.FCStd", "bad name.step"])
def test_freecad_step_export_rejects_unsafe_filenames(tmp_path, monkeypatch, filename):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    staged_dir = tmp_path / "private-run"
    staged_dir.mkdir()
    staged = staged_dir / "_eva_export.step"
    staged.write_text(_minimal_valid_step_text(), encoding="ascii")
    with pytest.raises(ValueError, match="safe .step or .stp basename"):
        freecad_adapter.publish_freecad_step_export(
            staged, filename, owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )


def test_freecad_step_export_rejects_invalid_step_without_publishing(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    staged_dir = tmp_path / "private-run"
    staged_dir.mkdir()
    staged = staged_dir / "_eva_export.step"
    staged.write_text("not a STEP file", encoding="ascii")
    with pytest.raises(ValueError, match="STEP validation failed"):
        freecad_adapter.publish_freecad_step_export(
            staged, "invalid.step", owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )
    assert not (tmp_path / "engineering" / "exports" / "invalid.step").exists()


def test_freecad_step_export_never_overwrites_existing_file(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    staged_dir = tmp_path / "private-run"
    staged_dir.mkdir()
    staged = staged_dir / "_eva_export.step"
    staged.write_text(_minimal_valid_step_text(), encoding="ascii")
    exports = tmp_path / "engineering" / "exports"
    exports.mkdir(parents=True)
    existing = exports / "existing.step"
    existing.write_text("keep this file", encoding="ascii")
    with pytest.raises(FileExistsError):
        freecad_adapter.publish_freecad_step_export(
            staged, "existing.step", owner_id="owner-1",
            workspace_id="cad", actor_id="owner-1",
        )
    assert existing.read_text(encoding="ascii") == "keep this file"


def test_freecad_step_export_requires_authenticated_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    staged_dir = tmp_path / "private-run"
    staged_dir.mkdir()
    staged = staged_dir / "_eva_export.step"
    staged.write_text(_minimal_valid_step_text(), encoding="ascii")
    with pytest.raises(PermissionError, match="authenticated owner"):
        freecad_adapter.publish_freecad_step_export(
            staged, "part.step", owner_id="owner-1",
            workspace_id="cad", actor_id="other-user",
        )


def test_freecad_step_export_macro_is_final_and_ast_allowlisted(tmp_path, monkeypatch):
    from src.engineering.execution_policy import _validate_freecad_macro_source

    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    manifest = freecad_adapter.build_freecad_macro(
        [
            {"op": "create_box", "name": "Base", "length_mm": 10,
             "width_mm": 20, "height_mm": 2},
            {"op": "export_step", "filename": "DoorTrim.step", "objects": ["Base"]},
        ],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
    )
    source = Path(manifest["macro_path"]).read_text(encoding="utf-8")
    assert "# EVA_STEP_EXPORT_NAME:DoorTrim.step" in source
    assert 'Part.export([doc.getObject("Base")], "_eva_export.step")' in source
    assert source.index("EVA validation failed: invalid CAD shape") < source.index("Part.export")
    _validate_freecad_macro_source(source)


def test_freecad_step_export_macro_rejects_tampered_path_and_unknown_object(
    tmp_path, monkeypatch
):
    from src.engineering.execution_policy import _validate_freecad_macro_source

    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    manifest = freecad_adapter.build_freecad_macro(
        [
            {"op": "create_box", "name": "Base", "length_mm": 10,
             "width_mm": 20, "height_mm": 2},
            {"op": "export_step", "filename": "DoorTrim.step", "objects": ["Base"]},
        ],
        owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
    )
    source = Path(manifest["macro_path"]).read_text(encoding="utf-8")
    with pytest.raises(PermissionError):
        _validate_freecad_macro_source(
            source.replace('"_eva_export.step"', '"../outside.step"')
        )
    with pytest.raises(PermissionError):
        _validate_freecad_macro_source(
            source.replace('doc.getObject("Base")', 'doc.getObject("Unknown")')
        )


def test_freecad_step_export_must_be_last_operation(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    with pytest.raises(ValueError, match="final CAD operation"):
        freecad_adapter.build_freecad_macro(
            [
                {"op": "create_box", "name": "Base", "length_mm": 10,
                 "width_mm": 20, "height_mm": 2},
                {"op": "export_step", "filename": "DoorTrim.step", "objects": ["Base"]},
                {"op": "create_box", "name": "Later", "length_mm": 1,
                 "width_mm": 1, "height_mm": 1},
            ],
            owner_id="owner-1", workspace_id="cad", actor_id="owner-1", approved=True,
        )



def test_freecad_http_api_executes_governed_step_export_and_rejects_replay(
    tmp_path, monkeypatch,
):
    import hashlib
    import io
    import re

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.data_governance import get_record, list_audit_events
    from src.engineering import execution_policy, routes, tool_registry

    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    monkeypatch.setenv("EVA_ENGINEERING_DB", str(tmp_path / "engineering.db"))
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_user_id] = lambda: "owner-1"
    client = TestClient(app)

    macro_response = client.post(
        "/engineering/cad/freecad/macro",
        json={
            "workspace_id": "cad",
            "document_name": "ApiStepExport",
            "approved": True,
            "operations": [
                {
                    "op": "create_box", "name": "Base",
                    "length_mm": 10, "width_mm": 8, "height_mm": 2,
                },
                {
                    "op": "export_step", "filename": "api_export.step",
                    "objects": ["Base"],
                },
            ],
        },
    )
    assert macro_response.status_code == 200, macro_response.text
    macro = macro_response.json()["macro"]
    assert macro["status"] == "prepared_for_review"
    assert macro_response.json()["execution_performed"] is False

    # Execution remains Default Deny: this execution-positive test explicitly
    # grants the owner execute permission before requesting one-use approval.
    from src.data_governance import set_permissions
    set_permissions(
        macro["macro_data_id"],
        {"read": ["owner-1"], "write": ["owner-1"],
         "execute": ["owner-1"], "delete": []},
        actor_id="owner-1",
    )

    executable = tmp_path / "freecadcmd.exe"
    executable.write_bytes(b"FreeCAD CLI integration-test executable")
    executable_hash = hashlib.sha256(executable.read_bytes()).hexdigest()
    monkeypatch.setattr(
        tool_registry, "resolve_tool",
        lambda tool_id, **kwargs: {
            "tool_id": tool_id, "executable_path": str(executable),
            "executable_sha256": executable_hash, "version": "test",
            "machine_start_allowed": False,
        },
    )

    approval_response = client.post(
        "/engineering/cad/freecad/approve",
        json={
            "macro_data_id": macro["macro_data_id"],
            "workspace_id": "cad", "approved": True,
        },
    )
    assert approval_response.status_code == 200, approval_response.text
    approval = approval_response.json()["approval"]
    assert approval_response.json()["execution_performed"] is False

    step_payload = (
        "ISO-10303-21;\nHEADER;\n"
        "FILE_DESCRIPTION(('fixture'),'2;1');\nENDSEC;\n"
        "DATA;\n#1=(SI_UNIT(.MILLI.,.METRE.));\n"
        "#2=CARTESIAN_POINT('',(0.,0.,0.));\n"
        "ENDSEC;\nEND-ISO-10303-21;\n"
    )
    launches = []

    class FakeFreeCADProcess:
        def __init__(self, argv, **kwargs):
            launches.append(argv)
            staged_macro = Path(argv[1])
            source = staged_macro.read_text(encoding="utf-8")
            match = re.search(
                r"EVA_FREECAD_EXECUTION_OK:(EVA-FCAD-[A-F0-9]+)", source
            )
            assert match is not None
            (staged_macro.parent / "_eva_export.step").write_text(
                step_payload, encoding="utf-8",
            )
            self.stdout = io.BytesIO(
                f"EVA_FREECAD_EXECUTION_OK:{match.group(1)}\n".encode("ascii")
            )
            self.stderr = io.BytesIO(b"FreeCAD integration-test stderr\n")
            self.returncode = 0

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(
        execution_policy.subprocess, "Popen", FakeFreeCADProcess
    )

    execute_payload = {
        "macro_data_id": macro["macro_data_id"],
        "workspace_id": "cad",
        "approval_id": approval["approval_id"],
        "timeout_seconds": 30,
    }
    execute_response = client.post(
        "/engineering/cad/freecad/execute", json=execute_payload,
    )
    assert execute_response.status_code == 200, execute_response.text
    result = execute_response.json()["result"]
    assert result["status"] == "completed"
    assert result["execution_performed"] is True
    assert result["machine_started"] is False
    assert result["export_performed"] is True
    assert result["step_export"]["status"] == "published"
    assert result["step_export"]["filename"] == "api_export.step"
    assert result["step_export"]["object_names"] == ["Base"]
    assert Path(result["step_export"]["path"]).is_file()
    exported_record = get_record(result["step_export"]["data_id"])
    assert exported_record["owner_id"] == "owner-1"
    assert exported_record["workspace_id"] == "cad"
    assert exported_record["sha256"] == result["step_export"]["sha256"]
    actions = [event["action"] for event in list_audit_events(
        result["step_export"]["data_id"]
    )]
    assert "freecad_step_export_published" in actions
    assert len(launches) == 1

    replay_response = client.post(
        "/engineering/cad/freecad/execute", json=execute_payload,
    )
    assert replay_response.status_code == 403, replay_response.text
    assert len(launches) == 1
