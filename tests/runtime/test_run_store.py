"""Tests for the Kernel-owned durable run journal (plan.md Task 6, L1652-1682).

``RunStore`` is a sqlite-backed journal keyed by ``run_id`` (== session_id,
matching ``merge_legacy_run_result``'s convention). It is NOT a second memory
system: H8's ``KnowledgeArchive`` (heads/head8_archive.py) remains the sole
owner of capability/selector/freshness memory. RunStore only journals
lifecycle/resume/diagnostics so a killed/restarted process can inspect and
resume a run.
"""

from __future__ import annotations

import json

import pytest

from hydra_aci.runtime.run_store import RunStore


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "runs.db"


def test_record_and_get_round_trip_across_two_independent_store_instances_same_path(db_path):
    store_a = RunStore(db_path=db_path)
    store_a.record_run_started(
        run_id="run-1",
        workspace_id="ws-1",
        tenant_id="tenant-1",
        goal="buy a widget",
        target="https://shop.example/cart?token=abc",
        deadline_at=None,
    )
    store_a.close()

    store_b = RunStore(db_path=db_path)
    record = store_b.get_run("run-1")
    assert record is not None
    assert record.run_id == "run-1"
    assert record.workspace_id == "ws-1"
    # target must be stripped of query/fragment (session.py's _safe_url convention)
    assert "token=abc" not in record.target_redacted
    assert record.target_redacted.startswith("https://shop.example")
    store_b.close()


def test_pending_record_arguments_are_redacted_before_touching_disk(db_path):
    store = RunStore(db_path=db_path)
    store.record_run_started(
        run_id="run-2",
        workspace_id="ws-1",
        tenant_id="tenant-1",
        goal="login",
        target="https://example.com",
        deadline_at=None,
    )
    canary_secret = "sk-canary-super-secret-value-12345"
    store.record_pending(
        run_id="run-2",
        resume_token="resume-abc",
        kind="mfa",
        tool_meta={"tool": "submit_login"},
        arguments={"password": canary_secret, "username": "alice"},
        expires_at=None,
    )
    store.close()

    raw_bytes = db_path.read_bytes()
    assert canary_secret.encode("utf-8") not in raw_bytes

    store2 = RunStore(db_path=db_path)
    record = store2.get_run("run-2")
    assert record is not None
    assert record.pending_kind == "mfa"
    assert record.resume_token == "resume-abc"
    assert canary_secret not in json.dumps(record.pending_record_json)
    store2.close()


def test_clear_pending_is_single_use_and_idempotent(db_path):
    store = RunStore(db_path=db_path)
    store.record_run_started(
        run_id="run-3",
        workspace_id="ws-1",
        tenant_id="tenant-1",
        goal="confirm purchase",
        target="https://example.com",
        deadline_at=None,
    )
    store.record_pending(
        run_id="run-3",
        resume_token="resume-xyz",
        kind="confirmation",
        tool_meta={},
        arguments={},
        expires_at=None,
    )

    first = store.clear_pending("run-3")
    assert first is True

    second = store.clear_pending("run-3")
    assert second is False

    record = store.get_run("run-3")
    assert record.pending_kind is None
    assert record.resume_token is None
    store.close()


def test_export_diagnostics_bundle_contains_route_choices_timings_versions_failure_class_and_cleanup_state_with_no_secret_or_url_query_leak(
    db_path,
):
    store = RunStore(db_path=db_path)
    store.record_run_started(
        run_id="run-4",
        workspace_id="ws-1",
        tenant_id="tenant-1",
        goal="scrape prices",
        target="https://shop.example/search?q=secret_query&api_key=shh",
        deadline_at=None,
    )
    store.record_run_update(
        run_id="run-4",
        status="executing",
        route_summary={"route": "structured_api", "fallback_reason": "h1_timeout"},
        telemetry={"api_key": "should-not-leak"},
        budgets_snapshot={"steps_used": 2},
    )
    store.record_terminal(
        run_id="run-4",
        status="blocked",
        answer_redacted=None,
        error={"failure_class": "browser_crash", "message": "crashed"},
    )
    store.record_cleanup(
        run_id="run-4",
        leases_released=1,
        tasks_cancelled=2,
        closed=True,
        orphaned=False,
    )

    bundle = store.export_diagnostics("run-4")
    assert bundle["run_id"] == "run-4"
    assert "route" in json.dumps(bundle["route_choices"])
    assert "created_at" in bundle["timings"]
    assert "hydra_version" in bundle["versions"]
    assert "dependency_mode" in bundle["versions"]
    assert bundle["failure_class"] == "browser_crash"
    assert bundle["cleanup"]["closed"] is True
    assert bundle["cleanup"]["orphaned"] is False

    dumped = json.dumps(bundle)
    assert "shh" not in dumped
    assert "secret_query" not in dumped
    assert "should-not-leak" not in dumped
    store.close()


def test_list_runs_filters_by_status_and_resumable_only(db_path):
    store = RunStore(db_path=db_path)
    store.record_run_started(
        run_id="run-5", workspace_id="ws-1", tenant_id="t", goal="g", target="https://a.example", deadline_at=None
    )
    store.record_pending(
        run_id="run-5",
        resume_token="r5",
        kind="mfa",
        tool_meta={},
        arguments={},
        expires_at=None,
    )
    store.record_run_update(
        run_id="run-5", status="needs_auth", route_summary={}, telemetry={}, budgets_snapshot={}
    )

    store.record_run_started(
        run_id="run-6", workspace_id="ws-1", tenant_id="t", goal="g2", target="https://b.example", deadline_at=None
    )
    store.record_terminal(run_id="run-6", status="verified", answer_redacted="done", error=None)

    all_runs = store.list_runs()
    assert {r.run_id for r in all_runs} == {"run-5", "run-6"}

    needs_auth = store.list_runs(status="needs_auth")
    assert {r.run_id for r in needs_auth} == {"run-5"}

    resumable = store.list_runs(resumable_only=True)
    assert {r.run_id for r in resumable} == {"run-5"}
    store.close()
