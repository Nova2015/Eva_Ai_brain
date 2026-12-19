"""Cross-process, cross-platform maintenance lock for EVA's local Chroma store.

The lock uses atomic directory creation so Windows and POSIX processes that
share a local filesystem coordinate through the same primitive. Locks are
never reclaimed automatically: a crash leaves a stale lock and operations
fail closed until an operator confirms that no writer is running.
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def chroma_lock_path(chroma_dir: str | os.PathLike[str]) -> Path:
    directory = Path(chroma_dir).expanduser().absolute()
    return directory.parent / f".{directory.name}.eva-maintenance-lock"


@contextmanager
def chroma_write_lock(
    chroma_dir: str | os.PathLike[str], *, timeout: float = 30.0,
) -> Iterator[None]:
    """Serialize one Chroma mutation against all other mutations and backups."""
    if timeout < 0:
        raise ValueError("timeout must be non-negative")
    lock_dir = chroma_lock_path(chroma_dir)
    lock_dir.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    owner_path = lock_dir / "owner.json"
    deadline = time.monotonic() + timeout

    while True:
        try:
            os.mkdir(lock_dir)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Chroma maintenance lock is held: {lock_dir}. "
                    "Do not remove it until all EVA Chroma writers are confirmed stopped."
                )
            time.sleep(min(0.05, max(0.001, deadline - time.monotonic())))

    try:
        owner = {
            "token": token,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "created_unix": time.time(),
        }
        with owner_path.open("x", encoding="utf-8") as stream:
            json.dump(owner, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        yield
    finally:
        try:
            current = json.loads(owner_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            current = {}
        if current.get("token") == token:
            owner_path.unlink(missing_ok=True)
            os.rmdir(lock_dir)
