"""Live web-memory support for Head 8 (Task 12).

This package holds cross-cutting concerns for H8's on-disk knowledge archive
that are *not* the archive's own storage/query logic (that stays in
``hydra_aci.heads.head8_archive``):

- ``freshness``: source-typed TTL policy + a cheap conditional-probe based
  liveness checker, used to gate warm-mount / replay reads so a cache never
  self-certifies as fresh purely from its own stored fingerprint.

Task 12 Wave 0 note: this module is a **contract declaration** — signatures
and docstrings are final-shaped, bodies raise ``NotImplementedError`` until
a later wave lands the real conditional-probe logic.
"""

from .freshness import (  # noqa: F401
    DEFAULT_SOURCE_TTL_SECONDS,
    CachedValidators,
    FreshnessChecker,
    FreshnessPolicy,
    FreshnessVerdict,
    HttpxConditionalProbe,
    SourceType,
)

__all__ = [
    "DEFAULT_SOURCE_TTL_SECONDS",
    "CachedValidators",
    "FreshnessChecker",
    "FreshnessPolicy",
    "FreshnessVerdict",
    "HttpxConditionalProbe",
    "SourceType",
]
