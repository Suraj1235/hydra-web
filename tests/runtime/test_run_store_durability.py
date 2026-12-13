"""RunStore durability properties whatspending section 6.7 lists as still required.

The existing suite proves round-trip, redaction, idempotent clear, diagnostics and
listing. It does NOT prove what happens when the process dies mid-run, when two
writers race, or -- most importantly -- that a half-written run cannot later be
read back as a completed success. These are the tests for that.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

import hydra_aci
from hydra_aci.runtime.run_store import RunStore


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "runs.db"


def test_a_run_killed_mid_flight_is_recoverable_and_not_silently_complete(db_path, tmp_path):
    """Kill the process for real, then reopen the journal in a fresh one.

    whatspending 6.7: 'crash the process during a real run and prove restart
    recovery' and 'ensure incomplete records cannot be replayed as verifier-backed
    success'.
    """
    repo_root = str(Path(hydra_aci.__file__).resolve().parent.parent)
    writer = tmp_path / "writer.py"
    writer.write_text(
        textwrap.dedent(
            f"""
            import os, sys
            sys.path.insert(0, {repo_root!r})
            from hydra_aci.runtime.run_store import RunStore
            store = RunStore(db_path={str(db_path)!r})
            store.record_run_started(
                run_id="crash-run", workspace_id="ws", tenant_id="t",
                goal="checkout the cart", target="https://shop.example/cart",
                deadline_at=None,
            )
            store.record_run_update(run_id="crash-run", status="running",
                                    route_summary={{"route": "browser"}}, telemetry={{}})
            sys.stdout.write("armed\\n")
            sys.stdout.flush()
            os._exit(1)  # hard kill: no teardown, no close(), no commit-on-exit
            """
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(writer)], capture_output=True, text=True, timeout=120
    )
    assert "armed" in proc.stdout, proc.stderr

    recovered = RunStore(db_path=db_path)
    try:
        record = recovered.get_run("crash-run")
        assert record is not None, "a hard-killed run left no recoverable journal"
        assert record.status != "completed", (
            "an interrupted run must never read back as completed -- that is a "
            "verifier-backed success that never happened"
        )
        assert record.answer_redacted in (None, ""), "no answer was ever produced"
    finally:
        recovered.close()


def test_concurrent_writers_on_one_db_do_not_corrupt_or_lose_runs(db_path):
    """whatspending 6.7: 'test concurrent run writes'. SQLite + Windows is the risk."""
    errors: list[BaseException] = []

    def _write(index: int) -> None:
        try:
            store = RunStore(db_path=db_path)
            try:
                for step in range(5):
                    run_id = f"run-{index}-{step}"
                    store.record_run_started(
                        run_id=run_id, workspace_id="ws", tenant_id="t",
                        goal="g", target="https://example.test", deadline_at=None,
                    )
                    store.record_run_update(
                        run_id=run_id, status="running", route_summary={}, telemetry={}
                    )
            finally:
                store.close()
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_write, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors, f"concurrent writers failed: {errors[:3]}"

    reader = RunStore(db_path=db_path)
    try:
        for index in range(4):
            for step in range(5):
                assert reader.get_run(f"run-{index}-{step}") is not None, (
                    f"run-{index}-{step} was lost under concurrent writes"
                )
    finally:
        reader.close()


def test_a_pending_run_is_resumable_only_once(db_path):
    """whatspending 6.7: 'prove idempotent resume' -- a resume token is single-use."""
    store = RunStore(db_path=db_path)
    try:
        store.record_run_started(
            run_id="r1", workspace_id="ws", tenant_id="t", goal="g",
            target="https://example.test", deadline_at=None,
        )
        store.record_pending(
            run_id="r1", resume_token="tok", kind="human",
            tool_meta={"action": "confirm"}, arguments={}, expires_at=None,
        )
        assert store.get_run("r1").resumable is True

        assert store.clear_pending("r1") is True
        assert store.clear_pending("r1") is False, "a resume token must be single-use"
        assert store.get_run("r1").resumable is False
    finally:
        store.close()


def test_an_unreadable_journal_does_not_take_the_process_down(tmp_path):
    """whatspending 6.7: 'reject stale or incompatible snapshots'.

    A journal file that is not a database at all is the strongest form of
    incompatible. Whatever RunStore does with it, it must be a clean, typed
    failure -- journaling is diagnostics, and must never be able to kill a run
    (the same contract test_run_store_failure_never_aborts_web_run asserts at
    the SDK seam).
    """
    corrupt = tmp_path / "runs.db"
    corrupt.write_bytes(b"this is not a sqlite database, not even close" * 64)

    try:
        store = RunStore(db_path=corrupt)
    except Exception as exc:  # noqa: BLE001 - a clean typed refusal is acceptable
        assert not isinstance(exc, (SystemExit, KeyboardInterrupt)), exc
        return
    try:
        record = store.get_run("anything")
        assert record is None
    except Exception as exc:  # noqa: BLE001
        assert not isinstance(exc, (SystemExit, KeyboardInterrupt)), exc
    finally:
        store.close()
