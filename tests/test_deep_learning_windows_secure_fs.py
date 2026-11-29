import os
import uuid
import ctypes
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from ctypes import wintypes

import pytest

from src.deep_learning.secure_fs import (
    IdentityMismatchError,
    SecureFilesystemError,
    SecureFilesystemUnavailable,
)
from src.deep_learning.windows_secure_fs import WindowsSecureDirectory


pytestmark = pytest.mark.skipif(
    os.name != "nt",
    reason="Windows native backend tests require Windows.",
)


def _storage_root():
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        pytest.skip("LOCALAPPDATA is unavailable.")

    root = Path(local) / "EVA" / "DeepLearning"
    if not root.is_dir():
        pytest.skip("Existing EVA DeepLearning storage root is unavailable.")

    return root


def test_existing_storage_root_opens_and_identity_verifies():
    with WindowsSecureDirectory(_storage_root()) as secure:
        identity = secure.get_identity()

        assert identity.backend == "windows"
        assert identity.object_type == "directory"
        assert identity.volume_id > 0
        assert identity.file_id > 0

        secure.verify_identity(identity)


def test_closed_directory_rejects_operations():
    secure = WindowsSecureDirectory(_storage_root())
    secure.close()

    with pytest.raises(SecureFilesystemError):
        secure.get_identity()


def test_close_is_idempotent():
    secure = WindowsSecureDirectory(_storage_root())

    secure.close()
    secure.close()

    assert secure._closed is True
    assert secure._handles == []


@pytest.mark.parametrize(
    "path",
    [
        "",
        "relative\\path",
        "C:\\folder\\..\\escape",
        "C:\\folder\\.\\child",
        "C:\\folder\\\\child",
        "\\\\server\\share",
        "\\\\?\\C:\\folder",
        "\\\\.\\C:\\folder",
    ],
)
def test_invalid_root_paths_are_rejected(path):
    with pytest.raises(SecureFilesystemError):
        WindowsSecureDirectory(path)


def test_identity_mismatch_is_rejected():
    secure = WindowsSecureDirectory(_storage_root())

    try:
        actual = secure.get_identity()
        wrong = type(actual)(
            backend=actual.backend,
            volume_id=actual.volume_id,
            file_id=actual.file_id + 1,
            object_type=actual.object_type,
        )

        with pytest.raises(IdentityMismatchError):
            secure.verify_identity(wrong)
    finally:
        secure.close()


def test_current_user_sid_returns_valid_windows_sid():
    secure = WindowsSecureDirectory(_storage_root())

    try:
        sid = secure._current_user_sid()

        assert isinstance(sid, str)
        assert sid.startswith("S-1-")
        assert len(sid) >= 5
    finally:
        secure.close()



def _token_type(secure, token):
    token_type = __import__("ctypes").wintypes.DWORD()
    required = __import__("ctypes").wintypes.DWORD()

    ok = secure._advapi32.GetTokenInformation(
        token,
        8,  # TokenType
        __import__("ctypes").byref(token_type),
        __import__("ctypes").sizeof(token_type),
        __import__("ctypes").byref(required),
    )
    assert ok, "GetTokenInformation(TokenType) failed"
    return token_type.value


def _assert_token_closed(secure, token):
    import ctypes

    token_type = ctypes.wintypes.DWORD()
    required = ctypes.wintypes.DWORD()

    ok = secure._advapi32.GetTokenInformation(
        token,
        8,
        ctypes.byref(token_type),
        ctypes.sizeof(token_type),
        ctypes.byref(required),
    )
    assert not ok, "Token handle remained usable after context exit"


def test_impersonation_token_has_expected_type_and_is_closed():
    secure = WindowsSecureDirectory(_storage_root())

    try:
        with secure._impersonation_token() as token:
            assert token.value
            assert _token_type(secure, token) == 2  # TokenImpersonation

        _assert_token_closed(secure, token)
    finally:
        secure.close()


def test_impersonation_token_is_closed_after_body_exception():
    secure = WindowsSecureDirectory(_storage_root())
    captured = []

    try:
        with pytest.raises(RuntimeError, match="test exception"):
            with secure._impersonation_token() as token:
                captured.append(token.value)
                raise RuntimeError("test exception")

        assert len(captured) == 1
        assert captured[0]
        _assert_token_closed(secure, __import__("ctypes").wintypes.HANDLE(captured[0]))
    finally:
        secure.close()




def test_local_free_failure_is_raised_without_primary_exception(monkeypatch):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    secure._kernel32 = SimpleNamespace(LocalFree=lambda pointer: 1)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)

    with pytest.raises(SecureFilesystemUnavailable, match="WinError 5"):
        secure._local_free(ctypes.c_void_p(123), "test allocation")


def test_local_free_failure_preserves_primary_exception(monkeypatch):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    secure._kernel32 = SimpleNamespace(LocalFree=lambda pointer: 1)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)

    with pytest.raises(RuntimeError, match="original operation"):
        try:
            raise RuntimeError("original operation")
        except RuntimeError as primary:
            secure._local_free(ctypes.c_void_p(123), "test allocation")
            assert len(primary._eva_cleanup_errors) == 1
            assert "WinError 5" in str(primary._eva_cleanup_errors[0])
            raise


def test_both_token_close_failures_preserve_body_exception(monkeypatch):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    closed_handles = []

    def assign_handle(output_pointer, value):
        ctypes.cast(
            output_pointer, ctypes.POINTER(wintypes.HANDLE)
        ).contents.value = value

    def open_process_token(process, access, output_pointer):
        assign_handle(output_pointer, 101)
        return True

    def duplicate_token(source, access, attributes, level, token_type,
                        output_pointer):
        assign_handle(output_pointer, 202)
        return True

    def close_handle(handle):
        closed_handles.append(handle.value)
        return False

    secure._kernel32 = SimpleNamespace(
        GetCurrentProcess=lambda: wintypes.HANDLE(999),
        CloseHandle=close_handle,
    )
    secure._advapi32 = SimpleNamespace(
        OpenProcessToken=open_process_token,
        DuplicateTokenEx=duplicate_token,
    )
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 6)

    with pytest.raises(RuntimeError, match="body operation failed") as caught:
        with secure._impersonation_token():
            raise RuntimeError("body operation failed")

    assert closed_handles == [202, 101]

    cleanup_errors = caught.value._eva_cleanup_errors
    assert len(cleanup_errors) == 2
    assert "impersonation token" in str(cleanup_errors[0])
    assert "source process token" in str(cleanup_errors[1])
    assert all("WinError 6" in str(error) for error in cleanup_errors)

def test_cleanup_failure_is_raised_without_primary_exception():
    with pytest.raises(SecureFilesystemUnavailable):
        WindowsSecureDirectory._report_cleanup_failure(
            None, "test cleanup failure"
        )


def test_cleanup_failure_is_attached_to_primary_exception():
    primary = RuntimeError("original operation failed")

    WindowsSecureDirectory._report_cleanup_failure(
        primary, "test handle close failed"
    )

    assert str(primary) == "original operation failed"
    errors = getattr(primary, "_eva_cleanup_errors")
    assert len(errors) == 1
    assert "test handle close failed" in str(errors[0])


def _accesscheck_test_instance(monkeypatch, access_check):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    secure._advapi32 = SimpleNamespace(AccessCheck=access_check)

    @contextmanager
    def fake_impersonation_token():
        yield wintypes.HANDLE(123)

    monkeypatch.setattr(
        secure, "_impersonation_token", fake_impersonation_token
    )
    return secure


def test_accesscheck_allows_required_directory_access(monkeypatch):
    def fake_access_check(*args):
        granted_access = ctypes.cast(
            args[6], ctypes.POINTER(wintypes.DWORD)
        )
        access_status = ctypes.cast(
            args[7], ctypes.POINTER(wintypes.BOOL)
        )
        granted_access.contents.value = args[2]
        access_status.contents.value = True
        return 1

    secure = _accesscheck_test_instance(monkeypatch, fake_access_check)

    secure._check_effective_directory_access(ctypes.c_void_p(456))


def test_accesscheck_rejects_incomplete_granted_access(monkeypatch):
    def fake_access_check(*args):
        granted_access = ctypes.cast(
            args[6], ctypes.POINTER(wintypes.DWORD)
        )
        access_status = ctypes.cast(
            args[7], ctypes.POINTER(wintypes.BOOL)
        )
        granted_access.contents.value = 0
        access_status.contents.value = True
        return 1

    secure = _accesscheck_test_instance(monkeypatch, fake_access_check)

    with pytest.raises(SecureFilesystemError, match="lacks required"):
        secure._check_effective_directory_access(ctypes.c_void_p(456))


def test_inherit_only_ace_does_not_apply_to_current_object():
    assert not WindowsSecureDirectory._ace_applies_to_object(0x08)


def test_inheritable_ace_without_inherit_only_applies_to_current_object():
    assert WindowsSecureDirectory._ace_applies_to_object(0x03)


def test_accesscheck_rejects_missing_directory_access(monkeypatch):
    def fake_access_check(*args):
        access_status = ctypes.cast(
            args[7], ctypes.POINTER(wintypes.BOOL)
        )
        access_status.contents.value = False
        return 1

    secure = _accesscheck_test_instance(monkeypatch, fake_access_check)

    with pytest.raises(SecureFilesystemError, match="lacks required"):
        secure._check_effective_directory_access(ctypes.c_void_p(456))


def test_accesscheck_api_failure_fails_closed(monkeypatch):
    def fake_access_check(*args):
        return 0

    secure = _accesscheck_test_instance(monkeypatch, fake_access_check)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)

    with pytest.raises(
        SecureFilesystemUnavailable, match="AccessCheck API failed"
    ):
        secure._check_effective_directory_access(ctypes.c_void_p(456))

def test_constructor_cleanup_preserves_primary_error_and_retries_failed_handle(
    monkeypatch,
):
    import ctypes
    from types import SimpleNamespace
    from ctypes import wintypes

    from src.deep_learning.windows_secure_fs import WindowsSecureDirectory

    first_handle = wintypes.HANDLE(601)
    second_handle = wintypes.HANDLE(602)

    handles = iter([first_handle, second_handle])
    close_results = {601: 0, 602: -1}
    close_attempts = []
    inspect_count = 0

    def fake_nt_close(handle):
        value = handle.value
        close_attempts.append(value)
        return close_results[value]

    fake_dll = SimpleNamespace(NtClose=fake_nt_close)

    monkeypatch.setattr(
        ctypes,
        "WinDLL",
        lambda *args, **kwargs: fake_dll,
    )
    monkeypatch.setattr(
        WindowsSecureDirectory,
        "_configure_apis",
        lambda self: None,
    )
    monkeypatch.setattr(
        WindowsSecureDirectory,
        "_parse_root",
        staticmethod(lambda root: ("storage",)),
    )
    monkeypatch.setattr(
        WindowsSecureDirectory,
        "_nt_open",
        lambda self, *args, **kwargs: next(handles),
    )

    def fake_inspect(self, handle):
        nonlocal inspect_count
        inspect_count += 1
        if inspect_count == 2:
            raise RuntimeError("original initialization failure")

    monkeypatch.setattr(
        WindowsSecureDirectory,
        "_inspect_directory",
        fake_inspect,
    )

    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)

    with pytest.raises(
        RuntimeError,
        match="original initialization failure",
    ) as caught:
        secure.__init__("C:\\storage")

    assert close_attempts == [602, 601]
    assert len(caught.value._eva_cleanup_errors) == 1
    assert "Constructor handle cleanup failed" in str(
        caught.value._eva_cleanup_errors[0]
    )
    assert secure._handles == [second_handle]

    close_results[602] = 0
    close_attempts.clear()

    secure.close()

    assert close_attempts == [602]
    assert secure._handles == []
    assert secure._orphan_handles == []

def _mkdir_secure_test_instance(monkeypatch):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    identity = SimpleNamespace(
        backend="windows",
        volume_id=1,
        file_id=123,
        object_type="directory",
    )
    child = wintypes.HANDLE(222)
    closed = []
    deleted = []

    @contextmanager
    def parent_handle(relative_path, *, directory_access=0):
        assert relative_path == "datasets"
        assert directory_access == WindowsSecureDirectory._FILE_ADD_SUBDIRECTORY
        yield "datasets", wintypes.HANDLE(111)

    monkeypatch.setattr(secure, "_parent_handle", parent_handle)
    monkeypatch.setattr(
        secure,
        "_nt_open",
        lambda name, parent, **kwargs: child,
    )
    monkeypatch.setattr(secure, "_identity", lambda handle, object_type: identity)
    monkeypatch.setattr(secure, "_inspect_directory", lambda handle: None)
    monkeypatch.setattr(secure, "_validate_root_dacl", lambda handle: None)
    monkeypatch.setattr(
        secure,
        "delete_directory",
        lambda path, *, expected_identity=None: deleted.append(
            (path, expected_identity)
        ),
    )
    secure._ntdll = SimpleNamespace(NtClose=lambda handle: closed.append(handle) or 0)
    secure._orphan_handles = []

    original_close_handles = secure._close_handles

    def tracked_close_handles(handles, resource):
        materialized = list(handles)
        closed.extend(materialized)
        return original_close_handles(materialized, resource)

    monkeypatch.setattr(secure, "_close_handles", tracked_close_handles)
    return secure, identity, closed, deleted


def test_mkdir_exclusive_validates_and_closes_new_directory(monkeypatch):
    secure, identity, closed, deleted = _mkdir_secure_test_instance(monkeypatch)

    assert secure.mkdir_exclusive("datasets") is None
    assert len(closed) == 2
    assert deleted == []


def test_mkdir_exclusive_rolls_back_when_dacl_validation_fails(monkeypatch):
    secure, identity, closed, deleted = _mkdir_secure_test_instance(monkeypatch)
    monkeypatch.setattr(
        secure,
        "_validate_root_dacl",
        lambda handle: (_ for _ in ()).throw(
            SecureFilesystemError("unsafe DACL")
        ),
    )

    with pytest.raises(SecureFilesystemError, match="unsafe DACL"):
        secure.mkdir_exclusive("datasets")

    assert deleted == [("datasets", identity)]


def test_mkdir_exclusive_does_not_blindly_delete_without_identity(monkeypatch):
    secure, identity, closed, deleted = _mkdir_secure_test_instance(monkeypatch)
    monkeypatch.setattr(
        secure,
        "_identity",
        lambda handle, object_type: (_ for _ in ()).throw(
            SecureFilesystemError("identity unavailable")
        ),
    )

    with pytest.raises(SecureFilesystemError, match="identity unavailable"):
        secure.mkdir_exclusive("datasets")

    assert deleted == []
    assert len(closed) == 2


def test_mkdir_exclusive_rolls_back_on_real_close_cleanup_failure(monkeypatch):
    secure, identity, closed, deleted = _mkdir_secure_test_instance(monkeypatch)
    monkeypatch.setattr(
        secure,
        "_nt_close_status",
        lambda handle, resource: "simulated native close failure",
    )

    with pytest.raises(
        SecureFilesystemUnavailable,
        match="Windows handle cleanup failed",
    ):
        secure.mkdir_exclusive("datasets")

    assert len(secure._orphan_handles) == 1
    assert secure._orphan_handles[0].value == 222
    assert deleted == [("datasets", identity)]


def test_mkdir_exclusive_preserves_validation_error_if_rollback_fails(monkeypatch):
    secure, identity, closed, deleted = _mkdir_secure_test_instance(monkeypatch)

    def fail_rollback(path, *, expected_identity=None):
        raise SecureFilesystemUnavailable("rollback failed")

    monkeypatch.setattr(secure, "delete_directory", fail_rollback)
    monkeypatch.setattr(
        secure,
        "_validate_root_dacl",
        lambda handle: (_ for _ in ()).throw(
            SecureFilesystemError("unsafe DACL")
        ),
    )

    with pytest.raises(SecureFilesystemError, match="unsafe DACL") as caught:
        secure.mkdir_exclusive("datasets")

    cleanup_errors = getattr(caught.value, "_eva_cleanup_errors", [])
    assert any("rollback failed" in str(error) for error in cleanup_errors)


def test_mkdir_exclusive_rolls_back_when_parent_handle_cleanup_fails(monkeypatch):
    secure, identity, closed, deleted = _mkdir_secure_test_instance(monkeypatch)

    @contextmanager
    def parent_handle(relative_path, *, directory_access=0):
        yield "datasets", wintypes.HANDLE(111)
        raise SecureFilesystemUnavailable("parent handle cleanup failed")

    monkeypatch.setattr(secure, "_parent_handle", parent_handle)

    with pytest.raises(
        SecureFilesystemUnavailable,
        match="parent handle cleanup failed",
    ):
        secure.mkdir_exclusive("datasets")

    assert deleted == [("datasets", identity)]


def test_atomic_write_reports_unverified_temp_file_cleanup(monkeypatch):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    closed = []
    diagnostics = []

    def fail_identity(handle):
        raise SecureFilesystemError("identity lookup failed")

    monkeypatch.setattr(secure, "create_exclusive", lambda path: 222)
    monkeypatch.setattr(secure, "get_file_identity", fail_identity)
    monkeypatch.setattr(secure, "close_file", lambda handle: closed.append(handle))
    monkeypatch.setattr(
        secure,
        "_report_cleanup_failure",
        lambda primary, message: diagnostics.append(message),
    )

    with pytest.raises(SecureFilesystemError, match="identity lookup failed"):
        secure.atomic_write("datasets/model.bin", b"payload")

    assert closed == [222]
    assert any("identity could not be established" in item for item in diagnostics)


def test_atomic_write_removes_temporary_file_after_write_failure(monkeypatch):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    identity = SimpleNamespace(
        backend="windows",
        volume_id=1,
        file_id=456,
        object_type="file",
    )
    closed = []
    deleted = []
    temporary_paths = []

    monkeypatch.setattr(
        secure,
        "create_exclusive",
        lambda path: temporary_paths.append(path) or 333,
    )
    monkeypatch.setattr(secure, "get_file_identity", lambda handle: identity)
    monkeypatch.setattr(
        secure,
        "write_file",
        lambda handle, data: (_ for _ in ()).throw(
            SecureFilesystemError("simulated write failure")
        ),
    )
    monkeypatch.setattr(secure, "close_file", lambda handle: closed.append(handle))
    monkeypatch.setattr(
        secure,
        "delete_file",
        lambda path, *, expected_identity=None: deleted.append(
            (path, expected_identity)
        ),
    )

    with pytest.raises(SecureFilesystemError, match="simulated write failure"):
        secure.atomic_write("datasets/model.bin", b"payload")

    assert closed == [333]
    assert deleted == [
        ("datasets/model.bin", identity),
        (temporary_paths[0], identity),
    ]
    assert temporary_paths[0].startswith("datasets/.secure-")


def test_create_exclusive_accepts_posix_mode_argument(monkeypatch):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    calls = []
    monkeypatch.setattr(
        secure,
        "_open_file",
        lambda path, **kwargs: calls.append((path, kwargs)) or 444,
    )

    assert secure.create_exclusive("datasets/model.bin", 0o640) == 444
    assert calls == [
        (
            "datasets/model.bin",
            {
                "create": True,
                "file_access": WindowsSecureDirectory._FILE_WRITE_DATA,
            },
        )
    ]


@pytest.mark.parametrize("mode", [-1, 0o1000, True, "600", None])
def test_create_exclusive_rejects_invalid_mode(mode):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    with pytest.raises(SecureFilesystemError, match="mode must be"):
        secure.create_exclusive("datasets/model.bin", mode)


def test_mkdir_exclusive_accepts_posix_mode_argument(monkeypatch):
    secure, identity, closed, deleted = _mkdir_secure_test_instance(monkeypatch)

    assert secure.mkdir_exclusive("datasets", mode=0o750) is None
    # The test helper records both the close request and the fake NtClose call.
    assert {handle.value for handle in closed} == {222}
    assert deleted == []


@pytest.mark.parametrize("mode", [-1, 0o1000, True, "700", None])
def test_mkdir_exclusive_rejects_invalid_mode(monkeypatch, mode):
    secure, identity, closed, deleted = _mkdir_secure_test_instance(monkeypatch)

    with pytest.raises(SecureFilesystemError, match="mode must be"):
        secure.mkdir_exclusive("datasets", mode=mode)

    assert closed == []
    assert deleted == []


@pytest.mark.parametrize("mode", [-1, 0o1000, True, "600", None])
def test_atomic_write_rejects_invalid_mode(mode):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    with pytest.raises(SecureFilesystemError, match="mode must be"):
        secure.atomic_write("datasets/model.bin", b"payload", mode=mode)


@pytest.mark.parametrize("replace", [1, "yes", None])
def test_atomic_write_rejects_non_boolean_replace(replace):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    with pytest.raises(SecureFilesystemError, match="replace must be"):
        secure.atomic_write(
            "datasets/model.bin",
            b"payload",
            replace=replace,
        )


@pytest.mark.parametrize(
    "unsafe",
    [
        "../outside.txt",
        "/absolute.txt",
        "a/../b",
        "a//b",
        "a\\\\b",
        "C:/absolute.txt",
        "file.txt:alternate-stream",
        "dir:/file.txt",
        "",
    ],
)
def test_rejects_unsafe_relative_paths(unsafe):
    with pytest.raises(SecureFilesystemError):
        WindowsSecureDirectory._relative_parts(unsafe)


def test_parent_handle_rejects_directory_replacement_during_resolution(monkeypatch):
    import threading

    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    secure._lock = threading.RLock()
    secure._closed = False
    secure._handles = [wintypes.HANDLE(100)]

    opened = []
    closed = []

    def open_directory(name, parent, **kwargs):
        assert name == "datasets"
        assert parent.value == 100
        handle = wintypes.HANDLE(101 + len(opened))
        opened.append(handle)
        return handle

    monkeypatch.setattr(secure, "_nt_open", open_directory)
    monkeypatch.setattr(secure, "_inspect_directory", lambda handle: None)
    monkeypatch.setattr(secure, "_validate_root_dacl", lambda handle: None)
    monkeypatch.setattr(
        secure,
        "_identity",
        lambda handle, object_type="directory": SimpleNamespace(
            backend="windows",
            volume_id=1,
            file_id=handle.value,
            object_type=object_type,
        ),
    )
    monkeypatch.setattr(
        secure,
        "_close_handles",
        lambda handles, resource: closed.extend(list(handles)),
    )

    with pytest.raises(
        IdentityMismatchError,
        match="Parent directory identity changed",
    ):
        with secure._parent_handle("datasets/model.bin"):
            pytest.fail("A replaced parent directory must not be yielded.")

    assert len(opened) == 2
    assert {handle.value for handle in closed} == {101, 102}


def test_open_file_rejects_directory_replacement_during_resolution(monkeypatch):
    import threading

    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    secure._lock = threading.RLock()
    secure._closed = False
    secure._handles = [wintypes.HANDLE(100)]

    opened = []
    closed = []

    def open_directory(name, parent, **kwargs):
        assert name == "datasets"
        assert parent.value == 100
        handle = wintypes.HANDLE(201 + len(opened))
        opened.append(handle)
        return handle

    monkeypatch.setattr(secure, "_nt_open", open_directory)
    monkeypatch.setattr(secure, "_inspect_directory", lambda handle: None)
    monkeypatch.setattr(secure, "_validate_root_dacl", lambda handle: None)
    monkeypatch.setattr(
        secure,
        "_identity",
        lambda handle, object_type="directory": SimpleNamespace(
            backend="windows",
            volume_id=1,
            file_id=handle.value,
            object_type=object_type,
        ),
    )
    monkeypatch.setattr(
        secure,
        "_close_handles",
        lambda handles, resource: closed.extend(list(handles)),
    )

    with pytest.raises(
        IdentityMismatchError,
        match="Parent directory identity changed during file path resolution",
    ):
        secure.open_read("datasets/model.bin")

    assert len(opened) == 2
    assert {handle.value for handle in closed} == {201, 202}


def test_atomic_write_rolls_back_destination_if_rename_published_before_error(
    monkeypatch,
):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    identity = SimpleNamespace(
        backend="windows",
        volume_id=1,
        file_id=789,
        object_type="file",
    )
    deleted = []
    temporary_paths = []

    monkeypatch.setattr(
        secure,
        "create_exclusive",
        lambda path: temporary_paths.append(path) or 444,
    )
    monkeypatch.setattr(secure, "get_file_identity", lambda handle: identity)
    monkeypatch.setattr(secure, "write_file", lambda handle, data: len(data))
    monkeypatch.setattr(secure, "flush_file", lambda handle: None)
    monkeypatch.setattr(secure, "close_file", lambda handle: None)

    def rename_then_fail(source, destination, *, replace, expected_identity):
        assert source == temporary_paths[0]
        assert destination == "datasets/final.bin"
        assert expected_identity == identity
        raise IdentityMismatchError("simulated post-rename verification failure")

    monkeypatch.setattr(secure, "rename", rename_then_fail)

    def delete_file(path, *, expected_identity=None):
        deleted.append((path, expected_identity))
        raise FileNotFoundError(path)

    monkeypatch.setattr(secure, "delete_file", delete_file)

    with pytest.raises(
        IdentityMismatchError,
        match="post-rename verification failure",
    ):
        secure.atomic_write("datasets/final.bin", b"payload")

    assert deleted == [
        ("datasets/final.bin", identity),
        (temporary_paths[0], identity),
    ]


def test_validate_private_file_accepts_securely_created_file():
    secure = WindowsSecureDirectory(_storage_root())
    relative_path = f"private-file-validation-{uuid.uuid4().hex}.tmp"
    try:
        handle = secure.create_exclusive(relative_path)
        secure.close_file(handle)

        validated = secure.validate_private_file(relative_path)
        assert validated.object_type == "file"
    finally:
        try:
            secure.delete_file(relative_path)
        except FileNotFoundError:
            pass
        secure.close()



def test_delete_verifies_digest_on_the_same_native_handle():
    import hashlib

    secure = WindowsSecureDirectory(_storage_root())
    relative_path = f"delete-digest-{uuid.uuid4().hex}.tmp"
    payload = b"verified Windows CAD payload"
    identity = None
    original_nt_open = secure._nt_open
    digest_share_modes = []

    def track_nt_open(name, parent=None, **kwargs):
        if kwargs.get("share_access") is not None:
            digest_share_modes.append(kwargs["share_access"])
        return original_nt_open(name, parent, **kwargs)

    secure._nt_open = track_nt_open
    try:
        handle = secure.create_exclusive(relative_path)
        secure.write_file(handle, payload)
        secure.flush_file(handle)
        identity = secure.get_file_identity(handle)
        secure.close_file(handle)

        with pytest.raises(
            IdentityMismatchError,
            match="content changed after backup",
        ):
            secure.delete_file(
                relative_path,
                expected_identity=identity,
                expected_sha256=hashlib.sha256(b"stale backup").hexdigest(),
            )

        read_handle = secure.open_read(relative_path)
        try:
            assert secure.read_file(read_handle, len(payload)) == payload
        finally:
            secure.close_file(read_handle)

        secure.delete_file(
            relative_path,
            expected_identity=identity,
            expected_sha256=hashlib.sha256(payload).hexdigest(),
        )
        assert digest_share_modes == [0x1 | 0x4, 0x1 | 0x4]
    finally:
        try:
            secure.delete_file(relative_path)
        except FileNotFoundError:
            pass
        secure.close()


@pytest.mark.parametrize("digest", ["", "g" * 64, "A" * 64, "0" * 63])
def test_delete_rejects_malformed_expected_digest(digest):
    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    with pytest.raises(SecureFilesystemError, match="Invalid expected SHA-256"):
        secure._delete_entry(
            "file.bin",
            directory=False,
            expected_sha256=digest,
        )
