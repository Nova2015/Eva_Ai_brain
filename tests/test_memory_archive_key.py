import os
import stat

import pytest

from src.memory import archive_key


def test_archive_key_is_created_once_and_reused(tmp_path, monkeypatch):
    target = tmp_path / "private" / "archive.key"
    first = archive_key.load_or_create_archive_key(target)
    second = archive_key.load_or_create_archive_key(target)
    assert len(first) == archive_key.KEY_BYTES
    assert second == first


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission contract")
def test_archive_key_directory_and_file_are_owner_only(tmp_path):
    target = tmp_path / "private" / "archive.key"
    archive_key.load_or_create_archive_key(target)
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_archive_key_rejects_symlinked_parent(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "linked"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable")
    target = link / "archive.key"
    with pytest.raises(archive_key.ArchiveKeyUnavailable, match="link or junction"):
        archive_key.load_or_create_archive_key(target)


@pytest.mark.skipif(os.name == "nt", reason="Windows key files must be DPAPI blobs")
def test_archive_key_rejects_wrong_length_existing_key(tmp_path):
    target = tmp_path / "private" / "archive.key"
    target.parent.mkdir()
    target.write_bytes(b"too-short")
    if os.name != "nt":
        target.chmod(0o600)
        target.parent.chmod(0o700)
    with pytest.raises(archive_key.ArchiveKeyUnavailable, match="invalid length"):
        archive_key.load_or_create_archive_key(target)


def test_archive_key_rejects_group_or_world_accessible_posix_file(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX permission contract")
    target = tmp_path / "private" / "archive.key"
    target.parent.mkdir(mode=0o700)
    target.write_bytes(b"x" * archive_key.KEY_BYTES)
    target.chmod(0o644)
    target.parent.chmod(0o700)
    with pytest.raises(archive_key.ArchiveKeyUnavailable, match="owner-only"):
        archive_key.load_or_create_archive_key(target)
