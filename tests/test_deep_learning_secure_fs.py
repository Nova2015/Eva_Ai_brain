import hashlib
import os
from pathlib import Path

import pytest

from src.deep_learning.storage import SecureStorageDirectory
from src.deep_learning.secure_fs import (
    SecureDirectory,
    SecureFilesystemError,
    SecureFilesystemUnavailable,
)


POSIX = os.name == "posix"


@pytest.fixture
def secure_root(tmp_path):
    root = tmp_path / "secure-root"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_storage_file_integrity_uses_secure_handle_and_sha256(secure_root):
    with SecureStorageDirectory(secure_root) as storage:
        storage.atomic_write("artifact.bin", b"eva-model-artifact")
        identity, digest = storage.file_integrity("artifact.bin")
        assert identity.object_type == "file"
        assert identity.backend == "posix"
        assert digest == hashlib.sha256(b"eva-model-artifact").hexdigest()


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_create_exclusive_and_read_regular_file(secure_root):
    with SecureDirectory(secure_root) as secure:
        secure.mkdir_exclusive("data")

        fd = secure.create_exclusive("data/input.csv")
        try:
            os.write(fd, b"x,y\n1,2\n")
        finally:
            os.close(fd)

        read_fd = secure.open_read("data/input.csv")
        try:
            assert os.read(read_fd, 100) == b"x,y\n1,2\n"
        finally:
            os.close(read_fd)


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_exclusive_create_does_not_overwrite(secure_root):
    with SecureDirectory(secure_root) as secure:
        fd = secure.create_exclusive("data.txt")
        os.write(fd, b"original")
        os.close(fd)

        with pytest.raises(FileExistsError):
            secure.create_exclusive("data.txt")

        read_fd = secure.open_read("data.txt")
        try:
            assert os.read(read_fd, 100) == b"original"
        finally:
            os.close(read_fd)


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
@pytest.mark.parametrize(
    "unsafe",
    [
        "../outside.txt",
        "/absolute.txt",
        "a/../b",
        "a//b",
        "a\\b",
        "C:/absolute.txt",
        "file.txt:alternate-stream",
    ],
)
def test_rejects_unsafe_relative_paths(secure_root, unsafe):
    with SecureDirectory(secure_root) as secure:
        with pytest.raises(SecureFilesystemError):
            secure.open_read(unsafe)


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_rejects_symlink_file(secure_root, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (secure_root / "linked.txt").symlink_to(outside)

    with SecureDirectory(secure_root) as secure:
        with pytest.raises(SecureFilesystemError):
            secure.open_read("linked.txt")


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_rejects_symlink_directory(secure_root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (secure_root / "linked-dir").symlink_to(outside, target_is_directory=True)

    with SecureDirectory(secure_root) as secure:
        with pytest.raises(SecureFilesystemError):
            secure.open_read("linked-dir/secret.txt")


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_atomic_write_no_clobber_and_explicit_replace(secure_root):
    with SecureDirectory(secure_root) as secure:
        secure.atomic_write("result.json", b'{"version":1}')

        with pytest.raises(FileExistsError):
            secure.atomic_write("result.json", b'{"version":2}')

        secure.atomic_write(
            "result.json",
            b'{"version":2}',
            replace=True,
        )

        fd = secure.open_read("result.json")
        try:
            assert os.read(fd, 100) == b'{"version":2}'
        finally:
            os.close(fd)


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_atomic_write_does_not_follow_destination_symlink(secure_root, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    (secure_root / "linked.txt").symlink_to(outside)

    with SecureDirectory(secure_root) as secure:
        with pytest.raises(OSError):
            secure.atomic_write("linked.txt", b"replacement")

        secure.atomic_write("linked.txt", b"replacement", replace=True)

    assert outside.read_text(encoding="utf-8") == "untouched"
    assert (secure_root / "linked.txt").read_bytes() == b"replacement"


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_rejects_group_or_world_writable_root(tmp_path):
    root = tmp_path / "insecure-root"
    root.mkdir(mode=0o700)
    root.chmod(0o777)

    try:
        with pytest.raises(SecureFilesystemError):
            SecureDirectory(root)
    finally:
        root.chmod(0o700)


def test_windows_backend_fails_closed():
    if os.name != "nt":
        pytest.skip("Windows-specific platform test")

    with pytest.raises(SecureFilesystemUnavailable):
        SecureDirectory(Path("C:/secure-root"))


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_concurrent_exclusive_creation_has_single_winner(secure_root):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    worker_count = 12
    barrier = Barrier(worker_count)

    with SecureDirectory(secure_root) as secure:
        def create_file(worker_id):
            barrier.wait()
            try:
                fd = secure.create_exclusive("shared.bin")
            except FileExistsError:
                return "exists"

            try:
                os.write(fd, str(worker_id).encode())
            finally:
                os.close(fd)

            return "created"

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            results = list(pool.map(create_file, range(worker_count)))

        assert results.count("created") == 1
        assert results.count("exists") == worker_count - 1

        fd = secure.open_read("shared.bin")
        try:
            content = os.read(fd, 100)
        finally:
            os.close(fd)

        assert content in [str(i).encode() for i in range(worker_count)]


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_parent_directory_replacement_race_does_not_escape_root(
    secure_root, tmp_path, monkeypatch
):
    import src.deep_learning.secure_fs as secure_fs_module

    data_dir = secure_root / "data"
    data_dir.mkdir(mode=0o700)

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o700)

    moved_dir = tmp_path / "moved-data"

    original_open = os.open
    race_triggered = False

    with SecureDirectory(secure_root) as secure:

        def racing_open(path, flags, *args, **kwargs):
            nonlocal race_triggered

            fd = original_open(path, flags, *args, **kwargs)

            if (
                path == "data"
                and kwargs.get("dir_fd") is not None
                and not race_triggered
            ):
                race_triggered = True
                os.rename(data_dir, moved_dir)
                os.symlink(outside_dir, data_dir)

            return fd

        monkeypatch.setattr(secure_fs_module.os, "open", racing_open)

        try:
            fd = secure.create_exclusive("data/escaped.txt")
        except SecureFilesystemError:
            pass
        else:
            os.close(fd)
            pytest.fail(
                "Operation succeeded after parent directory was moved "
                "outside the trusted root."
            )

    assert race_triggered
    assert not (moved_dir / "escaped.txt").exists()
    assert not (outside_dir / "escaped.txt").exists()


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_ancestor_symlink_is_rejected(tmp_path):
    from src.deep_learning.secure_fs import SecureDirectory

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir(mode=0o700)
    root = real_parent / "secure-root"
    root.mkdir(mode=0o700)

    alias = tmp_path / "alias"
    alias.symlink_to(real_parent, target_is_directory=True)

    with pytest.raises(OSError):
        SecureDirectory(alias / "secure-root")


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_insecure_parent_directory_permissions_are_rejected(tmp_path):
    from src.deep_learning.secure_fs import (
        SecureDirectory,
        SecureFilesystemError,
    )

    root = tmp_path / "secure-root"
    root.mkdir(mode=0o700)

    data_dir = root / "data"
    data_dir.mkdir(mode=0o700)
    data_dir.chmod(0o777)

    secure = SecureDirectory(root)
    try:
        with pytest.raises(SecureFilesystemError):
            secure.create_exclusive("data/blocked.bin")
    finally:
        secure.close()


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_concurrent_atomic_publication_has_single_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from src.deep_learning.secure_fs import SecureDirectory

    root = tmp_path / "secure-root"
    root.mkdir(mode=0o700)

    secure = SecureDirectory(root)
    workers = 12
    barrier = Barrier(workers)

    def publish(index):
        payload = f"worker-{index}".encode()
        barrier.wait()
        try:
            secure.atomic_write(
                "published.bin",
                payload,
                replace=False,
            )
            return ("success", payload)
        except FileExistsError:
            return ("exists", payload)

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(publish, range(workers)))

        successes = [r for r in results if r[0] == "success"]
        assert len(successes) == 1

        fd = secure.open_read("published.bin")
        try:
            actual = os.read(fd, 4096)
        finally:
            os.close(fd)

        assert actual == successes[0][1]
    finally:
        secure.close()


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_get_and_verify_file_identity(secure_root):
    from src.deep_learning.secure_fs import IdentityMismatchError

    with SecureDirectory(secure_root) as secure:
        fd = secure.create_exclusive("identity.txt")
        os.write(fd, b"identity")
        os.close(fd)

        identity = secure.get_identity("identity.txt")
        assert identity.backend == "posix"
        assert identity.object_type == "file"
        assert secure.verify_identity("identity.txt", identity) is True

        fd = secure.create_exclusive("replacement.txt")
        os.close(fd)
        os.replace(secure_root / "replacement.txt", secure_root / "identity.txt")

        with pytest.raises(IdentityMismatchError):
            secure.verify_identity("identity.txt", identity)


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_delete_file_requires_matching_identity(secure_root):
    from src.deep_learning.secure_fs import IdentityMismatchError

    with SecureDirectory(secure_root) as secure:
        fd = secure.create_exclusive("delete-me.txt")
        os.write(fd, b"payload")
        os.close(fd)

        identity = secure.get_identity("delete-me.txt")
        secure.delete_file("delete-me.txt", identity)

        with pytest.raises(FileNotFoundError):
            secure.get_identity("delete-me.txt")

        fd = secure.create_exclusive("keep.txt")
        os.write(fd, b"keep")
        os.close(fd)

        wrong_identity = secure.get_identity("keep.txt")
        wrong_identity = type(wrong_identity)(
            backend=wrong_identity.backend,
            volume_id=wrong_identity.volume_id,
            file_id=wrong_identity.file_id + 1,
            object_type=wrong_identity.object_type,
        )

        with pytest.raises(IdentityMismatchError):
            secure.delete_file("keep.txt", wrong_identity)

        read_fd = secure.open_read("keep.txt")
        try:
            assert os.read(read_fd, 100) == b"keep"
        finally:
            os.close(read_fd)


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_delete_directory_is_non_recursive(secure_root):
    with SecureDirectory(secure_root) as secure:
        secure.mkdir_exclusive("empty-dir")
        identity = secure.get_identity("empty-dir")
        secure.delete_directory("empty-dir", identity)

        with pytest.raises(FileNotFoundError):
            secure.get_identity("empty-dir")

        secure.mkdir_exclusive("non-empty")
        fd = secure.create_exclusive("non-empty/keep.txt")
        os.close(fd)

        with pytest.raises(OSError):
            secure.delete_directory("non-empty")

        assert secure.get_identity("non-empty").object_type == "directory"


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_delete_file_rejects_symlink(secure_root, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    (secure_root / "linked.txt").symlink_to(outside)

    with SecureDirectory(secure_root) as secure:
        with pytest.raises(SecureFilesystemError):
            secure.delete_file("linked.txt")

    assert outside.read_text(encoding="utf-8") == "untouched"


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_rename_no_clobber_and_identity(secure_root):
    from src.deep_learning.secure_fs import IdentityMismatchError

    with SecureDirectory(secure_root) as secure:
        fd = secure.create_exclusive("source.txt")
        os.write(fd, b"source-data")
        os.close(fd)

        identity = secure.get_identity("source.txt")
        moved_identity = secure.rename(
            "source.txt",
            "destination.txt",
            expected_identity=identity,
        )

        assert moved_identity == identity
        assert secure.get_identity("destination.txt") == identity

        with pytest.raises(FileNotFoundError):
            secure.get_identity("source.txt")

        fd = secure.create_exclusive("another.txt")
        os.write(fd, b"another")
        os.close(fd)

        with pytest.raises(FileExistsError):
            secure.rename("another.txt", "destination.txt")

        assert secure.get_identity("another.txt").object_type == "file"

        another_identity = secure.get_identity("another.txt")
        wrong_identity = type(another_identity)(
            backend=another_identity.backend,
            volume_id=another_identity.volume_id,
            file_id=another_identity.file_id + 1,
            object_type=another_identity.object_type,
        )
        with pytest.raises(IdentityMismatchError):
            secure.rename(
                "another.txt",
                "new-destination.txt",
                expected_identity=wrong_identity,
            )


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_rename_explicit_replace_is_atomic_and_does_not_follow_symlink(
    secure_root, tmp_path
):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-data", encoding="utf-8")

    with SecureDirectory(secure_root) as secure:
        fd = secure.create_exclusive("source.txt")
        os.write(fd, b"new-data")
        os.close(fd)

        (secure_root / "destination.txt").symlink_to(outside)

        identity = secure.rename(
            "source.txt",
            "destination.txt",
            replace=True,
        )

        assert identity == secure.get_identity("destination.txt")
        assert (secure_root / "destination.txt").read_bytes() == b"new-data"
        assert outside.read_text(encoding="utf-8") == "outside-data"


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_rename_rejects_symlink_source(secure_root, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-data", encoding="utf-8")
    (secure_root / "source-link.txt").symlink_to(outside)

    with SecureDirectory(secure_root) as secure:
        with pytest.raises(SecureFilesystemError):
            secure.rename("source-link.txt", "destination.txt")

    assert outside.read_text(encoding="utf-8") == "outside-data"
    assert not (secure_root / "destination.txt").exists()


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_concurrent_no_clobber_rename_has_single_winner(secure_root):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    worker_count = 8
    barrier = Barrier(worker_count)

    with SecureDirectory(secure_root) as secure:
        for index in range(worker_count):
            fd = secure.create_exclusive(f"source-{index}.txt")
            os.write(fd, f"payload-{index}".encode())
            os.close(fd)

        def publish(index):
            barrier.wait()
            try:
                secure.rename(
                    f"source-{index}.txt",
                    "published.txt",
                )
                return "renamed"
            except FileExistsError:
                return "exists"

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            results = list(pool.map(publish, range(worker_count)))

        assert results.count("renamed") == 1
        assert results.count("exists") == worker_count - 1

        fd = secure.open_read("published.txt")
        try:
            content = os.read(fd, 100)
        finally:
            os.close(fd)

        assert content.startswith(b"payload-")


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_create_missing_root_components_without_path_based_mkdir(tmp_path):
    root = tmp_path / "new-parent" / "new-root" / "datasets"

    with SecureDirectory(root, create_missing=True) as secure:
        assert root.is_dir()
        assert (root.stat().st_mode & 0o777) == 0o700
        fd = secure.create_exclusive("created.bin")
        os.write(fd, b"secure")
        os.close(fd)

    assert (root / "created.bin").read_bytes() == b"secure"


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_create_missing_root_rejects_symlink_component(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    link = tmp_path / "linked-parent"
    link.symlink_to(outside, target_is_directory=True)
    root = link / "new-root"

    with pytest.raises(OSError):
        SecureDirectory(root, create_missing=True)

    assert not (outside / "new-root").exists()


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_rejects_group_or_other_access_on_existing_file(secure_root):
    with SecureDirectory(secure_root) as secure:
        fd = secure.create_exclusive("registry.sqlite3")
        os.close(fd)
        (secure_root / "registry.sqlite3").chmod(0o644)
        with pytest.raises(SecureFilesystemError, match="group or other-user access"):
            secure.validate_private_file("registry.sqlite3")


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_rejects_owner_read_only_private_file(secure_root):
    with SecureDirectory(secure_root) as secure:
        fd = secure.create_exclusive("registry.sqlite3")
        os.close(fd)
        (secure_root / "registry.sqlite3").chmod(0o400)
        with pytest.raises(
            SecureFilesystemError, match="readable and writable by its owner"
        ):
            secure.validate_private_file("registry.sqlite3")


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_accepts_private_existing_file(secure_root):
    with SecureDirectory(secure_root) as secure:
        fd = secure.create_exclusive("registry.sqlite3")
        os.close(fd)
        identity = secure.validate_private_file("registry.sqlite3")
        assert identity.object_type == "file"



@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_delete_refuses_when_opened_file_content_digest_differs(secure_root):
    from src.deep_learning.secure_fs import IdentityMismatchError

    original = b"backed-up CAD revision"
    changed = b"new CAD revision written after backup"
    with SecureStorageDirectory(secure_root) as storage:
        storage.atomic_write("part.step", changed)
        identity = storage.file_identity("part.step")
        with pytest.raises(
            IdentityMismatchError,
            match="content changed after backup",
        ):
            storage.delete_file(
                "part.step",
                expected_identity=identity,
                expected_sha256=hashlib.sha256(original).hexdigest(),
            )
        assert storage.read_bytes("part.step") == changed


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_delete_accepts_matching_opened_file_content_digest(secure_root):
    payload = b"verified CAD revision"
    with SecureStorageDirectory(secure_root) as storage:
        storage.atomic_write("part.step", payload)
        identity = storage.file_identity("part.step")
        storage.delete_file(
            "part.step",
            expected_identity=identity,
            expected_sha256=hashlib.sha256(payload).hexdigest(),
        )
        with pytest.raises(SecureFilesystemError, match="Could not securely open file"):
            storage.read_bytes("part.step")


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_delete_preserves_replacement_racing_atomic_quarantine_rename(
    secure_root, monkeypatch
):
    import src.deep_learning.secure_fs as secure_fs_module
    from src.deep_learning.secure_fs import IdentityMismatchError

    original_payload = b"original CAD revision"
    replacement_payload = b"replacement CAD revision"
    with SecureStorageDirectory(secure_root) as storage:
        storage.atomic_write("victim.step", original_payload)
        storage.atomic_write("replacement.tmp", replacement_payload)
        original_identity = storage.file_identity("victim.step")

        original_stat = os.stat
        race_triggered = False

        def replace_after_identity_stat(path, *args, **kwargs):
            nonlocal race_triggered
            result = original_stat(path, *args, **kwargs)
            if (
                path == "victim.step"
                and kwargs.get("dir_fd") is not None
                and not race_triggered
            ):
                race_triggered = True
                os.replace(
                    secure_root / "replacement.tmp",
                    secure_root / "victim.step",
                )
            return result

        monkeypatch.setattr(
            secure_fs_module.os, "stat", replace_after_identity_stat
        )
        with pytest.raises(IdentityMismatchError):
            storage.delete_file(
                "victim.step",
                expected_identity=original_identity,
                expected_sha256=hashlib.sha256(original_payload).hexdigest(),
            )

        assert race_triggered
        assert storage.read_bytes("victim.step") == replacement_payload
        assert not list(secure_root.glob(".secure-delete-*.tmp"))


@pytest.mark.skipif(not POSIX, reason="POSIX backend test")
def test_delete_directory_preserves_replacement_racing_quarantine_rename(
    secure_root, monkeypatch
):
    import src.deep_learning.secure_fs as secure_fs_module
    from src.deep_learning.secure_fs import IdentityMismatchError

    victim = secure_root / "victim-dir"
    replacement = secure_root / "replacement-dir"
    victim.mkdir(mode=0o700)
    replacement.mkdir(mode=0o700)

    original_identity = None
    with SecureDirectory(secure_root) as secure:
        original_identity = secure.get_identity("victim-dir")
        original_stat = os.stat
        race_triggered = False

        def replace_after_identity_stat(path, *args, **kwargs):
            nonlocal race_triggered
            result = original_stat(path, *args, **kwargs)
            if (
                path == "victim-dir"
                and kwargs.get("dir_fd") is not None
                and not race_triggered
            ):
                race_triggered = True
                os.replace(replacement, victim)
            return result

        monkeypatch.setattr(
            secure_fs_module.os, "stat", replace_after_identity_stat
        )
        with pytest.raises(IdentityMismatchError):
            secure.delete_directory(
                "victim-dir",
                expected_identity=original_identity,
            )

        assert race_triggered
        assert victim.is_dir()
        assert not list(secure_root.glob(".secure-delete-dir-*.tmp"))
