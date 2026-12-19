"""Safe FreeCAD macro planner.

Only structured, allowlisted CAD operations are accepted. The generated macro is saved
locally for review and is never executed by this module.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..data_governance import record_governance_event, register_import
from .domain_validation import validate_step_file
from .unit_system import from_mm, length_unit_metadata, normalize_length_unit, to_mm, vector_to_mm


_IDENTIFIER = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_EXPORT_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.(?:step|stp)$", re.IGNORECASE)
_ALLOWED_OPERATIONS = {
    "create_box", "create_cylinder", "create_sphere", "create_cone", "create_faceted_solid",
    "boolean_cut", "boolean_fuse", "boolean_common", "export_step",
}


def _identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field} must be a simple CAD identifier")
    return value


def _positive_number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if number <= 0 or not math.isfinite(number):
        raise ValueError(f"{field} must be a finite positive number")
    return number


def _length_mm(operation: dict[str, Any], legacy_key: str, input_key: str,
               unit: str, field: str, *, positive: bool = True) -> float:
    """Read a canonical *_mm field or convert a user-unit field into mm."""
    has_legacy, has_input = legacy_key in operation, input_key in operation
    if has_legacy and has_input:
        raise ValueError(f"{field} must use either {legacy_key} or {input_key}, not both")
    if has_legacy:
        value = operation[legacy_key]
        if positive:
            return _positive_number(value, f"{field}.{legacy_key}")
        if isinstance(value, bool):
            raise ValueError(f"{field}.{legacy_key} must be numeric")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{field}.{legacy_key} must be numeric") from exc
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"{field}.{legacy_key} must be finite and non-negative")
        return number
    if not has_input:
        if not positive and legacy_key == "radius2_mm":
            return 0.0
        raise ValueError(f"{field}.{legacy_key} or {field}.{input_key} is required")
    number = to_mm(operation[input_key], unit, field=f"{field}.{input_key}")
    if (positive and number <= 0) or (not positive and number < 0):
        qualifier = "positive" if positive else "non-negative"
        raise ValueError(f"{field}.{input_key} must be finite and {qualifier}")
    return number


def _coordinates_mm(operation: dict[str, Any], legacy_key: str, input_key: str,
                    unit: str, field: str) -> list[float]:
    has_legacy, has_input = legacy_key in operation, input_key in operation
    if has_legacy and has_input:
        raise ValueError(f"{field} must use either {legacy_key} or {input_key}, not both")
    if has_input:
        return vector_to_mm(operation[input_key], unit, field=f"{field}.{input_key}")
    values = operation.get(legacy_key, [0, 0, 0])
    if not isinstance(values, (list, tuple)) or len(values) != 3:
        raise ValueError(f"{field}.{legacy_key} must contain three coordinates")
    coordinates = []
    for axis, value in zip("xyz", values):
        if isinstance(value, bool):
            raise ValueError(f"{field}.{legacy_key}.{axis} must be numeric")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{field}.{legacy_key}.{axis} must be numeric") from exc
        if not math.isfinite(number):
            raise ValueError(f"{field}.{legacy_key}.{axis} must be finite")
        coordinates.append(number)
    return coordinates


def _output_root() -> Path:
    configured = os.getenv("EVA_ENGINEERING_OUTPUT_DIR")
    root = Path(configured).expanduser() if configured else (
        Path(__file__).resolve().parents[2] / "data" / "engineering"
    )
    # Normalize lexically without following configured symlinks/junctions; the
    # Windows secure traversal below must inspect every component itself.
    return Path(os.path.abspath(root))


@contextmanager
def _locked_output_directory(root: Path, directory_name: str) -> Iterator[tuple[Path, int | None, list[Any]]]:
    """Hold every output-path directory against replacement while writing.

    Windows opens the volume root and then each path component in order, keeping
    handles that omit FILE_SHARE_DELETE. Each component is checked through its
    handle with FILE_FLAG_OPEN_REPARSE_POINT before the next component is used.
    POSIX uses directory-relative O_NOFOLLOW opens for the output root and selected directory.
    """
    root = Path(os.path.abspath(root))
    if directory_name not in {"macros", "exports"}:
        raise ValueError("Unsupported secure FreeCAD output directory")
    output_dir = root / directory_name
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        # UNC/device paths need a different root traversal contract. Reject them
        # rather than silently falling back to path-based checks.
        if not root.is_absolute() or not root.drive or root.drive.startswith("\\"):
            raise ValueError("Secure FreeCAD output must use an absolute local drive path")

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        get_info = kernel32.GetFileInformationByHandle
        get_info.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        get_info.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", wintypes.DWORD),
                ("ftCreationTime", wintypes.FILETIME),
                ("ftLastAccessTime", wintypes.FILETIME),
                ("ftLastWriteTime", wintypes.FILETIME),
                ("dwVolumeSerialNumber", wintypes.DWORD),
                ("nFileSizeHigh", wintypes.DWORD),
                ("nFileSizeLow", wintypes.DWORD),
                ("nNumberOfLinks", wintypes.DWORD),
                ("nFileIndexHigh", wintypes.DWORD),
                ("nFileIndexLow", wintypes.DWORD),
            ]

        GENERIC_READ = 0x80000000
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        OPEN_EXISTING = 3
        FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
        FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
        FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
        FILE_ATTRIBUTE_DIRECTORY = 0x0010
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        handles: list[Any] = []

        def open_directory(path: Path):
            handle = create_file(
                str(path), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                None, OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if handle == INVALID_HANDLE_VALUE:
                raise OSError(ctypes.get_last_error(), f"Cannot securely open directory: {path}")
            info = BY_HANDLE_FILE_INFORMATION()
            if not get_info(handle, ctypes.byref(info)):
                error = ctypes.get_last_error()
                close_handle(handle)
                raise OSError(error, f"Cannot inspect directory handle: {path}")
            if info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                close_handle(handle)
                raise ValueError(f"Reparse-point output directory is not allowed: {path}")
            if not info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY:
                close_handle(handle)
                raise ValueError(f"Output path component is not a directory: {path}")
            return handle

        try:
            # Start at the volume root, then create/open each component only
            # while its parent handle is held without FILE_SHARE_DELETE.
            current = Path(root.anchor)
            handles.append(open_directory(current))
            for component in root.parts[1:]:
                child = current / component
                try:
                    os.mkdir(child)
                except FileExistsError:
                    pass
                handles.append(open_directory(child))
                current = child

            try:
                os.mkdir(output_dir)
            except FileExistsError:
                pass
            handles.append(open_directory(output_dir))
            yield output_dir, None, handles
        finally:
            for handle in reversed(handles):
                close_handle(handle)
    else:
        root.mkdir(parents=True, exist_ok=True)
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise RuntimeError("Secure directory-relative writes are unsupported on this platform")
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                os.mkdir(directory_name, mode=0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            output_fd = os.open(
                directory_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=root_fd,
            )
            try:
                yield output_dir, output_fd, [root_fd, output_fd]
            finally:
                os.close(output_fd)
        finally:
            os.close(root_fd)



@contextmanager
def _locked_macro_directory(root: Path):
    """Backward-compatible secure lock for the generated macro directory."""
    with _locked_output_directory(root, "macros") as locked:
        yield locked

def _write_exclusive(
    directory: Path, directory_fd: int | None, filename: str, content: str | bytes,
    held_handles: list[Any],
) -> None:
    encoded = content if isinstance(content, bytes) else content.encode("utf-8")
    if directory_fd is not None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(filename, flags, 0o600, dir_fd=directory_fd)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        return

    # Keep a Windows file handle open without FILE_SHARE_DELETE until the
    # registration operation has consumed the file by path.
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    write_file = kernel32.WriteFile
    write_file.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    write_file.restype = wintypes.BOOL
    invalid = ctypes.c_void_p(-1).value
    handle = create_file(
        str(directory / filename), 0x40000000, 0x00000001,
        None, 1, 0x00000080, None,
    )
    if handle == invalid:
        error = ctypes.get_last_error()
        if error in {80, 183}:  # ERROR_FILE_EXISTS / ERROR_ALREADY_EXISTS
            raise FileExistsError(error, f"Output file already exists: {filename}", str(directory / filename))
        raise OSError(error, f"Cannot exclusively create output file: {filename}")
    held_handles.append(handle)
    buffer = ctypes.create_string_buffer(encoded)
    written = wintypes.DWORD()
    if not write_file(handle, buffer, len(encoded), ctypes.byref(written), None):
        raise OSError(ctypes.get_last_error(), f"Cannot write output file: {filename}")
    if written.value != len(encoded):
        raise OSError(f"Short write while creating output file: {filename}")



def publish_freecad_step_export(
    staged_step_path: str | os.PathLike[str],
    filename: str,
    *,
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    object_names: list[str] | None = None,
    source_macro_data_id: str | None = None,
    source_macro_sha256: str | None = None,
) -> dict[str, Any]:
    """Validate a private FreeCAD STEP output, then publish it by exclusive creation.

    This is separate from macro execution: callers invoke it only after the
    approved FreeCAD process completes successfully.
    """
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if not isinstance(owner_id, str) or not owner_id.strip() or actor_id != owner_id:
        raise PermissionError("Only the authenticated owner may publish a FreeCAD STEP export")
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ValueError("workspace_id is required")
    if (source_macro_data_id is None) != (source_macro_sha256 is None):
        raise ValueError("Source macro data ID and SHA-256 must be supplied together")
    if source_macro_data_id is not None and (
        not isinstance(source_macro_data_id, str) or not source_macro_data_id.strip()
        or not isinstance(source_macro_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", source_macro_sha256)
    ):
        raise ValueError("Source macro provenance is invalid")
    if object_names is not None and (
        not isinstance(object_names, list) or not object_names
        or any(not isinstance(name, str) or not _IDENTIFIER.fullmatch(name) for name in object_names)
        or len(object_names) != len(set(object_names))
    ):
        raise ValueError("STEP export object_names must be a non-empty unique identifier list")
    if not isinstance(filename, str) or not _EXPORT_FILENAME.fullmatch(filename):
        raise ValueError("STEP export filename must be a safe .step or .stp basename")

    staged = Path(staged_step_path)
    if staged.name != "_eva_export.step":
        raise PermissionError("FreeCAD STEP output must use the private staging filename")
    if staged.is_symlink():
        raise PermissionError("FreeCAD STEP output may not be a symlink or reparse point")
    if not staged.exists():
        raise RuntimeError("FreeCAD did not create the requested STEP output")
    if not staged.is_file():
        raise PermissionError("FreeCAD STEP output must be a regular file")
    staged = staged.absolute()

    max_export_bytes = 100 * 1024 * 1024
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(staged, flags)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("FreeCAD STEP output must be a regular file")
        if info.st_size <= 0 or info.st_size > max_export_bytes:
            raise ValueError("FreeCAD STEP output is empty or exceeds the 100 MiB limit")
        payload = handle.read(max_export_bytes + 1)
        after = os.fstat(handle.fileno())
        if (
            len(payload) != info.st_size
            or len(payload) > max_export_bytes
            or after.st_size != info.st_size
            or after.st_mtime_ns != info.st_mtime_ns
            or after.st_ino != info.st_ino
        ):
            raise ValueError("FreeCAD STEP output changed while being read")

    snapshot = staged.parent / (".eva-step-validation-" + uuid.uuid4().hex + ".step")
    try:
        with snapshot.open("xb") as snapshot_handle:
            snapshot_handle.write(payload)
            snapshot_handle.flush()
            os.fsync(snapshot_handle.fileno())
        validation = validate_step_file(snapshot)
        if not validation.get("ok"):
            raise ValueError(
                "FreeCAD STEP validation failed: "
                + "; ".join(validation.get("issues", []))
            )
    finally:
        snapshot.unlink(missing_ok=True)

    digest = hashlib.sha256(payload).hexdigest()
    root = _output_root()
    destination = root / "exports" / filename
    with _locked_output_directory(root, "exports") as (export_dir, directory_fd, handles):
        _write_exclusive(export_dir, directory_fd, filename, payload, handles)
        try:
            record = register_import(
                destination, source="engineering_generated:freecad_step_export",
                owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
                classification="confidential",
            )
        except BaseException:
            if directory_fd is not None:
                os.unlink(filename, dir_fd=directory_fd)
            else:
                # The Windows CREATE_NEW handle intentionally denies delete
                # sharing while registration reads the file. Close only that
                # file handle before removing the just-created destination.
                import ctypes

                output_handle = handles.pop()
                if not ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(
                    output_handle
                ):
                    raise OSError(
                        ctypes.get_last_error(),
                        "Could not close failed STEP export before cleanup",
                    )
                destination.unlink(missing_ok=True)
            raise
        if record.get("sha256") != digest:
            raise ValueError("Registered STEP export SHA-256 does not match the validated bytes")
        record_governance_event(
            record["data_id"], "freecad_step_export_published",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={
                "filename": filename, "sha256": digest,
                "object_names": object_names or [],
                "source_macro_data_id": source_macro_data_id,
                "source_macro_sha256": source_macro_sha256,
                "file_size_bytes": len(payload),
                "validator": validation.get("validator"),
                "validation_status": validation.get("status"),
            },
        )

    return {
        "status": "published",
        "data_id": record["data_id"],
        "path": str(destination),
        "filename": filename,
        "object_names": object_names or [],
        "source_macro_data_id": source_macro_data_id,
        "source_macro_sha256": source_macro_sha256,
        "sha256": digest,
        "file_size_bytes": len(payload),
        "validation": validation,
    }



def build_freecad_macro(
    operations: list[dict[str, Any]],
    *,
    document_name: str = "EVA_Engineering_Model",
    owner_id: str,
    workspace_id: str,
    actor_id: str,
    approved: bool,
    input_unit: str = "mm",
    display_unit: str = "mm",
) -> dict[str, Any]:
    """Generate a reviewed FreeCAD macro from safe structured operations."""
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id is required")
    if not isinstance(owner_id, str) or not owner_id.strip() or actor_id != owner_id:
        raise PermissionError("Only the authenticated owner may register the generated CAD macro")
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ValueError("workspace_id is required")
    if approved is not True:
        raise PermissionError("Explicit approval is required to generate a FreeCAD macro")
    document_name = _identifier(document_name, "document_name")
    input_unit = normalize_length_unit(input_unit)
    unit_metadata = length_unit_metadata(input_unit, display_unit)
    if not isinstance(operations, list) or not operations:
        raise ValueError("At least one CAD operation is required")
    if len(operations) > 100:
        raise ValueError("A macro may contain at most 100 operations")

    root = _output_root()
    macro_id = "EVA-FCAD-" + uuid.uuid4().hex.upper()

    lines = [
        "# Generated by EVA FreeCAD Adapter. Review before running.",
        "import FreeCAD as App",
        "import Part",
        f"doc = App.newDocument({json.dumps(document_name)})",
    ]
    export_spec: dict[str, Any] | None = None
    known_objects: set[str] = set()
    manifest_operations = []
    box_count = 0

    for index, operation in enumerate(operations, 1):
        if not isinstance(operation, dict):
            raise ValueError(f"Operation {index} must be an object")
        op = operation.get("op")
        if not isinstance(op, str):
            raise ValueError(f"Operation {index} is not allowlisted: {op!r}")
        if op == "save_document":
            raise ValueError("save_document remains disabled; only governed STEP export is supported")
        if op not in _ALLOWED_OPERATIONS:
            raise ValueError(f"Operation {index} is not allowlisted: {op!r}")

        if op == "create_box":
            name = _identifier(operation.get("name"), f"operation_{index}.name")
            if name in known_objects:
                raise ValueError(f"Duplicate CAD object name: {name}")
            length = _length_mm(operation, "length_mm", "length", input_unit, name)
            width = _length_mm(operation, "width_mm", "width", input_unit, name)
            height = _length_mm(operation, "height_mm", "height", input_unit, name)
            coordinates = _coordinates_mm(operation, "position_mm", "position", input_unit, name)

            suffix = "" if box_count == 0 else f"_{box_count}"
            expected_var = f"_eva_expected_volume{suffix}"
            actual_var = f"_eva_actual_volume{suffix}"
            tolerance_var = f"_eva_volume_tolerance{suffix}"
            bbox_var = f"_eva_bbox{suffix}"
            actual_vars = [
                f"_eva_actual_{axis}{suffix}"
                for axis in ("xlength", "ylength", "zlength", "xmin", "ymin", "zmin")
            ]
            expected_values = [length, width, height, *coordinates]
            bbox_attributes = ["XLength", "YLength", "ZLength", "XMin", "YMin", "ZMin"]

            lines.extend([
                f"{name} = doc.addObject('Part::Feature', {json.dumps(name)})",
                f"{name}.Shape = Part.makeBox({length!r}, {width!r}, {height!r}, App.Vector({coordinates[0]!r}, {coordinates[1]!r}, {coordinates[2]!r}))",
                "doc.recompute()",
                f"{expected_var} = {length * width * height!r}",
                f"{actual_var} = float({name}.Shape.Volume)",
                f"{tolerance_var} = max(1e-7, abs({expected_var}) * 1e-9)",
                f"{bbox_var} = {name}.Shape.BoundBox",
            ])
            for actual_name, attribute in zip(actual_vars, bbox_attributes):
                lines.append(f"{actual_name} = float({bbox_var}.{attribute})")
            bbox_condition = " or ".join(
                f"abs({actual_name} - {expected!r}) > max(1e-7, abs({expected!r}) * 1e-9)"
                for actual_name, expected in zip(actual_vars, expected_values)
            )
            expected_bounds_literal = repr(expected_values)
            actual_bounds_literal = "[" + ", ".join(actual_vars) + "]"
            lines.extend([
                f"if {bbox_condition}:",
                f"    raise RuntimeError('EVA bounding-box validation failed for {name}')",
                f"if abs({actual_var} - {expected_var}) > {tolerance_var}:",
                f"    raise RuntimeError('EVA volume validation failed for {name}: expected=' + repr({expected_var}) + ', actual=' + repr({actual_var}))",
                f"print('EVA_GEOMETRY_VALIDATION_OK:{name}:expected_volume=' + repr({expected_var}) + ':actual_volume=' + repr({actual_var}) + ':expected_bounds=' + repr({expected_bounds_literal}) + ':actual_bounds=' + repr({actual_bounds_literal}))",
            ])
            box_count += 1
            known_objects.add(name)
            manifest_operations.append({
                "op": op, "name": name, "length_mm": length,
                "width_mm": width, "height_mm": height,
                "position_mm": coordinates,
            })

        elif op == "create_cylinder":
            name = _identifier(operation.get("name"), f"operation_{index}.name")
            if name in known_objects:
                raise ValueError(f"Duplicate CAD object name: {name}")
            radius = _length_mm(operation, "radius_mm", "radius", input_unit, name)
            height = _length_mm(operation, "height_mm", "height", input_unit, name)
            coordinates = _coordinates_mm(operation, "position_mm", "position", input_unit, name)
            lines.extend([
                f"{name} = doc.addObject('Part::Feature', {json.dumps(name)})",
                f"{name}.Shape = Part.makeCylinder({radius!r}, {height!r}, App.Vector({coordinates[0]!r}, {coordinates[1]!r}, {coordinates[2]!r}))",
                "doc.recompute()",
            ])
            known_objects.add(name)
            manifest_operations.append({
                "op": op, "name": name, "radius_mm": radius,
                "height_mm": height, "position_mm": coordinates,
            })

        elif op == "create_sphere":
            name = _identifier(operation.get("name"), f"operation_{index}.name")
            if name in known_objects:
                raise ValueError(f"Duplicate CAD object name: {name}")
            radius = _length_mm(operation, "radius_mm", "radius", input_unit, name)
            coordinates = _coordinates_mm(operation, "center_mm", "center", input_unit, name)
            lines.extend([
                f"{name} = doc.addObject('Part::Feature', {json.dumps(name)})",
                f"{name}.Shape = Part.makeSphere({radius!r}, App.Vector({coordinates[0]!r}, {coordinates[1]!r}, {coordinates[2]!r}))",
                "doc.recompute()",
            ])
            known_objects.add(name)
            manifest_operations.append({
                "op": op, "name": name, "radius_mm": radius, "center_mm": coordinates,
            })

        elif op == "create_cone":
            name = _identifier(operation.get("name"), f"operation_{index}.name")
            if name in known_objects:
                raise ValueError(f"Duplicate CAD object name: {name}")
            radius1 = _length_mm(operation, "radius1_mm", "radius1", input_unit, name)
            radius2 = _length_mm(
                operation, "radius2_mm", "radius2", input_unit, name, positive=False
            )
            height = _length_mm(operation, "height_mm", "height", input_unit, name)
            coordinates = _coordinates_mm(operation, "position_mm", "position", input_unit, name)
            lines.extend([
                f"{name} = doc.addObject('Part::Feature', {json.dumps(name)})",
                f"{name}.Shape = Part.makeCone({radius1!r}, {radius2!r}, {height!r}, App.Vector({coordinates[0]!r}, {coordinates[1]!r}, {coordinates[2]!r}))",
                "doc.recompute()",
            ])
            known_objects.add(name)
            manifest_operations.append({
                "op": op, "name": name, "radius1_mm": radius1,
                "radius2_mm": radius2, "height_mm": height, "position_mm": coordinates,
            })

        elif op == "boolean_cut":
            name = _identifier(operation.get("name"), f"operation_{index}.name")
            base = _identifier(operation.get("base"), f"{name}.base")
            tool = _identifier(operation.get("tool"), f"{name}.tool")
            if name in known_objects:
                raise ValueError(f"Duplicate CAD object name: {name}")
            if base not in known_objects or tool not in known_objects:
                raise ValueError("Boolean cut base and tool must reference earlier objects")
            lines.extend([
                f"{name} = doc.addObject('Part::Cut', {json.dumps(name)})",
                f"{name}.Base = doc.getObject({json.dumps(base)})",
                f"{name}.Tool = doc.getObject({json.dumps(tool)})",
                "doc.recompute()",
                f"doc.getObject({json.dumps(base)}).Visibility = False",
                f"doc.getObject({json.dumps(tool)}).Visibility = False",
            ])
            known_objects.add(name)
            manifest_operations.append({"op": op, "name": name, "base": base, "tool": tool})

        elif op == "create_faceted_solid":
            name = _identifier(operation.get("name"), f"operation_{index}.name")
            if name in known_objects:
                raise ValueError(f"Duplicate CAD object name: {name}")
            if operation.get("surface_format") != "eva-triangulated-boundary-v1":
                raise ValueError("Unsupported topology boundary surface format")
            if operation.get("unit_system") != "mm":
                raise ValueError("Topology boundary surface must use millimetres")
            if operation.get("watertight") is not True or operation.get("manifold") is not True:
                raise ValueError("Topology boundary surface must be watertight and manifold")
            if operation.get("orientation") != "outward":
                raise ValueError("Topology boundary surface must have outward orientation")
            if operation.get("solid_component_count") != 1:
                raise ValueError("Faceted solid export requires exactly one connected solid component")
            vertices = operation.get("vertices_mm")
            triangles = operation.get("triangles")
            if not isinstance(vertices, list) or not 4 <= len(vertices) <= 20000:
                raise ValueError("Faceted solid requires 4 to 20000 vertices")
            if not isinstance(triangles, list) or not 4 <= len(triangles) <= 20000:
                raise ValueError("Faceted solid requires 4 to 20000 triangles")
            safe_vertices: list[list[float]] = []
            for vertex_index, vertex in enumerate(vertices):
                if not isinstance(vertex, (list, tuple)) or len(vertex) != 3:
                    raise ValueError(f"Faceted solid vertex {vertex_index} must contain three coordinates")
                point = []
                for coordinate in vertex:
                    if isinstance(coordinate, bool):
                        raise ValueError("Faceted solid coordinates must be finite numbers")
                    try:
                        value = float(coordinate)
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise ValueError("Faceted solid coordinates must be finite numbers") from exc
                    if not math.isfinite(value):
                        raise ValueError("Faceted solid coordinates must be finite numbers")
                    point.append(value)
                safe_vertices.append(point)
            safe_triangles: list[list[int]] = []
            edge_counts: dict[tuple[int, int], int] = {}
            edge_directions: dict[tuple[int, int], int] = {}
            computed_area = 0.0
            computed_volume = 0.0
            for triangle_index, triangle in enumerate(triangles):
                if not isinstance(triangle, (list, tuple)) or len(triangle) != 3:
                    raise ValueError(f"Faceted solid triangle {triangle_index} must contain three indices")
                if any(isinstance(value, bool) or not isinstance(value, int) for value in triangle):
                    raise ValueError("Faceted solid triangle indices must be integers")
                if len(set(triangle)) != 3 or any(value < 0 or value >= len(vertices) for value in triangle):
                    raise ValueError("Faceted solid triangle indices are invalid")
                tri = list(triangle)
                safe_triangles.append(tri)
                p0, p1, p2 = (safe_vertices[value] for value in tri)
                u = [p1[axis] - p0[axis] for axis in range(3)]
                v = [p2[axis] - p0[axis] for axis in range(3)]
                cross = (
                    u[1] * v[2] - u[2] * v[1],
                    u[2] * v[0] - u[0] * v[2],
                    u[0] * v[1] - u[1] * v[0],
                )
                triangle_area = 0.5 * math.sqrt(sum(value * value for value in cross))
                if not math.isfinite(triangle_area) or triangle_area <= 0:
                    raise ValueError("Faceted solid contains a degenerate triangle")
                computed_area += triangle_area
                computed_volume += (
                    p0[0] * (p1[1] * p2[2] - p1[2] * p2[1])
                    + p0[1] * (p1[2] * p2[0] - p1[0] * p2[2])
                    + p0[2] * (p1[0] * p2[1] - p1[1] * p2[0])
                ) / 6.0
                for a, b in ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])):
                    edge = (a, b) if a < b else (b, a)
                    edge_counts[edge] = edge_counts.get(edge, 0) + 1
                    edge_directions[edge] = edge_directions.get(edge, 0) + (1 if a < b else -1)
            if any(count != 2 for count in edge_counts.values()) or any(
                direction != 0 for direction in edge_directions.values()
            ):
                raise ValueError("Faceted solid triangle mesh is not a consistently oriented closed two-manifold")
            if not math.isfinite(computed_volume) or computed_volume <= 0:
                raise ValueError("Faceted solid triangles must have outward orientation")
            expected_volume = operation.get("enclosed_volume_mm3")
            expected_area = operation.get("surface_area_mm2")
            expected_volume = _positive_number(expected_volume, "enclosed_volume_mm3")
            expected_area = _positive_number(expected_area, "surface_area_mm2")
            if abs(computed_volume - expected_volume) > max(1e-6, expected_volume * 1e-8):
                raise ValueError("Faceted solid triangle volume does not match its boundary metadata")
            if abs(computed_area - expected_area) > max(1e-6, expected_area * 1e-8):
                raise ValueError("Faceted solid triangle area does not match its boundary metadata")
            vertex_literal = repr(safe_vertices)
            triangle_literal = repr(safe_triangles)
            lines.extend([
                f"{name} = doc.addObject('Part::Feature', {json.dumps(name)})",
                f"_eva_vertices_{name} = {vertex_literal}",
                f"_eva_triangles_{name} = {triangle_literal}",
                f"_eva_faces_{name} = []",
                f"for _eva_tri_{name} in _eva_triangles_{name}:",
                f"    _eva_points_{name} = [App.Vector(*_eva_vertices_{name}[_eva_index]) for _eva_index in _eva_tri_{name}]",
                f"    _eva_wire_{name} = Part.makePolygon(_eva_points_{name} + [_eva_points_{name}[0]])",
                f"    _eva_faces_{name}.append(Part.Face(_eva_wire_{name}))",
                f"_eva_shell_{name} = Part.makeShell(_eva_faces_{name})",
                f"if _eva_shell_{name}.isNull() or not _eva_shell_{name}.isClosed():",
                f"    raise RuntimeError('EVA topology surface did not sew into a closed shell: {name}')",
                f"_eva_solid_{name} = Part.makeSolid(_eva_shell_{name})",
                f"if _eva_solid_{name}.isNull() or not _eva_solid_{name}.isValid() or len(_eva_solid_{name}.Solids) != 1:",
                f"    raise RuntimeError('EVA topology surface did not form one valid solid: {name}')",
                f"_eva_actual_volume_{name} = float(_eva_solid_{name}.Volume)",
                f"_eva_actual_area_{name} = float(_eva_solid_{name}.Area)",
                f"if not math.isfinite(_eva_actual_volume_{name}) or abs(_eva_actual_volume_{name} - {expected_volume!r}) > max(1e-6, {expected_volume!r} * 1e-8):",
                f"    raise RuntimeError('EVA topology solid volume validation failed: {name}')",
                f"if not math.isfinite(_eva_actual_area_{name}) or abs(_eva_actual_area_{name} - {expected_area!r}) > max(1e-6, {expected_area!r} * 1e-8):",
                f"    raise RuntimeError('EVA topology solid area validation failed: {name}')",
                f"{name}.Shape = _eva_solid_{name}",
                "doc.recompute()",
            ])
            known_objects.add(name)
            manifest_operations.append({
                "op": op, "name": name,
                "surface_format": "eva-triangulated-boundary-v1",
                "unit_system": "mm",
                "vertex_count": len(safe_vertices),
                "triangle_count": len(safe_triangles),
                "surface_area_mm2": expected_area,
                "enclosed_volume_mm3": expected_volume,
                "solid_component_count": 1,
                "watertight": True,
                "manifold": True,
                "orientation": "outward",
            })

        elif op == "export_step":
            if index != len(operations):
                raise ValueError("export_step must be the final CAD operation")
            filename = operation.get("filename")
            if not isinstance(filename, str) or not _EXPORT_FILENAME.fullmatch(filename):
                raise ValueError("export_step filename must be a safe .step or .stp basename")
            objects = operation.get("objects")
            if not isinstance(objects, list) or not objects:
                raise ValueError("export_step.objects must be a non-empty list")
            selected = []
            for object_name in objects:
                safe_name = _identifier(object_name, "export_step.objects")
                if safe_name not in known_objects:
                    raise ValueError("STEP export may reference only previously created CAD objects")
                if safe_name in selected:
                    raise ValueError("STEP export object names must be unique")
                selected.append(safe_name)
            export_spec = {"filename": filename, "objects": selected}
            manifest_operations.append({
                "op": "export_step", "filename": filename, "objects": selected,
            })

        elif op in {"boolean_fuse", "boolean_common"}:
            name = _identifier(operation.get("name"), f"operation_{index}.name")
            base = _identifier(operation.get("base"), f"{name}.base")
            tool = _identifier(operation.get("tool"), f"{name}.tool")
            if name in known_objects:
                raise ValueError(f"Duplicate CAD object name: {name}")
            if base not in known_objects or tool not in known_objects:
                raise ValueError("Boolean operation base and tool must reference earlier objects")
            feature = "Part::Fuse" if op == "boolean_fuse" else "Part::Common"
            lines.extend([
                f"{name} = doc.addObject({json.dumps(feature)}, {json.dumps(name)})",
                f"{name}.Base = doc.getObject({json.dumps(base)})",
                f"{name}.Tool = doc.getObject({json.dumps(tool)})",
                "doc.recompute()",
                f"doc.getObject({json.dumps(base)}).Visibility = False",
                f"doc.getObject({json.dumps(tool)}).Visibility = False",
            ])
            known_objects.add(name)
            manifest_operations.append({"op": op, "name": name, "base": base, "tool": tool})

    # Keep canonical mm values for geometry while exposing requested display values.
    for manifest_operation in manifest_operations:
        display_values: dict[str, Any] = {}
        for key, value in manifest_operation.items():
            if not key.endswith("_mm"):
                continue
            display_key = key[:-3]
            if isinstance(value, list):
                display_values[display_key] = [
                    from_mm(item, display_unit, field=f"{manifest_operation.get('name', 'operation')}.{display_key}")
                    for item in value
                ]
            else:
                display_values[display_key] = from_mm(
                    value, display_unit,
                    field=f"{manifest_operation.get('name', 'operation')}.{display_key}",
                )
        if display_values:
            manifest_operation["display_values"] = display_values

    lines.extend([
        "doc.recompute()",
        f"_eva_expected_objects = {sorted(known_objects)!r}",
        "for _eva_name in _eva_expected_objects:",
        "    _eva_obj = doc.getObject(_eva_name)",
        "    if _eva_obj is None:",
        "        raise RuntimeError('EVA validation failed: missing CAD object ' + _eva_name)",
        "    _eva_shape = _eva_obj.Shape",
        "    if _eva_shape is None or _eva_shape.isNull() or not _eva_shape.isValid():",
        "        raise RuntimeError('EVA validation failed: invalid CAD shape ' + _eva_name)",
        "    _eva_volume = float(_eva_shape.Volume)",
        "    if not math.isfinite(_eva_volume):",
        "        raise RuntimeError('EVA validation failed: non-finite volume ' + _eva_name)",
    ])
    if export_spec is not None:
        export_args = ", ".join(
            f"doc.getObject({json.dumps(name)})" for name in export_spec["objects"]
        )
        lines.append(f'Part.export([{export_args}], "_eva_export.step")')
    lines.extend([
        f"print({json.dumps('EVA_FREECAD_EXECUTION_OK:' + macro_id)})",
        "# End of generated macro. No machine or controller commands are present.",
    ])
    # `math` is imported by the generated macro only for finite-volume validation.
    lines.insert(3, "import math")
    if export_spec is not None:
        lines.insert(1, "# EVA_STEP_EXPORT_NAME:" + export_spec["filename"])
    macro_text = "\n".join(lines) + "\n"
    macro_path = root / "macros" / f"{macro_id}.FCMacro"
    manifest_path = root / "macros" / f"{macro_id}.json"
    with _locked_macro_directory(root) as (macro_dir, directory_fd, _directory_handles):
        _write_exclusive(macro_dir, directory_fd, macro_path.name, macro_text, _directory_handles)
        digest = hashlib.sha256(macro_text.encode("utf-8")).hexdigest()
        try:
            generated_record = register_import(
                macro_path, source="engineering_generated:freecad_macro",
                owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
                classification="confidential",
                permissions={
                    "read": [owner_id], "write": [owner_id],
                    "execute": [owner_id], "delete": [],
                },
            )
        except Exception:
            if directory_fd is not None:
                os.unlink(macro_path.name, dir_fd=directory_fd)
            else:
                macro_path.unlink(missing_ok=True)
            raise
        manifest = {
            "macro_id": macro_id,
            "macro_data_id": generated_record["data_id"],
            "macro_path": str(macro_path),
            "sha256": digest,
            "document_name": document_name,
            "units": unit_metadata,
            "created_by": actor_id,
            "approved_by": actor_id,
            "operations": manifest_operations,
            "status": "prepared_for_review",
            "execution_performed": False,
            "machine_start_allowed": False,
        }
        _write_exclusive(
            macro_dir, directory_fd, manifest_path.name,
            json.dumps(manifest, indent=2, sort_keys=True), _directory_handles,
        )
        record_governance_event(
            generated_record["data_id"], "freecad_macro_prepared",
            owner_id=owner_id, workspace_id=workspace_id, actor_id=actor_id,
            details={"macro_id": macro_id, "sha256": digest},
        )
    return manifest