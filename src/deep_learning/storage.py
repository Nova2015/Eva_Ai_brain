"""Cross-platform adapter for handle-relative Deep Learning storage.

All paths passed to this module are relative to one validated private root.
The adapter never falls back to ordinary path-based reads or writes.
"""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any

from .config import get_dataset_root
from .secure_fs import (
    SecureDirectory,
    SecureFilesystemError,
    SecureFilesystemUnavailable,
)

_READ_CHUNK_BYTES = 1024 * 1024
_DEFAULT_MAX_READ_BYTES = 256 * 1024 * 1024


def _relative_parts(value: str | os.PathLike[str]) -> tuple[str, ...]:
    try:
        raw = os.fspath(value)
    except TypeError as exc:
        raise SecureFilesystemError("Invalid relative storage path.") from exc

    if (
        not isinstance(raw, str)
        or not raw
        or "\x00" in raw
        or raw.startswith("/")
        or "\\" in raw
        or ":" in raw
    ):
        raise SecureFilesystemError("Absolute or non-portable storage path rejected.")

    parts = tuple(raw.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        raise SecureFilesystemError("Storage path traversal rejected.")
    return parts


class SecureStorageDirectory:
    """Small common API over the POSIX and native Windows secure backends."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        create_missing: bool = False,
    ) -> None:
        if not isinstance(create_missing, bool):
            raise SecureFilesystemError("create_missing must be a boolean.")
        candidate = Path(root).expanduser()
        if not candidate.is_absolute():
            raise SecureFilesystemError("Secure storage root must be absolute.")
        if ".." in candidate.parts:
            raise SecureFilesystemError("Secure storage root contains traversal.")

        if os.name == "nt":
            from .windows_secure_fs import WindowsSecureDirectory

            self._backend: Any = WindowsSecureDirectory(
                candidate, create_missing=create_missing
            )
        elif os.name == "posix":
            self._backend = SecureDirectory(
                candidate, create_missing=create_missing
            )
        else:
            raise SecureFilesystemUnavailable(
                "No secure filesystem backend is available for this platform."
            )
        self.root = candidate
        self._closed = False

    def __enter__(self) -> "SecureStorageDirectory":
        if self._closed:
            raise SecureFilesystemError("Secure storage directory is closed.")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise SecureFilesystemError("Secure storage directory is closed.")

    def close(self) -> None:
        if not self._closed:
            self._backend.close()
            self._closed = True

    def atomic_write(
        self,
        relative_path: str | os.PathLike[str],
        data: bytes,
        *,
        mode: int = 0o600,
        replace: bool = False,
    ) -> None:
        self._ensure_open()
        _relative_parts(relative_path)
        self._backend.atomic_write(
            relative_path,
            data,
            mode=mode,
            replace=replace,
        )

    def ensure_directory(
        self,
        relative_path: str | os.PathLike[str],
        *,
        mode: int = 0o700,
    ) -> None:
        """Create one private directory, or securely verify it already exists."""
        self._ensure_open()
        _relative_parts(relative_path)
        try:
            self._backend.mkdir_exclusive(relative_path, mode=mode)
        except FileExistsError:
            self._backend.verify_directory(relative_path)

    def ensure_directory_tree(
        self,
        relative_path: str | os.PathLike[str],
        *,
        mode: int = 0o700,
    ) -> None:
        """Create/verify each directory component without following links."""
        parts = _relative_parts(relative_path)
        for index in range(1, len(parts) + 1):
            self.ensure_directory("/".join(parts[:index]), mode=mode)

    def read_bytes(
        self,
        relative_path: str | os.PathLike[str],
        *,
        max_bytes: int = _DEFAULT_MAX_READ_BYTES,
    ) -> bytes:
        """Read a regular file through a verified native handle."""
        self._ensure_open()
        _relative_parts(relative_path)
        if (
            not isinstance(max_bytes, int)
            or isinstance(max_bytes, bool)
            or max_bytes < 0
        ):
            raise ValueError("max_bytes must be a non-negative integer.")

        handle = self._backend.open_read(relative_path)
        chunks: list[bytes] = []
        total = 0
        try:
            if os.name == "nt":
                self._backend.get_file_identity(handle)
                while True:
                    remaining = max_bytes - total
                    chunk = self._backend.read_file(
                        handle,
                        min(_READ_CHUNK_BYTES, remaining + 1),
                    )
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise SecureFilesystemError(
                            "Secure file exceeds the configured read limit."
                        )
                    chunks.append(chunk)
            else:
                info = os.fstat(handle)
                if not stat.S_ISREG(info.st_mode):
                    raise SecureFilesystemError("Target is not a regular file.")
                if info.st_size > max_bytes:
                    raise SecureFilesystemError(
                        "Secure file exceeds the configured read limit."
                    )
                while True:
                    chunk = os.read(handle, min(_READ_CHUNK_BYTES, max_bytes - total + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise SecureFilesystemError(
                            "Secure file exceeds the configured read limit."
                        )
                    chunks.append(chunk)
        finally:
            if os.name == "nt":
                self._backend.close_file(handle)
            else:
                os.close(handle)
        return b"".join(chunks)

    def delete_file(
        self,
        relative_path: str | os.PathLike[str],
        *,
        expected_identity=None,
        expected_sha256: str | None = None,
    ) -> None:
        self._ensure_open()
        _relative_parts(relative_path)
        if expected_sha256 is not None and (
            not isinstance(expected_sha256, str)
            or len(expected_sha256) != 64
            or any(char not in "0123456789abcdef" for char in expected_sha256)
        ):
            raise SecureFilesystemError("Expected SHA-256 must be lowercase hex.")
        self._backend.delete_file(
            relative_path,
            expected_identity=expected_identity,
            expected_sha256=expected_sha256,
        )

    def delete_directory(self, relative_path: str | os.PathLike[str]) -> None:
        """Delete one empty directory through the native secure backend."""
        self._ensure_open()
        _relative_parts(relative_path)
        self._backend.delete_directory(relative_path)

    def create_file_exclusive(
        self, relative_path: str | os.PathLike[str], *, mode: int = 0o600
    ):
        """Create one regular file without following links or overwriting."""
        self._ensure_open()
        _relative_parts(relative_path)
        handle = self._backend.create_exclusive(relative_path, mode=mode)
        try:
            if os.name == "nt":
                return self._backend.get_file_identity(handle)
            info = os.fstat(handle)
            from .secure_fs import SecureDirectory
            return SecureDirectory._identity_from_stat(info)
        finally:
            if os.name == "nt":
                self._backend.close_file(handle)
            else:
                os.close(handle)

    def validate_private_file(self, relative_path: str | os.PathLike[str]):
        """Validate ownership and restrictive permissions on an existing file."""
        self._ensure_open()
        _relative_parts(relative_path)
        validator = getattr(self._backend, "validate_private_file", None)
        if not callable(validator):
            raise SecureFilesystemUnavailable(
                "This platform cannot validate private file permissions."
            )
        return validator(relative_path)

    def file_integrity(self, relative_path: str | os.PathLike[str]):
        """Return a regular file's native identity and SHA-256 from one handle."""
        self._ensure_open()
        _relative_parts(relative_path)
        handle = self._backend.open_read(relative_path)
        digest = hashlib.sha256()
        try:
            if os.name == "nt":
                before = self._backend.get_file_identity(handle)
                while True:
                    chunk = self._backend.read_file(handle, _READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    digest.update(chunk)
                after = self._backend.get_file_identity(handle)
            else:
                before_info = os.fstat(handle)
                if not stat.S_ISREG(before_info.st_mode):
                    raise SecureFilesystemError("Target is not a regular file.")
                from .secure_fs import SecureDirectory
                before = SecureDirectory._identity_from_stat(before_info)
                while True:
                    chunk = os.read(handle, _READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    digest.update(chunk)
                after_info = os.fstat(handle)
                if not stat.S_ISREG(after_info.st_mode):
                    raise SecureFilesystemError("Target is not a regular file.")
                after = SecureDirectory._identity_from_stat(after_info)
            if before != after:
                from .secure_fs import IdentityMismatchError
                raise IdentityMismatchError("File identity changed while hashing.")
            return before, digest.hexdigest()
        finally:
            if os.name == "nt":
                self._backend.close_file(handle)
            else:
                os.close(handle)

    def file_identity(self, relative_path: str | os.PathLike[str]):
        """Return the identity of one regular file without following links."""
        self._ensure_open()
        _relative_parts(relative_path)
        handle = self._backend.open_read(relative_path)
        try:
            if os.name == "nt":
                return self._backend.get_file_identity(handle)
            info = os.fstat(handle)
            from .secure_fs import SecureDirectory

            return SecureDirectory._identity_from_stat(info)
        finally:
            if os.name == "nt":
                self._backend.close_file(handle)
            else:
                os.close(handle)


def dataset_relative_path(file_path: str | os.PathLike[str]) -> str:
    """Map a recorded absolute dataset path to a safe root-relative path."""
    root = Path(get_dataset_root()).expanduser()
    candidate = Path(file_path).expanduser()
    if not root.is_absolute():
        root = Path.cwd() / root
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate

    root = Path(os.path.abspath(os.fspath(root)))
    candidate = Path(os.path.abspath(os.fspath(candidate)))
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise SecureFilesystemError(
            "Recorded dataset path is outside the configured storage root."
        ) from exc

    return "/".join(_relative_parts(relative.as_posix()))


def open_dataset_storage() -> SecureStorageDirectory:
    """Create the configured dataset root if absent, then open it securely."""
    root = Path(get_dataset_root()).expanduser()
    if ".." in root.parts:
        raise SecureFilesystemError("Dataset storage root contains traversal.")
    if not root.is_absolute():
        root = Path.cwd() / root
    # Create missing components relative to pinned native directory handles.
    # Do not use Path.mkdir/makedirs here: those follow path components and
    # introduce a race before the secure backend pins the root.
    return SecureStorageDirectory(root, create_missing=True)
