"""Backward-compatible import path for EVA Memory V2.

The former standalone SQLite MemoryManager was Memory V1. Application code
must use the V2 store so that ownership checks, lifecycle validation, and
migration behavior stay consistent. This class name remains as a compatibility
shim for external imports; it does not create or write V1 tables.
"""

from memory.memory_manager import MemoryV2Manager


class MemoryManager(MemoryV2Manager):
    """Deprecated compatibility name backed entirely by Memory V2."""

    pass
