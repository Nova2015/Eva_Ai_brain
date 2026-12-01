""""Local-only key storage for Memory V2 archive authentication.

Windows keys are protected with the current user's DPAPI profile. POSIX keys
are stored in an owner-only directory and an O_NOFOLLOW, mode-0600 file.
The database never stores the key. No environment-variable key fallback exists.
"""
from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path


KEY_BYTES = 32
_APP_ENTROPY = b"EVA-Memory-Archive-HMAC-v1"


class ArchiveKeyUnavailable(RuntimeError):
    """Raised when the local archive authentication key cannot be trusted."""


def _default_key_path() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise ArchiveKeyUnavailable("LOCALAPPDATA is unavailable")
        return Path(base) / "EVA" / "Memory" / "archive_hmac.dpapi"
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        root = Path(base)
    else:
        home = os.environ.get("HOME")
        if not home:
            raise ArchiveKeyUnavailable("No local user data directory is available")
        root = Path(home) / ".local" / "share"
    return root / "eva" / "memory" / "archive_hmac.key"


def _reject_link_components(path: Path) -> None:
    absolute = Path(os.path.abspath(path.expanduser()))
    for item in (absolute, *absolute.parents):
        is_junction = getattr(item, "is_junction", lambda: False)
        if item.is_symlink() or is_junction():
            raise ArchiveKeyUnavailable("Refusing key storage through a link or junction")


def _windows_protect(data: bytes, *, unprotect: bool = False) -> bytes:
    if os.name != "nt":
        raise ArchiveKeyUnavailable("Windows DPAPI is unavailable on this platform")
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    def blob(value: bytes):
        buffer = ctypes.create_string_buffer(value, len(value))
        return DATA_BLOB(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer

    source, source_buffer = blob(data)
    entropy, entropy_buffer = blob(_APP_ENTROPY)
    output = DATA_BLOB()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_pointer = ctypes.POINTER(DATA_BLOB)
    crypt32.CryptProtectData.argtypes = [
        blob_pointer, wintypes.LPCWSTR, blob_pointer, wintypes.LPVOID,
        wintypes.LPVOID, wintypes.DWORD, blob_pointer,
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        blob_pointer, ctypes.POINTER(wintypes.LPWSTR), blob_pointer,
        wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, blob_pointer,
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    if unprotect:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), None, ctypes.byref(entropy), None, None, 0,
            ctypes.byref(output),
        )
    else:
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), "EVA Memory Archive HMAC Key",
            ctypes.byref(entropy), None, None, 0, ctypes.byref(output),
        )
    if not ok:
        error_code = ctypes.get_last_error()
        operation = "unlock" if unprotect else "protect"
        raise ArchiveKeyUnavailable(
            f"Windows DPAPI could not {operation} the archive key "
            f"(WinError {error_code})"
        )
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(output.pbData)
        del source_buffer, entropy_buffer


def _validate_posix_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    info = directory.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise ArchiveKeyUnavailable("Archive key parent is not a real directory")
    if info.st_uid != os.geteuid():
        raise ArchiveKeyUnavailable("Archive key directory is not owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ArchiveKeyUnavailable("Archive key directory permissions must be 0700 or stricter")


def _read_existing(path: Path) -> bytes:
    _reject_link_components(path)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ArchiveKeyUnavailable("Cannot safely open the local archive key") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ArchiveKeyUnavailable("Archive key is not a regular file")
        if os.name != "nt":
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise ArchiveKeyUnavailable("Archive key file must be owner-only (0600)")
        chunks = []
        while True:
            part = os.read(fd, 4096)
            if not part:
                break
            chunks.append(part)
        return b"".join(chunks)
    finally:
        os.close(fd)


def load_or_create_archive_key(path: str | os.PathLike | None = None) -> bytes:
    """Load or atomically create a 256-bit local key; fail closed on unsafe storage."""
    target = Path(path).expanduser() if path is not None else _default_key_path()
    target = Path(os.path.abspath(target))
    _reject_link_components(target)
    parent = target.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    _reject_link_components(target)
    if os.name != "nt":
        os.chmod(parent, 0o700)
    _validate_posix_directory(parent)

    if target.exists():
        stored = _read_existing(target)
        key = _windows_protect(stored, unprotect=True) if os.name == "nt" else stored
        if len(key) != KEY_BYTES:
            raise ArchiveKeyUnavailable("Local archive key has an invalid length")
        return key

    key = secrets.token_bytes(KEY_BYTES)
    stored = _windows_protect(key) if os.name == "nt" else key
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(target, flags, 0o600)
    except FileExistsError:
        stored_existing = _read_existing(target)
        existing = _windows_protect(stored_existing, unprotect=True) if os.name == "nt" else stored_existing
        if len(existing) != KEY_BYTES:
            raise ArchiveKeyUnavailable("Concurrent archive key creation produced invalid data")
        return existing
    except OSError as exc:
        raise ArchiveKeyUnavailable("Cannot create the local archive key safely") from exc
    try:
        view = memoryview(stored)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise ArchiveKeyUnavailable("Could not persist the complete archive key")
            view = view[written:]
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            target.unlink()
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    return key
