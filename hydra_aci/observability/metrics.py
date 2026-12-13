"""In-memory, JSON-safe, redaction-safe metrics registry for Hydra (Task 17).

This is intentionally small: an in-process counter/gauge registry that any
Head, the runtime orchestrator, or an adapter can use to record "how many
times did X happen" / "what was the last observed value of Y" without
reaching for a metrics backend. It does not attempt to be a Prometheus/OTel
client -- ``snapshot()`` returns a plain, already-redacted, JSON-serializable
dict that callers can forward to whatever backend they like (or just log).

Redaction-safety: every label mapping passed to ``increment``/``set_gauge``
is run through ``hydra_aci.structured_logging.redact_secrets`` -- the SAME
helper ``StructuredJsonFormatter`` uses for log records -- before it is
stored. A metric label carrying a ``token``/``authorization``/``api_key``/
etc. field can therefore never surface a raw secret value via
``snapshot()``, matching the guarantee the rest of Hydra's telemetry makes.
"""
from __future__ import annotations

import json
import threading
from typing import Any, Dict, Mapping, Optional, Tuple

from ..structured_logging import redact_secrets

#: A metric identity is its name plus its (redacted, canonicalized) labels.
_MetricKey = Tuple[str, str]


def _canonical_labels(labels: Optional[Mapping[str, Any]]) -> Tuple[Dict[str, Any], str]:
    """Redact *labels* and return ``(safe_labels, canonical_json_key)``.

    Redaction happens BEFORE canonicalization so a caller can never smuggle a
    raw secret into the registry via a label value -- the stored/snapshotted
    labels are always the redacted copy.
    """
    safe = redact_secrets(dict(labels) if labels else {})
    return safe, json.dumps(safe, sort_keys=True, default=str)


class MetricsRegistry:
    """Thread-safe in-memory counter/gauge registry.

    Example::

        metrics = MetricsRegistry()
        metrics.increment("head1.scout.calls", labels={"domain": "shop.example"})
        metrics.set_gauge("head1.scout.duration_ms", 12.5)
        metrics.snapshot()
        # {"counters": [{"name": "...", "labels": {...}, "value": 1.0}],
        #  "gauges": [{"name": "...", "labels": {}, "value": 12.5}]}
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # value store keyed by canonical (name, labels_json)
        self._counters: Dict[_MetricKey, float] = {}
        self._gauges: Dict[_MetricKey, float] = {}
        # redacted label dict for each key, kept alongside for snapshotting
        self._labels: Dict[_MetricKey, Dict[str, Any]] = {}

    def increment(
        self,
        name: str,
        value: float = 1.0,
        *,
        labels: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Add *value* (default 1) to the named counter."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("metric name must be a non-empty string")
        safe_labels, label_key = _canonical_labels(labels)
        key = (name, label_key)
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + value
            self._labels[key] = safe_labels

    def set_gauge(
        self,
        name: str,
        value: float,
        *,
        labels: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Record the latest observed *value* for the named gauge."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("metric name must be a non-empty string")
        safe_labels, label_key = _canonical_labels(labels)
        key = (name, label_key)
        with self._lock:
            self._gauges[key] = value
            self._labels[key] = safe_labels

    def get_counter(self, name: str, *, labels: Optional[Mapping[str, Any]] = None) -> float:
        """Return the current value of a counter (0.0 if never recorded)."""
        _, label_key = _canonical_labels(labels)
        with self._lock:
            return self._counters.get((name, label_key), 0.0)

    def get_gauge(self, name: str, *, labels: Optional[Mapping[str, Any]] = None) -> Optional[float]:
        """Return the last-recorded gauge value, or ``None`` if never set."""
        _, label_key = _canonical_labels(labels)
        with self._lock:
            return self._gauges.get((name, label_key))

    def snapshot(self) -> Dict[str, Any]:
        """Return a JSON-safe, already-redacted point-in-time copy of all metrics."""
        with self._lock:
            counters = [
                {"name": name, "labels": self._labels[(name, label_key)], "value": value}
                for (name, label_key), value in self._counters.items()
            ]
            gauges = [
                {"name": name, "labels": self._labels[(name, label_key)], "value": value}
                for (name, label_key), value in self._gauges.items()
            ]
        return {"counters": counters, "gauges": gauges}

    def reset(self) -> None:
        """Clear all recorded metrics. Intended for tests/process-restart hooks."""
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._labels.clear()
