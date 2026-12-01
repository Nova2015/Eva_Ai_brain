"""Tests for the cross-platform handle-relative Deep Learning storage adapter."""

import os
import uuid
from pathlib import Path

import pytest

from src.deep_learning.secure_fs import SecureFilesystemError
from src.deep_learning.storage import SecureStorageDirectory, open_dataset_storage


@pytest.fixture
def storage_root(tmp_path):
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            pytest.skip("LOCALAPPDATA is unavailable.")
        root = Path(local) / "EVA" / "DeepLearning"
        if not root.is_dir():
            pytest.skip("EVA DeepLearning storage root is unavailable.")
        return root

    root = tmp_path / "secure-root"
    root.mkdir(mode=0o700)
    return root


def _prefix():
    return ".pytest-storage-" + uuid.uuid4().hex


def test_secure_storage_atomic_write_read_and_replace(storage_root):
    prefix = _prefix()
    destination = prefix + "/model.json"

    with SecureStorageDirectory(storage_root) as storage:
        storage.ensure_directory(prefix)
        storage.atomic_write(destination, b'{"version":1}')

        assert storage.read_bytes(destination) == b'{"version":1}'
        with pytest.raises(FileExistsError):
            storage.atomic_write(destination, b'{"version":2}')

        storage.atomic_write(destination, b'{"version":2}', replace=True)
        assert storage.read_bytes(destination) == b'{"version":2}'

        identity = storage.file_identity(destination)
        assert identity.object_type == "file"
        assert identity.backend == ("windows" if os.name == "nt" else "posix")

        storage.delete_file(destination)
        with pytest.raises((FileNotFoundError, SecureFilesystemError)):
            storage.read_bytes(destination)


def test_secure_storage_ensures_nested_private_directories(storage_root):
    prefix = _prefix()
    nested = prefix + "/processed/dataset"

    with SecureStorageDirectory(storage_root) as storage:
        storage.ensure_directory_tree(nested)
        storage.ensure_directory_tree(nested)
        storage.atomic_write(nested + "/prepared.json", b'{"ok":true}')
        assert storage.read_bytes(nested + "/prepared.json") == b'{"ok":true}'


def test_secure_storage_read_limit_is_enforced(storage_root):
    destination = _prefix() + ".bin"
    with SecureStorageDirectory(storage_root) as storage:
        storage.atomic_write(destination, b"1234")
        with pytest.raises(SecureFilesystemError, match="read limit"):
            storage.read_bytes(destination, max_bytes=3)
        storage.delete_file(destination)


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink test")
def test_secure_storage_rejects_existing_symlink_directory(storage_root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = storage_root / (_prefix() + "-link")
    link.symlink_to(outside, target_is_directory=True)

    try:
        with SecureStorageDirectory(storage_root) as storage:
            with pytest.raises(SecureFilesystemError):
                storage.ensure_directory_tree(link.name + "/nested")
    finally:
        link.unlink()


@pytest.mark.parametrize(
    "unsafe",
    ["", "../outside", "/absolute", "a/../b", "a//b", "a\\\\b", "C:/drive", "file:stream"],
)
def test_secure_storage_rejects_nonportable_relative_paths(storage_root, unsafe):
    with SecureStorageDirectory(storage_root) as storage:
        with pytest.raises(SecureFilesystemError):
            storage.atomic_write(unsafe, b"x")


def test_secure_storage_rejects_read_size_outside_contract(storage_root):
    with SecureStorageDirectory(storage_root) as storage:
        with pytest.raises(ValueError, match="max_bytes"):
            storage.read_bytes(_prefix() + ".bin", max_bytes=-1)


@pytest.mark.skipif(os.name != "posix", reason="POSIX storage bootstrap test")
def test_open_dataset_storage_creates_missing_root_securely(tmp_path, monkeypatch):
    import src.deep_learning.storage as storage_module

    root = tmp_path / "new-storage-parent" / "datasets"
    monkeypatch.setattr(storage_module, "get_dataset_root", lambda: root)

    with open_dataset_storage() as storage:
        assert storage.root == root
        assert root.is_dir()
        assert (root.stat().st_mode & 0o777) == 0o700
        storage.atomic_write("bootstrap-check.bin", b"ready")
        assert storage.read_bytes("bootstrap-check.bin") == b"ready"
