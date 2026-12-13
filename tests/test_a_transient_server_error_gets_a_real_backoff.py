"""A transient 5xx defeated the whole retry budget in three seconds.

MEASURED on OB10. The Treasury API holds exactly the answer the goal wants --

    sort=-record_date  ->  200, record_date 2026-08-06,
                           tot_pub_debt_out_amt 39,890,263,441,627.83

which is inside OB10's expected $33-45T range. But the endpoint intermittently
returns 500, and a live run logged:

    ActionExecutor: API call got 500, retrying (1/2)...
    ActionExecutor: API call got 500, retrying (2/2)...

then gave up and answered from page chrome instead. Re-probed by hand minutes
later, the IDENTICAL query returned 200 -- so the outage was transient, not a
malformed request. (Worth recording: the first hypothesis was that a
`sort` + `page[size]` COMBINATION was rejected. Re-running the exact same URL
disproved it. Confirming before building is what saved that fix.)

The retry budget is `1.0 * (attempt + 1)` with `max_retries = 2`, so the three
attempts land at t=0, t=1s and t=3s. Any wobble lasting longer than about three
seconds takes all of them, and a public API that recovers in five is missed.

Linear-and-short is the defect. This makes the schedule exponential with jitter
and gives it enough span to outlast an ordinary blip, while keeping the total
bounded so a genuinely dead endpoint still fails fast rather than holding a
step budget hostage.

Tested as a pure schedule so the suite never actually sleeps.
"""
from __future__ import annotations

import pytest

from hydra_aci.action_executor import (
    _API_RETRY_MAX_ATTEMPTS,
    _API_RETRY_MAX_TOTAL_DELAY_S,
    _api_retry_delay_seconds,
)


def test_the_schedule_is_exponential_not_linear():
    """THE REGRESSION -- 1s, 2s, 3s reaches only ~3s of coverage."""
    delays = [
        _api_retry_delay_seconds(i, jitter=0.0)
        for i in range(_API_RETRY_MAX_ATTEMPTS)
    ]
    assert delays == sorted(delays), delays
    # each step at least doubles the previous, which linear growth never does
    for earlier, later in zip(delays, delays[1:]):
        assert later >= earlier * 2, delays


def test_it_outlasts_the_measured_blip():
    """The old budget was exhausted in 3s. A public API that recovers in five
    seconds has to be caught, or the class fails for no capability reason."""
    total = sum(_api_retry_delay_seconds(i, jitter=0.0) for i in range(3))
    assert total >= 6.0, total


def test_a_dead_endpoint_still_fails_fast():
    """Bounded on purpose: retrying forever would hold the step budget hostage
    for an endpoint that is genuinely down.

    Asserts the ACTUALLY CONFIGURED budget rather than a hypothetical run of
    eight attempts -- an assertion about a schedule the code never executes
    proves nothing and would force the shape of one it does."""
    total = sum(
        _api_retry_delay_seconds(i, jitter=1.0) for i in range(_API_RETRY_MAX_ATTEMPTS)
    )
    assert total <= _API_RETRY_MAX_TOTAL_DELAY_S, total
    assert _API_RETRY_MAX_ATTEMPTS >= 3, "three sleeps is the measured minimum"


def test_jitter_spreads_retries_without_reordering_them():
    """Two runs hitting one recovering endpoint in lockstep re-collide on every
    attempt; jitter breaks that. It must never make a delay negative or shorter
    than the previous step's floor."""
    for attempt in range(4):
        base = _api_retry_delay_seconds(attempt, jitter=0.0)
        for jitter in (0.0, 0.5, 1.0):
            value = _api_retry_delay_seconds(attempt, jitter=jitter)
            assert base <= value <= base * 1.5 + 0.001, (attempt, jitter, value)


@pytest.mark.parametrize("attempt", [0, 1, 2, 3])
def test_every_delay_is_positive(attempt):
    assert _api_retry_delay_seconds(attempt, jitter=0.0) > 0


def test_the_first_retry_is_still_prompt():
    """Most 5xx blips clear immediately; the first retry must not sit idle for
    seconds and make the common case slower than it was."""
    assert _api_retry_delay_seconds(0, jitter=0.0) <= 1.0
