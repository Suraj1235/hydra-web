"""An adapter that hangs in close() must not take the whole measurement with it.

MEASURED, and it cost a real run: a confirming local-13 suite froze after
crawl4ai's final task -- output dead at 3,488 lines, process alive, ten minutes,
no `Results written`. It had to be killed, and because the suite writes
`latest.json` / `REPORT.md` AFTER the adapter loop, the run produced NO ARTIFACT
AT ALL. Twenty-six minutes of live measurement, gone.

The cause is one unbounded await:

    if hasattr(adapter_instance, "close"):
        try:
            await adapter_instance.close()          # no timeout
        except Exception as exc:
            logger.warning("Adapter close() failed: %s", exc)

The `except` catches a teardown that RAISES and lets the run finish. A teardown
that never returns is not an exception, so nothing catches it. Every per-task
call is already bounded (`asyncio.wait_for(adapter.run_task(...), timeout=...)`
at runner.py:623) -- teardown was the one unbounded await left, and it is the
one that ate a run.

This is a harness-reliability defect, not an adapter bug: crawl4ai's own
playwright teardown hanging on Windows is somebody else's problem, but losing
the whole measurement to it is ours. The bound belongs on OUR side, where it
protects every adapter present and future.
"""

from __future__ import annotations

import asyncio

import pytest

from benchmarks.harness.runner import _close_adapter_bounded


class _HangingAdapter:
    name = "hangs"

    async def close(self) -> None:
        await asyncio.sleep(3600)


class _RaisingAdapter:
    name = "raises"

    async def close(self) -> None:
        raise RuntimeError("teardown exploded")


class _CleanAdapter:
    name = "clean"

    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _NoCloseAdapter:
    name = "no-close"


@pytest.mark.asyncio
async def test_a_hanging_teardown_returns_instead_of_blocking_forever() -> None:
    """THE DEFECT. Without the bound this never returns and the run writes
    nothing."""
    await asyncio.wait_for(
        _close_adapter_bounded(_HangingAdapter(), timeout=0.1), timeout=5
    )


@pytest.mark.asyncio
async def test_a_raising_teardown_is_still_swallowed() -> None:
    """Pre-existing behaviour must survive: a teardown that explodes must not
    end the run either."""
    await _close_adapter_bounded(_RaisingAdapter(), timeout=5)


@pytest.mark.asyncio
async def test_a_clean_teardown_still_runs_to_completion() -> None:
    """THE BOUND THAT MATTERS: this must not become 'skip teardown'. A browser
    left open leaks for the rest of the suite."""
    adapter = _CleanAdapter()
    await _close_adapter_bounded(adapter, timeout=5)
    assert adapter.closed is True


@pytest.mark.asyncio
async def test_an_adapter_without_close_is_fine() -> None:
    await _close_adapter_bounded(_NoCloseAdapter(), timeout=5)


@pytest.mark.asyncio
async def test_the_hang_is_reported_not_silent() -> None:
    """A measurement that silently loses its teardown is how the next hang goes
    undiagnosed."""
    import logging

    logger = logging.getLogger("bench.runner")
    records: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _Capture()
    logger.addHandler(handler)
    try:
        await _close_adapter_bounded(_HangingAdapter(), timeout=0.1)
    finally:
        logger.removeHandler(handler)

    assert any("hangs" in message for message in records), records
