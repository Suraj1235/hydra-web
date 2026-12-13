"""Observability layer for Hydra (Task 17).

Small, dependency-light additions on top of ``hydra_aci.structured_logging``:

* :class:`~hydra_aci.observability.metrics.MetricsRegistry` -- an in-memory,
  JSON-safe, redaction-safe counter/gauge registry.
* :func:`~hydra_aci.observability.events.record_event` /
  :func:`~hydra_aci.observability.events.span` -- structured event/span
  helpers that compose with (and do not replace) ``structured_logging``.

This package is intentionally free of heavy optional dependencies (no
playwright, no numpy) so importing it never pulls those onto the fast path.
"""
from __future__ import annotations

from .events import default_logger, record_event, span
from .metrics import MetricsRegistry

__all__ = [
    "MetricsRegistry",
    "record_event",
    "span",
    "default_logger",
]
