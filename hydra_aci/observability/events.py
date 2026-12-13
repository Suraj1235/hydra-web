"""Structured event + span helpers built on top of ``hydra_aci.structured_logging``.

This module does NOT reimplement redaction, JSON formatting, or the log
record shape -- every event funnels through
``hydra_aci.structured_logging.log_structured``, so it inherits the exact
same secret-redaction guarantees (``StructuredJsonFormatter`` still redacts
whatever this module emits). What it adds on top:

* ``record_event`` -- emit one structured log line and, optionally, bump a
  counter on a :class:`~hydra_aci.observability.metrics.MetricsRegistry` in
  the same call, so a call site doesn't have to do both separately.
* ``span`` -- a context manager that times a block of code and emits exactly
  one structured "outcome" event (``ok``/``error``) with ``duration_ms``,
  optionally recording the same duration/outcome into a ``MetricsRegistry``.
"""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from ..structured_logging import log_structured
from .metrics import MetricsRegistry

#: Logger used when a caller doesn't supply one of its own. Sits under the
#: "hydra" hierarchy so it inherits Hydra's structured-logging setup and the
#: test suite's existing "hydra" logger propagation-reset fixture.
default_logger = logging.getLogger("hydra.observability")


def record_event(
    message: str,
    *,
    level: str = "info",
    logger: Optional[logging.Logger] = None,
    metrics: Optional[MetricsRegistry] = None,
    metric_name: Optional[str] = None,
    metric_labels: Optional[Dict[str, Any]] = None,
    **fields: Any,
) -> None:
    """Emit one structured log event and optionally increment a counter.

    ``fields`` are passed straight through to ``log_structured`` (and hence
    redacted exactly like any other Hydra structured log call).
    """
    log_structured(logger or default_logger, level, message, **fields)
    if metrics is not None and metric_name is not None:
        metrics.increment(metric_name, labels=metric_labels)


@contextmanager
def span(
    name: str,
    *,
    logger: Optional[logging.Logger] = None,
    metrics: Optional[MetricsRegistry] = None,
    **fields: Any,
) -> Iterator[Dict[str, Any]]:
    """Time a block of code and emit exactly one structured event on exit.

    Usage::

        with span("head1.scout", session_id=sid) as ctx:
            result = do_work()
            ctx["result_count"] = len(result)

    On normal exit this emits one ``info``-level structured event with
    ``outcome="ok"`` and ``duration_ms``. If the block raises, it emits one
    ``error``-level event with ``outcome="error"`` and RE-RAISES the original
    exception (this helper never swallows errors). Anything stashed into the
    yielded ``ctx`` dict is merged into the emitted event's fields, so a
    caller can attach extra metadata discovered mid-block.

    When *metrics* is given, also increments ``f"{name}.{outcome}"`` and
    records ``f"{name}.duration_ms"`` as a gauge, both labeled with the span
    name.
    """
    log = logger or default_logger
    ctx: Dict[str, Any] = {}
    start = time.monotonic()
    outcome = "ok"
    try:
        yield ctx
    except BaseException:
        outcome = "error"
        raise
    finally:
        duration_ms = (time.monotonic() - start) * 1000.0
        payload = {**fields, **ctx, "duration_ms": duration_ms, "outcome": outcome}
        level = "info" if outcome == "ok" else "error"
        log_structured(log, level, f"{name} {outcome}", span=name, **payload)
        if metrics is not None:
            metrics.increment(f"{name}.{outcome}", labels={"span": name})
            metrics.set_gauge(f"{name}.duration_ms", duration_ms, labels={"span": name})
