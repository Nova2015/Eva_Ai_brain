"""Windows native file I/O, rename and deletion integration tests."""

import os
import uuid
from pathlib import Path

import pytest

from src.deep_learning.secure_fs import (
    IdentityMismatchError,
    SecureFilesystemError,
)
from src.deep_learning.windows_secure_fs import WindowsSecureDirectory


pytestmark = pytest.mark.skipif(
    os.name != "nt",
    reason="Windows native backend tests require Windows.",
)


def _storage_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        pytest.skip("LOCALAPPDATA is unavailable.")

    root = Path(local) / "EVA" / "DeepLearning"
    if not root.is_dir():
        pytest.skip("Existing EVA DeepLearning storage root is unavailable.")
    return root


def _name(prefix: str) -> str:
    return f".pytest-{prefix}-{uuid.uuid4().hex}.bin"


def _open_secure():
    return WindowsSecureDirectory(_storage_root())


def test_native_write_flush_and_read_round_trip():
    payload = b"EVA Windows native I/O\x00payload" * 4096
    with _open_secure() as secure:
        name = _name("roundtrip")
        writer = secure.create_exclusive(name)
        try:
            assert secure.write_file(writer, payload) == len(payload)
            secure.flush_file(writer)
        finally:
            secure.close_file(writer)

        reader = secure.open_read(name)
        try:
            assert secure.read_file(reader, len(payload) + 32) == payload
            assert secure.read_file(reader, 1) == b""
        finally:
            secure.close_file(reader)

        secure.delete_file(name)


def test_read_only_handle_rejects_write_and_flush():
    with _open_secure() as secure:
        name = _name("readonly")
        writer = secure.create_exclusive(name)
        secure.close_file(writer)

        reader = secure.open_read(name)
        try:
            with pytest.raises(SecureFilesystemError, match="does not grant write access"):
                secure.write_file(reader, b"no")
            with pytest.raises(SecureFilesystemError, match="does not grant flush access"):
                secure.flush_file(reader)
        finally:
            secure.close_file(reader)
            secure.delete_file(name)


def test_write_only_handle_rejects_read():
    with _open_secure() as secure:
        name = _name("writeonly")
        writer = secure.create_exclusive(name)
        try:
            with pytest.raises(SecureFilesystemError, match="does not grant read access"):
                secure.read_file(writer, 1)
        finally:
            secure.close_file(writer)
            secure.delete_file(name)


def test_rename_moves_file_and_preserves_identity():
    with _open_secure() as secure:
        source = _name("rename-source")
        destination = _name("rename-destination")
        writer = secure.create_exclusive(source)
        try:
            secure.write_file(writer, b"rename-payload")
            secure.flush_file(writer)
            original_identity = secure.get_file_identity(writer)
        finally:
            secure.close_file(writer)

        moved_identity = secure.rename(
            source,
            destination,
            expected_identity=original_identity,
        )
        assert moved_identity == original_identity

        reader = secure.open_read(destination)
        try:
            assert secure.read_file(reader, 128) == b"rename-payload"
        finally:
            secure.close_file(reader)

        with pytest.raises(FileNotFoundError):
            secure.open_read(source)
        secure.delete_file(destination, expected_identity=original_identity)


def test_rename_without_replace_rejects_existing_destination():
    with _open_secure() as secure:
        source = _name("no-replace-source")
        destination = _name("no-replace-destination")
        first = secure.create_exclusive(source)
        second = secure.create_exclusive(destination)
        secure.close_file(first)
        secure.close_file(second)

        try:
            with pytest.raises((FileExistsError, SecureFilesystemError)):
                secure.rename(source, destination, replace=False)
            # The source still exists; verify it remains openable.
            handle = secure.open_read(source)
            secure.close_file(handle)
        finally:
            secure.delete_file(source)
            secure.delete_file(destination)


def test_rename_replace_replaces_destination_atomically():
    with _open_secure() as secure:
        source = _name("replace-source")
        destination = _name("replace-destination")

        source_handle = secure.create_exclusive(source)
        try:
            secure.write_file(source_handle, b"new-content")
            secure.flush_file(source_handle)
            source_identity = secure.get_file_identity(source_handle)
        finally:
            secure.close_file(source_handle)

        destination_handle = secure.create_exclusive(destination)
        try:
            secure.write_file(destination_handle, b"old-content")
            secure.flush_file(destination_handle)
        finally:
            secure.close_file(destination_handle)

        result = secure.rename(
            source,
            destination,
            replace=True,
            expected_identity=source_identity,
        )
        assert result == source_identity

        reader = secure.open_read(destination)
        try:
            assert secure.read_file(reader, 128) == b"new-content"
            assert secure.get_file_identity(reader) == source_identity
        finally:
            secure.close_file(reader)

        secure.delete_file(destination, expected_identity=source_identity)


def test_delete_file_checks_expected_identity():
    with _open_secure() as secure:
        name = _name("delete-identity")
        handle = secure.create_exclusive(name)
        try:
            identity = secure.get_file_identity(handle)
        finally:
            secure.close_file(handle)

        wrong_identity = type(identity)(
            backend=identity.backend,
            volume_id=identity.volume_id,
            file_id=identity.file_id + 1,
            object_type=identity.object_type,
        )
        with pytest.raises(IdentityMismatchError):
            secure.delete_file(name, expected_identity=wrong_identity)

        secure.delete_file(name, expected_identity=identity)
        with pytest.raises(FileNotFoundError):
            secure.open_read(name)


def test_delete_directory_removes_only_empty_directory():
    with _open_secure() as secure:
        name = f".pytest-empty-dir-{uuid.uuid4().hex}"
        directory_path = _storage_root() / name
        os.mkdir(directory_path)

        # Pin the child directory to capture the identity through the same
        # native handle inspection used by the backend.
        child = secure._nt_open(
            name,
            secure._handles[-1],
            directory=True,
        )
        try:
            secure._inspect_directory(child)
            identity = secure._identity(child, object_type="directory")
        finally:
            secure._close_handles([child], "test directory handle")

        secure.delete_directory(name, expected_identity=identity)
        assert not directory_path.exists()


def test_close_retries_failed_handles_and_attempts_all_handles():
    import ctypes
    import threading
    from types import SimpleNamespace
    from ctypes import wintypes

    from src.deep_learning.windows_secure_fs import (
        WindowsSecureDirectory,
        SecureFilesystemError,
    )

    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    secure._lock = threading.RLock()
    secure._closed = False

    file_handle = 101
    orphan_handle = wintypes.HANDLE(202)
    directory_failed = wintypes.HANDLE(303)
    directory_ok = wintypes.HANDLE(404)

    secure._file_handles = {file_handle: object()}
    secure._file_handle_access = {file_handle: 3}
    secure._orphan_handles = [orphan_handle]
    secure._handles = [directory_failed, directory_ok]

    outcomes = {
        101: -1,
        202: 0,
        303: -1,
        404: 0,
    }
    attempted = []

    def fake_nt_close(handle):
        value = handle.value if hasattr(handle, "value") else int(handle)
        attempted.append(value)
        return outcomes[value]

    secure._ntdll = SimpleNamespace(NtClose=fake_nt_close)

    with pytest.raises(SecureFilesystemError):
        secure.close()

    assert attempted == [101, 202, 404, 303]
    assert 101 in secure._file_handles
    assert secure._file_handle_access[101] == 3
    assert secure._orphan_handles == []
    assert secure._handles == [directory_failed]

    outcomes[101] = 0
    outcomes[303] = 0
    attempted.clear()

    secure.close()

    assert attempted == [101, 303]
    assert secure._file_handles == {}
    assert secure._file_handle_access == {}
    assert secure._orphan_handles == []
    assert secure._handles == []

    secure.close()

def test_temporary_handle_cleanup_retains_failures_for_close_retry():
    import threading
    from types import SimpleNamespace
    from ctypes import wintypes

    from src.deep_learning.windows_secure_fs import (
        WindowsSecureDirectory,
        SecureFilesystemError,
    )

    secure = WindowsSecureDirectory.__new__(WindowsSecureDirectory)
    secure._lock = threading.RLock()
    secure._closed = False
    secure._file_handles = {}
    secure._file_handle_access = {}
    secure._orphan_handles = []
    secure._handles = []

    failed_handle = wintypes.HANDLE(501)
    successful_handle = wintypes.HANDLE(502)

    outcomes = {501: -1, 502: 0}
    attempted = []

    def fake_nt_close(handle):
        value = handle.value if hasattr(handle, "value") else int(handle)
        attempted.append(value)
        return outcomes[value]

    secure._ntdll = SimpleNamespace(NtClose=fake_nt_close)

    with pytest.raises(SecureFilesystemError):
        secure._close_handles(
            [failed_handle, successful_handle],
            "temporary directory handle",
        )

    assert attempted == [501, 502]
    assert secure._orphan_handles == [failed_handle]

    outcomes[501] = 0
    attempted.clear()

    secure.close()

    assert attempted == [501]
    assert secure._orphan_handles == []
    assert secure._handles == []

    secure.close()

def test_mkdir_exclusive_creates_new_directory_and_rejects_existing():
    with _open_secure() as secure:
        name = f".pytest-mkdir-{uuid.uuid4().hex}"
        secure.mkdir_exclusive(name)
        try:
            with pytest.raises(FileExistsError):
                secure.mkdir_exclusive(name)
        finally:
            secure.delete_directory(name)


def test_atomic_write_publishes_complete_file_without_temp_artifact():
    payload = b"EVA atomic publication\\x00payload" * 1024
    with _open_secure() as secure:
        destination = _name("atomic-write")
        secure.atomic_write(destination, payload)

        reader = secure.open_read(destination)
        try:
            assert secure.read_file(reader, len(payload) + 1) == payload
        finally:
            secure.close_file(reader)

        secure.delete_file(destination)


def test_atomic_write_is_no_clobber_by_default():
    with _open_secure() as secure:
        destination = _name("atomic-no-clobber")
        secure.atomic_write(destination, b"original")

        try:
            with pytest.raises(FileExistsError):
                secure.atomic_write(destination, b"replacement")

            reader = secure.open_read(destination)
            try:
                assert secure.read_file(reader, 64) == b"original"
            finally:
                secure.close_file(reader)
        finally:
            secure.delete_file(destination)


def test_atomic_write_replace_publishes_new_content():
    with _open_secure() as secure:
        destination = _name("atomic-replace")
        secure.atomic_write(destination, b"original")

        try:
            secure.atomic_write(destination, b"replacement", replace=True)

            reader = secure.open_read(destination)
            try:
                assert secure.read_file(reader, 64) == b"replacement"
            finally:
                secure.close_file(reader)
        finally:
            secure.delete_file(destination)


def test_concurrent_exclusive_creation_has_single_winner():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    workers = 12
    barrier = Barrier(workers)

    with _open_secure() as secure:
        destination = _name("concurrent-create")

        def create(index):
            barrier.wait()
            try:
                handle = secure.create_exclusive(destination)
            except FileExistsError:
                return None
            try:
                secure.write_file(handle, f"worker-{index}".encode())
                secure.flush_file(handle)
            finally:
                secure.close_file(handle)
            return index

        with ThreadPoolExecutor(max_workers=workers) as pool:
            winners = [result for result in pool.map(create, range(workers)) if result is not None]

        assert len(winners) == 1
        reader = secure.open_read(destination)
        try:
            assert secure.read_file(reader, 128).startswith(b"worker-")
        finally:
            secure.close_file(reader)
        secure.delete_file(destination)


def test_concurrent_atomic_publication_has_single_winner():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    workers = 12
    barrier = Barrier(workers)

    with _open_secure() as secure:
        destination = _name("concurrent-atomic")

        def publish(index):
            barrier.wait()
            try:
                secure.atomic_write(
                    destination,
                    f"worker-{index}".encode(),
                    replace=False,
                )
            except FileExistsError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(publish, range(workers)))

        assert sum(results) == 1
        reader = secure.open_read(destination)
        try:
            assert secure.read_file(reader, 128).startswith(b"worker-")
        finally:
            secure.close_file(reader)
        secure.delete_file(destination)


def test_nested_parent_path_revalidation_allows_stable_directory():
    with _open_secure() as secure:
        parent = ".pytest-parent-" + uuid.uuid4().hex
        destination = parent + "/payload.bin"

        secure.mkdir_exclusive(parent)
        try:
            secure.atomic_write(destination, b"nested-secure-payload")

            reader = secure.open_read(destination)
            try:
                assert secure.read_file(reader, 128) == b"nested-secure-payload"
            finally:
                secure.close_file(reader)

            secure.delete_file(destination)
        finally:
            secure.delete_directory(parent)


def test_file_and_directory_symlinks_are_rejected_without_following(tmp_path):
    with _open_secure() as secure:
        root = _storage_root()
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("outside-secret", encoding="utf-8")

        file_link = root / _name("file-link")
        directory_link = root / (".pytest-directory-link-" + uuid.uuid4().hex)

        try:
            os.symlink(secret, file_link)
            os.symlink(outside, directory_link, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            if file_link.is_symlink():
                file_link.unlink()
            if directory_link.is_symlink() or directory_link.exists():
                os.rmdir(directory_link)
            pytest.skip(f"Windows symlink creation is unavailable: {exc}")

        try:
            with pytest.raises(SecureFilesystemError):
                secure.open_read(file_link.name)

            with pytest.raises(SecureFilesystemError):
                secure.open_read(directory_link.name + "/secret.txt")

            assert secret.read_text(encoding="utf-8") == "outside-secret"
            assert not (outside / "escaped.txt").exists()
        finally:
            file_link.unlink()
            os.rmdir(directory_link)


def test_native_constructor_creates_missing_root_components_handle_relatively():
    parent = _storage_root() / (
        ".pytest-bootstrap-" + uuid.uuid4().hex
    )
    root = parent / "nested" / "datasets"
    payload_path = root / "bootstrap.bin"

    try:
        with WindowsSecureDirectory(root, create_missing=True) as secure:
            assert root.is_dir()
            handle = secure.create_exclusive("bootstrap.bin")
            try:
                assert secure.write_file(handle, b"secure-root") == len(b"secure-root")
            finally:
                secure.close_file(handle)

        assert payload_path.read_bytes() == b"secure-root"
    finally:
        if payload_path.exists():
            payload_path.unlink()
        if root.exists():
            os.rmdir(root)
        if root.parent.exists():
            os.rmdir(root.parent)
        if parent.exists():
            os.rmdir(parent)
