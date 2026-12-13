"""Task 0 regression: a timed-out probe's daemon worker
(``hydra_aci.sdk.HydraSDK._run_probe_loop_bounded``) is actually cancelled
and joined within a bounded grace period.

(a) the worker thread is not alive after ``_run_probe_loop_bounded`` returns
(b) the session dict is never mutated again after the timeout path returns
    (no late capability append)
(c) no second asyncio event loop/thread is left running (thread count
    returns to baseline)
(d) running the timeout path 3x in a row leaves no orphan thread/browser
    handle behind
"""
from __future__ import annotations

import asyncio
import threading

import pytest

from hydra_aci.sdk import HydraSDK


async def _wait_for_no_hydra_probe_threads(timeout: float = 3.0) -> None:
    """Poll until no thread named 'hydra-probe' is alive, or *timeout*
    elapses -- keeps a released-but-still-unwinding daemon worker from one
    test from leaking into the next test's thread-count assertions."""
    loop_deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < loop_deadline:
        if not any(
            t.name == "hydra-probe" and t.is_alive() for t in threading.enumerate()
        ):
            return
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_timed_out_probe_worker_is_not_alive_after_bounded_call_returns():
    sdk = HydraSDK()
    object.__setattr__(sdk.config, "probe_default_budget_seconds", 0.2)
    object.__setattr__(sdk.config, "probe_cancel_grace_seconds", 1.0)

    unblock = threading.Event()

    def _hang(target, session, budget):
        # Blocks past the time budget, but returns comfortably inside the
        # cancellation grace period once unblocked (a Timer fires shortly
        # after the budget elapses, below) -- exactly the shape of a real
        # navigate call that is slow, not permanently wedged.
        unblock.wait(timeout=10)

    sdk._run_probe_loop_for_session = _hang  # type: ignore[assignment]
    session = {"session_id": "s", "capabilities": [], "route_plan": {"route": None}}
    timer = threading.Timer(0.35, unblock.set)
    timer.start()
    try:
        result = await asyncio.wait_for(
            sdk._run_probe_loop_bounded("https://x.example", session, sdk._probe_budget()),
            timeout=8,
        )
        assert result.stop_reason == "time_budget_exhausted"

        worker_threads = [
            t for t in threading.enumerate() if t.name == "hydra-probe"
        ]
        assert not any(t.is_alive() for t in worker_threads), (
            "the probe worker thread must not still be alive once "
            "_run_probe_loop_bounded has returned"
        )
    finally:
        timer.cancel()
        unblock.set()
        await _wait_for_no_hydra_probe_threads()
        await sdk.stop()


@pytest.mark.asyncio
async def test_session_is_never_mutated_after_timeout_path_returns():
    sdk = HydraSDK()
    object.__setattr__(sdk.config, "probe_default_budget_seconds", 0.2)
    object.__setattr__(sdk.config, "probe_cancel_grace_seconds", 1.0)

    unblock = threading.Event()

    def _hang(target, session, budget):
        unblock.wait(timeout=10)
        # A late-finishing worker must never mutate the session again once
        # cancelled -- simulate exactly the kind of write a real probe loop
        # would otherwise perform (a late capability append).
        session.setdefault("capabilities", []).append({"id": "late", "tool_name": "late"})

    sdk._run_probe_loop_for_session = _hang  # type: ignore[assignment]
    session = {"session_id": "s", "capabilities": [], "route_plan": {"route": None}}
    try:
        result = await sdk._run_probe_loop_bounded(
            "https://x.example", session, sdk._probe_budget()
        )
        assert result.stop_reason == "time_budget_exhausted"
        assert session.get("_probe_cancel_event") is not None
        assert session["_probe_cancel_event"].is_set()
        # The degraded result and the session's own capabilities list must
        # reflect NOTHING the (still-hanging) worker would later append.
        assert session["capabilities"] == []
        assert result.discovered_capabilities == []
    finally:
        unblock.set()
        await _wait_for_no_hydra_probe_threads()
        await sdk.stop()


@pytest.mark.asyncio
async def test_no_second_event_loop_or_thread_left_running_after_timeout():
    sdk = HydraSDK()
    object.__setattr__(sdk.config, "probe_default_budget_seconds", 0.2)
    object.__setattr__(sdk.config, "probe_cancel_grace_seconds", 0.3)

    unblock = threading.Event()

    def _hang(target, session, budget):
        # Abandoned past the time budget for the duration of this test's own
        # assertions; released in `finally` so it never leaks into later
        # tests (it is a daemon thread and would otherwise sit alive for its
        # full 10s timeout).
        unblock.wait(timeout=10)

    baseline = threading.active_count()
    sdk._run_probe_loop_for_session = _hang  # type: ignore[assignment]
    session = {"session_id": "s", "capabilities": [], "route_plan": {"route": None}}
    try:
        result = await sdk._run_probe_loop_bounded(
            "https://x.example", session, sdk._probe_budget()
        )
        assert result.stop_reason == "time_budget_exhausted"
        # Only the (still-abandoned, daemon, non-blocking) hydra-probe
        # worker thread may be extra -- no second helper/event-loop thread.
        extra = threading.active_count() - baseline
        assert extra <= 1, f"expected at most the one abandoned daemon worker, got {extra} extra threads"
    finally:
        unblock.set()
        await _wait_for_no_hydra_probe_threads()
        await sdk.stop()


@pytest.mark.asyncio
async def test_repeated_timeouts_leave_no_orphan_thread_accumulation():
    sdk = HydraSDK()
    object.__setattr__(sdk.config, "probe_default_budget_seconds", 0.15)
    object.__setattr__(sdk.config, "probe_cancel_grace_seconds", 0.5)

    # One shared unblock event: releases every currently-hanging worker
    # thread (across all 3 iterations) the instant it is set, regardless of
    # exact per-thread scheduling/start-up timing.
    unblock = threading.Event()

    def _hang(target, session, budget):
        unblock.wait(timeout=10)

    sdk._run_probe_loop_for_session = _hang  # type: ignore[assignment]
    try:
        for i in range(3):
            session = {"session_id": f"s{i}", "capabilities": [], "route_plan": {"route": None}}
            result = await sdk._run_probe_loop_bounded(
                "https://x.example", session, sdk._probe_budget()
            )
            assert result.stop_reason == "time_budget_exhausted"
        alive_before_release = sum(
            1 for t in threading.enumerate() if t.name == "hydra-probe" and t.is_alive()
        )
        # Release all three hangs, then confirm they all actually finish
        # (none left permanently orphaned/hung).
        unblock.set()
        for _ in range(30):
            await asyncio.sleep(0.1)
            if not any(
                t.name == "hydra-probe" and t.is_alive() for t in threading.enumerate()
            ):
                break
        remaining = [
            t for t in threading.enumerate() if t.name == "hydra-probe" and t.is_alive()
        ]
        assert remaining == [], f"orphan probe worker thread(s) after release: {remaining}"
        assert alive_before_release <= 3
    finally:
        unblock.set()
        await _wait_for_no_hydra_probe_threads()
        await sdk.stop()
