"""When the async bridge cannot run here, the probe should stop, not retry it.

`c875c70` bounded the probe's own bridge calls so a hang became a fast failure.
It left the SECOND half of the waste in place: the calls fail SEQUENTIALLY.

MEASURED on a live mount of bbc.com/news after that fix -- detection fails at its
5s bound, is swallowed by `except Exception`, and the loop proceeds to NAVIGATE,
which fails at its own 20s bound. ~25s per mount, spent discovering five times
over that `asyncio.run()` cannot drive a page owned by another event loop.

The first timeout already answers the question. A bridge that cannot run ONE
coroutine here cannot run the next one either -- that is a property of the
environment, not of the call -- so the honest move is to stop and say so.

⚠ SCOPED TO A TIMEOUT, deliberately. A detector that RAISES is a different thing
entirely: a broken detector on a working bridge, which the probe has always
tolerated and must keep tolerating. Only a bridge DEADLINE means "coroutines do
not run in this thread". Conflating the two would abort probes that work.

This is capability-neutral: it stops a subsystem that was going to fail anyway,
sooner. It does NOT decide whether the probe should be fixed or removed -- that
is a live-page-actions question and remains open.
"""

from __future__ import annotations

import asyncio

from hydra_aci.probe import (
    _bridge_challenge_events,
    _PROBE_BRIDGE_UNAVAILABLE,
)


class _NeverCompletes:
    @staticmethod
    async def detect_challenge(page):  # noqa: ANN001, ARG004
        await asyncio.Event().wait()
        return "never"


class _Raises:
    @staticmethod
    async def detect_challenge(page):  # noqa: ANN001, ARG004
        raise RuntimeError("detector exploded")


class _Works:
    @staticmethod
    async def detect_challenge(page):  # noqa: ANN001, ARG004
        return ""


def test_a_bridge_timeout_marks_the_bridge_unavailable() -> None:
    """THE MEASURED CASE: the first timeout already proves the bridge is dead."""
    session: dict = {"challenge_router": _NeverCompletes()}

    _bridge_challenge_events(session, page=object())

    assert session.get(_PROBE_BRIDGE_UNAVAILABLE) is True, (
        "a bridge deadline is the environment saying coroutines do not run here; "
        "the probe should not spend another 20s rediscovering that"
    )


def test_a_detector_that_raises_does_not_condemn_the_bridge() -> None:
    """THE BOUND, and it is the whole reason this is scoped to a TIMEOUT.

    A broken detector on a WORKING bridge is a case the probe has always
    tolerated. Marking the bridge dead here would abort probes that function.
    """
    session: dict = {"challenge_router": _Raises()}

    _bridge_challenge_events(session, page=object())

    assert not session.get(_PROBE_BRIDGE_UNAVAILABLE)


def test_a_working_bridge_is_never_marked() -> None:
    """THE CONTROL: the ordinary path must not move."""
    session: dict = {"challenge_router": _Works()}

    _bridge_challenge_events(session, page=object())

    assert not session.get(_PROBE_BRIDGE_UNAVAILABLE)


def test_the_loop_stops_on_an_unavailable_bridge() -> None:
    """The flag has to reach the loop, or it is a fact nobody acts on -- the
    exact shape of three other defects in this project."""
    from hydra_aci.probe import ProbeBudget, run_probe_loop
    from tests.probe.xhr_fixture import FakePage

    # The SHARED fixture, not a hand-rolled double: `run_probe_loop` attaches the
    # sniffer to the page, so `object()` fails on `.on` before the loop is even
    # reached -- which proves nothing about the bridge.
    session: dict = {
        "capabilities": [],
        "route_plan": {"route": None},
        "page": FakePage(url="https://shop.example/products"),
        "challenge_router": _NeverCompletes(),
    }

    result = run_probe_loop(
        "https://shop.example/products",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )

    assert result.stop_reason == "probe_bridge_unavailable", result.stop_reason
    assert result.should_continue_browser is False
