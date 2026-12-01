"""Priority-aware, process-shared reservation for the local EVA GPU.

The durable queue orders participating EVA workloads across processes. A
separate OS lock protects the active GPU slot and is released after process
crash. This coordinates one host and does not reserve VRAM against other apps.
"""
from __future__ import annotations

import math
import os
import socket
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import get_registry_db_path
from .storage import SecureStorageDirectory, SecureFilesystemError

_LOCK_NAME = "eva_gpu_resource.lock"
_WORKLOAD_PRIORITIES = {
    "interactive_inference": 0,
    "rag_inference": 1,
    "background_training": 2,
}
_DEFAULT_AGING_SECONDS = 60.0


class GPUReservationTimeout(TimeoutError):
    """The local EVA GPU slot was unavailable before a workload could start."""


def _timeout_seconds() -> float:
    try:
        value = float(os.getenv("EVA_GPU_RESOURCE_RESERVATION_TIMEOUT_SECONDS", "300"))
    except (TypeError, ValueError):
        value = 300.0
    return value if math.isfinite(value) and value > 0 else 300.0


def _aging_seconds() -> float:
    try:
        value = float(os.getenv("EVA_GPU_QUEUE_AGING_SECONDS", str(_DEFAULT_AGING_SECONDS)))
    except (TypeError, ValueError):
        value = _DEFAULT_AGING_SECONDS
    return value if math.isfinite(value) and value > 0 else _DEFAULT_AGING_SECONDS


@contextmanager
def _registry_context():
    # Resolve the configured path at call time; tests and deployments may set
    # EVA_DL_REGISTRY_DB before starting a worker process.
    from .registry import DeepLearningRegistry, registry
    configured = get_registry_db_path().expanduser()
    if not configured.is_absolute():
        configured = Path.cwd() / configured
    if registry.db_path == configured:
        yield registry
        return
    instance = DeepLearningRegistry(configured)
    try:
        yield instance
    finally:
        instance.close()


def _process_identity() -> tuple[int, float]:
    try:
        import psutil
        started = float(psutil.Process(os.getpid()).create_time())
    except Exception as exc:
        raise SecureFilesystemError(
            "GPU queue requires verifiable local process identity (psutil)."
        ) from exc
    if not math.isfinite(started) or started <= 0:
        raise SecureFilesystemError("Could not verify the GPU queue process identity.")
    return os.getpid(), started


def _create_ticket(workload: str, *, store=None) -> str:
    if workload not in _WORKLOAD_PRIORITIES:
        raise ValueError(f"Unsupported GPU workload class: {workload!r}")
    if store is None:
        with _registry_context() as current:
            return _create_ticket(workload, store=current)
    pid, started = _process_identity()
    ticket = uuid.uuid4().hex
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """INSERT INTO dl_gpu_queue
               (ticket_id, workload, priority, created_at, hostname,
                process_id, process_started_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                ticket, workload, _WORKLOAD_PRIORITIES[workload],
                datetime.now(timezone.utc).isoformat(), socket.gethostname(),
                pid, started,
            ),
        )
    return ticket


def _remove_dead_tickets(conn) -> None:
    """Remove only tickets whose recorded local process death is verified."""
    try:
        import psutil
    except ImportError as exc:
        raise SecureFilesystemError(
            "GPU queue cannot safely recover tickets without psutil."
        ) from exc

    hostname = socket.gethostname()
    rows = conn.execute(
        "SELECT ticket_id, hostname, process_id, process_started_at FROM dl_gpu_queue"
    ).fetchall()
    for row in rows:
        if row["hostname"] != hostname:
            # A shared registry on another host is unsupported; never guess.
            continue
        try:
            process = psutil.Process(int(row["process_id"]))
            alive = abs(float(process.create_time()) - float(row["process_started_at"])) <= 1.5
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            alive = False
        except (psutil.AccessDenied, TypeError, ValueError, OverflowError):
            alive = True  # Unknown is not proof of death.
        if not alive:
            conn.execute(
                "DELETE FROM dl_gpu_queue WHERE ticket_id=?",
                (row["ticket_id"],),
            )


def _is_queue_head(ticket: str, *, store=None) -> bool:
    if store is None:
        with _registry_context() as current:
            return _is_queue_head(ticket, store=current)
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _remove_dead_tickets(conn)
        aging = _aging_seconds()
        row = conn.execute(
            """SELECT ticket_id
               FROM dl_gpu_queue
               ORDER BY
                 MAX(0, priority - CAST(
                   ((julianday('now') - julianday(created_at)) * 86400.0) / ?
                   AS INTEGER
                 )) ASC,
                 created_at ASC,
                 ticket_id ASC
               LIMIT 1""",
            (aging,),
        ).fetchone()
        return row is not None and row["ticket_id"] == ticket


def _delete_ticket(ticket: str, *, store=None) -> None:
    if store is None:
        with _registry_context() as current:
            _delete_ticket(ticket, store=current)
            return
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM dl_gpu_queue WHERE ticket_id=?", (ticket,))


@contextmanager
def _os_gpu_lock(timeout: float) -> Iterator[None]:
    """Acquire the crash-released OS lock; caller controls the short wait."""
    lock_path = get_registry_db_path().expanduser().parent / _LOCK_NAME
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
        with SecureStorageDirectory(lock_path.parent) as secure:
            if secure.file_identity(_LOCK_NAME) != identity:
                raise SecureFilesystemError("GPU reservation file identity changed.")
        if info.st_size == 0:
            os.write(fd, b"0")

        deadline = time.monotonic() + timeout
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


@contextmanager
def gpu_resource_reservation(
    *, timeout: float | None = None,
    workload: str = "interactive_inference",
) -> Iterator[None]:
    """Reserve the GPU in priority order until the non-preemptive work exits.

    Interactive inference outranks RAG-backed inference, which outranks
    background training. Every waiting class ages one level per configured
    interval, preventing indefinite training starvation. CPU-only work should
    not call this function.
    """
    wait_seconds = _timeout_seconds() if timeout is None else float(timeout)
    if not math.isfinite(wait_seconds) or wait_seconds <= 0:
        raise ValueError("GPU reservation timeout must be finite and positive")
    if workload not in _WORKLOAD_PRIORITIES:
        raise ValueError(f"Unsupported GPU workload class: {workload!r}")

    with _registry_context() as store:
        ticket = _create_ticket(workload, store=store)
        # Secure registry bootstrap and ticket insertion are setup, not queue
        # waiting; start the bounded admission clock once the ticket is visible.
        deadline = time.monotonic() + wait_seconds
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GPUReservationTimeout(
                        f"Timed out waiting for the shared EVA GPU slot in priority queue ({workload})"
                    )
                acquired = False
                try:
                    with _os_gpu_lock(min(0.1, remaining)):
                        acquired = True
                        if _is_queue_head(ticket, store=store):
                            try:
                                yield
                            finally:
                                # Remove our queue entry before releasing the GPU lock.
                                _delete_ticket(ticket, store=store)
                            return
                except GPUReservationTimeout:
                    if acquired:
                        # Do not mistake a workload's own timeout for lock contention.
                        raise
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        finally:
            # Also clean up if queue inspection or acquisition failed.
            _delete_ticket(ticket, store=store)
