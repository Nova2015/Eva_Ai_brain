"""Cross-process, crash-released reservation for the shared local GPU.

The lock is advisory and coordinates EVA processes on one host only. It does
not reserve VRAM against external applications or coordinate remote machines.
"""
from __future__ import annotations

import math
import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import get_registry_db_path
from .storage import SecureStorageDirectory, SecureFilesystemError

_LOCK_NAME = "eva_gpu_resource.lock"


class GPUReservationTimeout(TimeoutError):
    """The local EVA GPU slot was unavailable before a workload could start."""


def _timeout_seconds() -> float:
    try:
        value = float(os.getenv("EVA_GPU_RESOURCE_RESERVATION_TIMEOUT_SECONDS", "300"))
    except (TypeError, ValueError):
        value = 300.0
    return value if math.isfinite(value) and value > 0 else 300.0


@contextmanager
def gpu_resource_reservation(*, timeout: float | None = None) -> Iterator[None]:
    """Acquire the host-wide EVA GPU slot until the context exits.

    POSIX uses flock; Windows uses a one-byte msvcrt range lock. Both are
    released by the OS if the owning process exits unexpectedly.
    """
    wait_seconds = _timeout_seconds() if timeout is None else float(timeout)
    if not math.isfinite(wait_seconds) or wait_seconds <= 0:
        raise ValueError("GPU reservation timeout must be finite and positive")

    lock_path = get_registry_db_path().expanduser().parent / _LOCK_NAME
    # Reuse the same private-directory policy as the Deep Learning registry.
    with SecureStorageDirectory(lock_path.parent, create_missing=True) as secure:
        try:
            secure.create_file_exclusive(_LOCK_NAME)
        except FileExistsError:
            pass
        identity = secure.validate_private_file(_LOCK_NAME)

    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(lock_path), flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SecureFilesystemError("GPU reservation target is not a regular file.")
        if os.name == "posix" and (info.st_mode & 0o077):
            raise SecureFilesystemError("GPU reservation file permissions are not private.")
        # Detect replacement between secure validation and opening the path.
        with SecureStorageDirectory(lock_path.parent) as secure:
            if secure.file_identity(_LOCK_NAME) != identity:
                raise SecureFilesystemError("GPU reservation file identity changed.")
        if info.st_size == 0:
            os.write(fd, b"0")
        deadline = time.monotonic() + wait_seconds
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise GPUReservationTimeout("Timed out waiting for the shared EVA GPU slot")
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise GPUReservationTimeout("Timed out waiting for the shared EVA GPU slot")
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
