"""Why the store refused something (every refusal is logged where it is raised)."""

from __future__ import annotations


class StoreError(Exception):
    """Base of the store's errors."""


class StoreVersionError(StoreError):
    """Written by a newer Hydra (table layout or schema major); refused, not guessed at."""


class StoreBusy(StoreError):
    """Another process held the write lock past the timeout."""


class StoreClosed(StoreError):
    """The store was used after ``close()``."""


class StoreKeyError(StoreError):
    """Opened without the key it was written with, or a sealed record was altered."""


class StoreConflict(StoreError, ValueError):
    """A write that would lose or contradict what is already recorded."""


class RecordRefused(StoreError, ValueError):
    """A record over its size bound."""
