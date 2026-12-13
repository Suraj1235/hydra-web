"""The probe's best-effort calls could block forever, and a hang is not an error.

PROVEN BY STACK DUMP on a live mount of bbc.com/news -- the `hydra-probe` worker,
still alive at t=48s:

    probe.py:830    _bridge_challenge_events(session, page)
    probe.py:559    challenge_type = _run_maybe_async(detect(page))
    verifier.py:43  return asyncio.run(...)
                    -> run_forever -> select -> GetQueuedCompletionStatus

`_run_maybe_async` calls `asyncio.run()` on a coroutine touching a Playwright page
owned by the MAIN thread's event loop. The fresh loop it creates waits on I/O
completions that will never arrive there. It is the FIRST thing `run_probe_loop`
does, which is why every real mount reports `trace=[]` and `actions_attempted=0`
and burns the whole 30s budget before returning the `probe="off"` result.

⚠ `_bridge_challenge_events` already wraps that call in `try/except Exception`.
**A HANG IS NOT AN EXCEPTION.** The guard cannot see it. That is the whole defect
here: the code believed it was protected.

WHAT THIS DOES AND DOES NOT DO. It bounds the probe's OWN calls, so a dead probe
fails FAST and VISIBLY instead of silently claiming a time budget it never used.
It does NOT make the probe work -- all five page-touching sites hang the same way
(559 detect, 604 login, 648/653 navigate, 667 stop), so bounding them makes each
FAIL rather than succeed. Restoring the capability means routing page coroutines
to the page's owning loop, which ALSO activates live-page actions during every
mount, and that is a decision rather than a refactor.

⚠ SCOPED TO `probe.py` DELIBERATELY. `verifier._run_maybe_async` is shared with
`head8_archive.py:3079` (`check_liveness`) and `verifier.py:593`
(`executor.execute`), which can legitimately run long. Bounding the shared bridge
would risk breaking real work; bounding the probe's best-effort calls cannot.
"""

from __future__ import annotations

import asyncio
import threading
import time

from hydra_aci.probe import _bridge_challenge_events


class _NeverCompletes:
    """A router whose detection blocks forever -- the measured live shape."""

    @staticmethod
    async def detect_challenge(page):  # noqa: ANN001, ARG004
        await asyncio.Event().wait()
        return "never"


class _Raises:
    @staticmethod
    async def detect_challenge(page):  # noqa: ANN001, ARG004
        raise RuntimeError("detector exploded")


def _run_with_deadline(fn, seconds: float) -> bool:
    """True if *fn* returned within *seconds*. The thread is a daemon, so a
    genuine hang cannot wedge the suite -- it just fails this assertion."""
    done = threading.Event()

    def _target() -> None:
        try:
            fn()
        finally:
            done.set()

    threading.Thread(target=_target, daemon=True).start()
    return done.wait(timeout=seconds)


def test_a_detector_that_never_returns_does_not_hang_the_probe() -> None:
    """THE MEASURED CASE: the worker sat in GetQueuedCompletionStatus forever."""
    session: dict = {"challenge_router": _NeverCompletes()}

    started = time.perf_counter()
    finished = _run_with_deadline(
        lambda: _bridge_challenge_events(session, page=object()), seconds=25.0
    )
    elapsed = time.perf_counter() - started

    assert finished, (
        "challenge detection never returned -- this is the live hang that makes "
        "every mount burn its 30s probe budget with an empty trace"
    )
    assert elapsed < 20.0, f"returned only after {elapsed:.1f}s"


def test_a_detector_that_raises_is_still_swallowed() -> None:
    """THE CONTROL: the existing best-effort contract is unchanged. A detector
    that ERRORS was always tolerated and must stay tolerated."""
    session: dict = {"challenge_router": _Raises()}

    _bridge_challenge_events(session, page=object())

    assert "challenge_events" not in session


def test_no_router_is_still_a_no_op() -> None:
    """The other half of best-effort: nothing configured, nothing happens."""
    session: dict = {}

    _bridge_challenge_events(session, page=object())
    _bridge_challenge_events(session, page=None)

    assert session == {}
