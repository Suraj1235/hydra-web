"""Tests for the Task 17 observability layer.

Covers:
- MetricsRegistry: counter increment/accumulate, gauge set/overwrite,
  per-label independence, JSON-safe snapshot.
- MetricsRegistry redaction: label values under sensitive key fragments
  (token/authorization/password/api_key/...) are NEVER stored or
  snapshotted raw -- exercised the same way tests/test_logging_redaction.py
  exercises hydra_aci.structured_logging.redact_secrets, because
  MetricsRegistry reuses that exact helper.
- record_event / span: compose with hydra_aci.structured_logging (emit real
  structured log records, observable via caplog), redact secret fields,
  record duration_ms + outcome, and optionally drive a MetricsRegistry.
"""
from __future__ import annotations

import json
import logging

import pytest

from hydra_aci.observability import MetricsRegistry, record_event, span


# ---------------------------------------------------------------------------
# MetricsRegistry
# ---------------------------------------------------------------------------

class TestMetricsRegistryCounters:
    def test_increment_defaults_to_one(self):
        metrics = MetricsRegistry()
        metrics.increment("calls")
        assert metrics.get_counter("calls") == 1.0

    def test_increment_accumulates(self):
        metrics = MetricsRegistry()
        metrics.increment("calls")
        metrics.increment("calls", 2.0)
        metrics.increment("calls", 3)
        assert metrics.get_counter("calls") == 6.0

    def test_unrecorded_counter_defaults_to_zero(self):
        metrics = MetricsRegistry()
        assert metrics.get_counter("never_seen") == 0.0

    def test_labels_are_independent_series(self):
        metrics = MetricsRegistry()
        metrics.increment("calls", labels={"domain": "a.example"})
        metrics.increment("calls", labels={"domain": "b.example"})
        metrics.increment("calls", labels={"domain": "a.example"})
        assert metrics.get_counter("calls", labels={"domain": "a.example"}) == 2.0
        assert metrics.get_counter("calls", labels={"domain": "b.example"}) == 1.0

    def test_empty_name_rejected(self):
        metrics = MetricsRegistry()
        with pytest.raises(ValueError):
            metrics.increment("")


class TestMetricsRegistryGauges:
    def test_set_gauge_then_get(self):
        metrics = MetricsRegistry()
        metrics.set_gauge("duration_ms", 12.5)
        assert metrics.get_gauge("duration_ms") == 12.5

    def test_set_gauge_overwrites_previous_value(self):
        metrics = MetricsRegistry()
        metrics.set_gauge("duration_ms", 10.0)
        metrics.set_gauge("duration_ms", 20.0)
        assert metrics.get_gauge("duration_ms") == 20.0

    def test_unset_gauge_returns_none(self):
        metrics = MetricsRegistry()
        assert metrics.get_gauge("never_set") is None


class TestMetricsRegistryRedaction:
    """MetricsRegistry must never surface a raw secret via labels/snapshot."""

    def test_token_label_value_is_redacted(self):
        metrics = MetricsRegistry()
        metrics.increment("auth.attempt", labels={"token": "sk-super-secret-value"})
        snap = metrics.snapshot()
        [entry] = snap["counters"]
        assert entry["labels"]["token"] == "[REDACTED]"
        assert "sk-super-secret-value" not in json.dumps(snap)

    def test_authorization_label_value_is_redacted(self):
        metrics = MetricsRegistry()
        metrics.increment("http.call", labels={"authorization": "Bearer abc123xyz"})
        snap = metrics.snapshot()
        [entry] = snap["counters"]
        assert entry["labels"]["authorization"] == "[REDACTED]"

    def test_password_label_value_is_redacted(self):
        metrics = MetricsRegistry()
        metrics.set_gauge("login.duration_ms", 42.0, labels={"password": "hunter2"})
        snap = metrics.snapshot()
        [entry] = snap["gauges"]
        assert entry["labels"]["password"] == "[REDACTED]"

    def test_non_sensitive_label_passes_through(self):
        metrics = MetricsRegistry()
        metrics.increment("calls", labels={"domain": "shop.example"})
        snap = metrics.snapshot()
        [entry] = snap["counters"]
        assert entry["labels"]["domain"] == "shop.example"

    def test_nested_label_dict_is_redacted(self):
        metrics = MetricsRegistry()
        metrics.increment(
            "calls",
            labels={"request": {"headers": {"api_key": "topsecretkey123"}}},
        )
        snap = metrics.snapshot()
        assert "topsecretkey123" not in json.dumps(snap)

    def test_get_counter_lookup_uses_redacted_labels_consistently(self):
        """A caller that always passes the SAME raw secret still hits one series."""
        metrics = MetricsRegistry()
        metrics.increment("calls", labels={"token": "same-secret-value"})
        metrics.increment("calls", labels={"token": "same-secret-value"})
        assert metrics.get_counter("calls", labels={"token": "same-secret-value"}) == 2.0


class TestMetricsRegistrySnapshot:
    def test_snapshot_is_json_serializable(self):
        metrics = MetricsRegistry()
        metrics.increment("calls", labels={"domain": "shop.example"})
        metrics.set_gauge("duration_ms", 5.0)
        # Must not raise.
        json.dumps(metrics.snapshot())

    def test_reset_clears_all_metrics(self):
        metrics = MetricsRegistry()
        metrics.increment("calls")
        metrics.set_gauge("duration_ms", 1.0)
        metrics.reset()
        snap = metrics.snapshot()
        assert snap == {"counters": [], "gauges": []}


# ---------------------------------------------------------------------------
# record_event
# ---------------------------------------------------------------------------

class TestRecordEvent:
    def test_emits_structured_log_record(self, caplog):
        logger = logging.getLogger("hydra.observability.test.record_event")
        with caplog.at_level(logging.INFO, logger=logger.name):
            record_event("widget created", logger=logger, widget_id="w-1")
        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.message == "widget created"
        assert record.widget_id == "w-1"

    def test_redacts_secret_fields(self, caplog):
        logger = logging.getLogger("hydra.observability.test.record_event.redact")
        with caplog.at_level(logging.INFO, logger=logger.name):
            record_event(
                "login attempt",
                logger=logger,
                api_key="sk-do-not-leak",
                user="alice",
            )
        record = caplog.records[0]
        # log_structured stores raw fields on the LogRecord (redaction happens
        # at format-time in StructuredJsonFormatter); prove the formatter
        # output for this exact record never contains the raw secret.
        from hydra_aci.structured_logging import StructuredJsonFormatter

        formatted = json.loads(StructuredJsonFormatter().format(record))
        assert formatted["extra"]["api_key"] == "[REDACTED]"
        assert formatted["extra"]["user"] == "alice"
        assert "sk-do-not-leak" not in json.dumps(formatted)

    def test_increments_metrics_when_given(self):
        metrics = MetricsRegistry()
        record_event(
            "widget created",
            metrics=metrics,
            metric_name="widgets.created",
            metric_labels={"kind": "gadget"},
        )
        assert metrics.get_counter("widgets.created", labels={"kind": "gadget"}) == 1.0

    def test_no_metrics_registry_is_a_noop_not_an_error(self):
        # Must not raise even though metric_name is set but metrics is None.
        record_event("widget created", metric_name="widgets.created")


# ---------------------------------------------------------------------------
# span
# ---------------------------------------------------------------------------

class TestSpan:
    def test_emits_ok_outcome_with_duration(self, caplog):
        logger = logging.getLogger("hydra.observability.test.span.ok")
        with caplog.at_level(logging.INFO, logger=logger.name):
            with span("unit.op", logger=logger):
                pass
        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.outcome == "ok"
        assert record.span == "unit.op"
        assert record.duration_ms >= 0.0

    def test_emits_error_outcome_and_reraises(self, caplog):
        logger = logging.getLogger("hydra.observability.test.span.error")
        with caplog.at_level(logging.ERROR, logger=logger.name):
            with pytest.raises(RuntimeError, match="boom"):
                with span("unit.op", logger=logger):
                    raise RuntimeError("boom")
        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.outcome == "error"

    def test_ctx_fields_are_merged_into_event(self, caplog):
        logger = logging.getLogger("hydra.observability.test.span.ctx")
        with caplog.at_level(logging.INFO, logger=logger.name):
            with span("unit.op", logger=logger) as ctx:
                ctx["result_count"] = 3
        record = caplog.records[0]
        assert record.result_count == 3

    def test_static_fields_pass_through(self, caplog):
        logger = logging.getLogger("hydra.observability.test.span.fields")
        with caplog.at_level(logging.INFO, logger=logger.name):
            with span("unit.op", logger=logger, session_id="sess-1"):
                pass
        record = caplog.records[0]
        assert record.session_id == "sess-1"

    def test_drives_metrics_registry_on_success(self):
        metrics = MetricsRegistry()
        with span("unit.op", metrics=metrics):
            pass
        assert metrics.get_counter("unit.op.ok", labels={"span": "unit.op"}) == 1.0
        assert metrics.get_gauge("unit.op.duration_ms", labels={"span": "unit.op"}) is not None

    def test_drives_metrics_registry_on_error(self):
        metrics = MetricsRegistry()
        with pytest.raises(RuntimeError):
            with span("unit.op", metrics=metrics):
                raise RuntimeError("boom")
        assert metrics.get_counter("unit.op.error", labels={"span": "unit.op"}) == 1.0
        assert metrics.get_counter("unit.op.ok", labels={"span": "unit.op"}) == 0.0

    def test_secret_static_field_is_redacted_in_formatted_output(self, caplog):
        logger = logging.getLogger("hydra.observability.test.span.secret")
        with caplog.at_level(logging.INFO, logger=logger.name):
            with span("unit.op", logger=logger, authorization="Bearer sekrit"):
                pass
        record = caplog.records[0]
        from hydra_aci.structured_logging import StructuredJsonFormatter

        formatted = json.loads(StructuredJsonFormatter().format(record))
        assert formatted["extra"]["authorization"] == "[REDACTED]"
        assert "sekrit" not in json.dumps(formatted)
