"""FORM-C17a (third half): a click that provably did not land is retried ONCE.

MEASURED live on kff.org's ACA subsidy calculator, C17a run r2 (2026-08-13,
18:05-18:13), reading the DRIVER'S OWN prompts rather than the board envelope.
Both employer-coverage radios, after the click Hydra reported as a success::

    step  4  click_no_employer_coverage -> success
    step  9  (driver's own JS) employer-coverage=1:checked=false
                               employer-coverage=0:checked=false
    step 10  click_no_employer_coverage -> success
    step 11  (driver's own JS) employer=1:false,0:false
    step 14  click_no_employer_coverage -> success
    step 15  (driver's own JS) employer-coverage-0 val=0 checked=TRUE label=No

The click genuinely did not land twice, Hydra called both attempts a success,
and the page took it on the third with nothing else changed. Six of that run's
sixteen steps went on discovering, by hand, a fact Hydra could have measured in
the step itself -- and the run died at its ceiling.

WHY A RETRY AND NOT JUST A LOUD FAILURE. Reporting the failure is the first half
and it is not enough on its own; this codebase has already paid to learn that.
From the gated-field rescue two branches above: "c4d4da5 added the hint below;
C15 then stayed at 1/3 with rescue_click=False in all three runs -- the driver
was told a deterministic fix existed and never took it." Telling a driver to
retry costs a whole round trip (~85% of wall) and it may simply not.

WHY THIS IS SAFE, WHICH A BLANKET CLICK RETRY WOULD NOT BE. A click is not
idempotent in general -- "Add to cart" twice adds two. The guard is that this
fires ONLY when a ``checked_equals`` postcondition FAILED, i.e. the control was
FOUND and demonstrably did NOT reach the state the click was supposed to produce.
A control that did not change cannot have had a side effect worth fearing. It is
bounded to exactly one extra attempt by a flag on ``tool_meta``, the same
mechanism and the same ceiling as ``_field_rescue_tried``, so there is no
recursion beyond it -- and if the retry also fails, the loud failure stands.
"""
from __future__ import annotations

from typing import Any, Optional

import pytest

from hydra_aci.action_executor import ActionExecutor


def _check(passed: bool, **extra: Any) -> dict[str, Any]:
    base = {"type": "checked_equals", "passed": passed, "element_found": True}
    base.update(extra)
    return base


def _postconditions(status: str, checks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"status": status, "checks": checks}


def _should(
    action: str, postconditions: Optional[dict[str, Any]], meta: dict[str, Any]
) -> bool:
    return ActionExecutor._click_should_be_retried(action, postconditions, meta)


def test_a_click_whose_checked_state_did_not_land_is_retried() -> None:
    meta: dict[str, Any] = {}
    assert _should("click", _postconditions("failed", [_check(False, expected=True, actual=False)]), meta) is True


def test_the_retry_happens_exactly_once() -> None:
    """Bounded by a flag on tool_meta -- the same ceiling as _field_rescue_tried."""
    meta: dict[str, Any] = {}
    failed = _postconditions("failed", [_check(False, expected=True, actual=False)])
    assert _should("click", failed, meta) is True
    meta["_click_retry_tried"] = True
    assert _should("click", failed, meta) is False, (
        "a second retry would be an unbounded loop inside one step"
    )


def test_an_indeterminate_check_is_not_retried() -> None:
    """The verification selector did not resolve: nothing was measured, so
    nothing is known to have failed -- and success is preserved upstream."""
    meta: dict[str, Any] = {}
    postconditions = _postconditions(
        "failed",
        [{"type": "checked_equals", "passed": False, "element_found": False,
          "indeterminate": True, "expected": True}],
    )
    assert _should("click", postconditions, meta) is False


def test_a_passing_postcondition_is_not_retried() -> None:
    meta: dict[str, Any] = {}
    assert _should("click", _postconditions("passed", [_check(True, expected=True, actual=True)]), meta) is False


def test_a_non_state_failure_is_not_retried() -> None:
    """A link whose url postcondition failed has ALREADY had its side effect.

    This is the whole reason the retry is keyed on the state checks rather than
    on "the postcondition failed": re-clicking something that navigated, bought,
    or submitted is exactly the non-idempotent repeat a blanket retry would
    cause.
    """
    meta: dict[str, Any] = {}
    postconditions = _postconditions(
        "failed", [{"type": "url_hash_equals", "passed": False}]
    )
    assert _should("click", postconditions, meta) is False


def test_a_type_is_not_retried_by_this_path() -> None:
    """`type` has its OWN bounded rescue; two rescues on one action would stack."""
    meta: dict[str, Any] = {}
    assert _should("type", _postconditions("failed", [_check(False, expected=True, actual=False)]), meta) is False


def test_a_submit_is_not_retried() -> None:
    meta: dict[str, Any] = {}
    assert _should("submit_form", _postconditions("failed", [_check(False, expected=True, actual=False)]), meta) is False


def test_no_postconditions_is_not_retried() -> None:
    assert _should("click", None, {}) is False


@pytest.mark.asyncio
async def test_the_retry_is_actually_taken_and_a_landing_click_reports_success() -> None:
    """End to end through `execute`: the kff shape, where attempt 2 lands.

    Attempt 1 leaves the radio unchecked (the measured live behaviour); attempt
    2 checks it. The step must come back a SUCCESS carrying the verified state,
    without the driver having spent a single round trip on it.
    """
    from unittest.mock import AsyncMock, MagicMock

    executor = ActionExecutor(MagicMock())
    executor.sdk.config.click_delay = 0
    # No challenge router: the executor's H7 checkpoint treats a router-less SDK
    # as "nothing to resolve", which is what a bare MagicMock cannot express.
    executor.sdk.router = None
    clicks = {"n": 0}

    camouflage = MagicMock()

    async def _click(*args: Any, **kwargs: Any) -> None:
        clicks["n"] += 1

    camouflage.human_move_and_click = AsyncMock(side_effect=_click)

    page = MagicMock()
    page.url = "https://www.kff.org/interactive/subsidy-calculator/"

    async def _evaluate(expression: str, argument: Any = None) -> Any:
        # The postcondition read: unchecked until the SECOND click has happened.
        if isinstance(argument, dict) and "expected" in argument:
            return {"found": True, "matched": clicks["n"] >= 2, "actual": clicks["n"] >= 2}
        return True

    page.evaluate = AsyncMock(side_effect=_evaluate)

    meta = {
        "action": "click",
        "role": "radio",
        "target_name": "No",
        "selector": '[id="employer-coverage-0"]',
        "_camouflage": camouflage,
        "postcondition": {
            "checked_equals": {
                "selector": '[id="employer-coverage-0"]',
                "expected": True,
            }
        },
        "verifier": {"type": "postcondition", "checks": ["checked_equals"]},
    }

    result = await executor.execute(page, meta, {}, "s1")

    assert clicks["n"] == 2, f"exactly one retry was expected, got {clicks['n']} click(s)"
    assert result.get("success") is True, result
    assert "checked" in str(result.get("details") or "").lower(), result


@pytest.mark.asyncio
async def test_a_click_that_never_lands_still_fails_loudly() -> None:
    """The retry must not become a way to launder a click that does nothing."""
    from unittest.mock import AsyncMock, MagicMock

    executor = ActionExecutor(MagicMock())
    executor.sdk.config.click_delay = 0
    # No challenge router: the executor's H7 checkpoint treats a router-less SDK
    # as "nothing to resolve", which is what a bare MagicMock cannot express.
    executor.sdk.router = None
    clicks = {"n": 0}

    camouflage = MagicMock()

    async def _click(*args: Any, **kwargs: Any) -> None:
        clicks["n"] += 1

    camouflage.human_move_and_click = AsyncMock(side_effect=_click)

    page = MagicMock()
    page.url = "https://example.com"

    async def _evaluate(expression: str, argument: Any = None) -> Any:
        if isinstance(argument, dict) and "expected" in argument:
            return {"found": True, "matched": False, "actual": False}
        return True

    page.evaluate = AsyncMock(side_effect=_evaluate)

    meta = {
        "action": "click",
        "role": "radio",
        "target_name": "No",
        "selector": '[id="never-takes"]',
        "_camouflage": camouflage,
        "postcondition": {
            "checked_equals": {"selector": '[id="never-takes"]', "expected": True}
        },
        "verifier": {"type": "postcondition", "checks": ["checked_equals"]},
    }

    result = await executor.execute(page, meta, {}, "s1")

    assert clicks["n"] == 2, "bounded to one retry"
    assert result.get("success") is False, result
    assert "did not" in str(result.get("error") or "").lower(), result


@pytest.mark.asyncio
async def test_the_retry_is_rearmed_for_the_next_step() -> None:
    """The bound is per CALL, not per tool lifetime.

    ``tool_meta`` is the compiled tool's own dict and the driver re-uses it on
    every step, so a flag left set would silently disarm the retry for the rest
    of the run after a single use. C17a's radio took the click on a LATER
    attempt -- precisely the case that needs the retry a second time.
    """
    from unittest.mock import AsyncMock, MagicMock

    executor = ActionExecutor(MagicMock())
    executor.sdk.config.click_delay = 0
    executor.sdk.router = None
    clicks = {"n": 0}
    lands_from = {"n": 99}

    camouflage = MagicMock()

    async def _click(*args: Any, **kwargs: Any) -> None:
        clicks["n"] += 1

    camouflage.human_move_and_click = AsyncMock(side_effect=_click)

    page = MagicMock()
    page.url = "https://example.com"

    async def _evaluate(expression: str, argument: Any = None) -> Any:
        if isinstance(argument, dict) and "expected" in argument:
            landed = clicks["n"] >= lands_from["n"]
            return {"found": True, "matched": landed, "actual": landed}
        return True

    page.evaluate = AsyncMock(side_effect=_evaluate)

    meta = {
        "action": "click",
        "role": "radio",
        "target_name": "No",
        "selector": '[id="stubborn"]',
        "_camouflage": camouflage,
        "postcondition": {
            "checked_equals": {"selector": '[id="stubborn"]', "expected": True}
        },
        "verifier": {"type": "postcondition", "checks": ["checked_equals"]},
    }

    # Driver step 1: never lands. Two clicks, then a loud failure.
    first = await executor.execute(page, meta, {}, "s1")
    assert first.get("success") is False
    assert clicks["n"] == 2
    assert "_click_retry_tried" not in meta, (
        "the flag must not survive the call, or the next step gets no retry"
    )

    # Driver step 2, SAME meta object: the page now takes the 4th click.
    lands_from["n"] = 4
    second = await executor.execute(page, meta, {}, "s1")
    assert clicks["n"] == 4, f"the retry must be re-armed, got {clicks['n']} clicks"
    assert second.get("success") is True, second


@pytest.mark.asyncio
async def test_a_link_whose_url_postcondition_failed_is_not_told_it_was_retried() -> None:
    """A non-state check lands on the failure branch having never been retried."""
    from unittest.mock import AsyncMock, MagicMock

    executor = ActionExecutor(MagicMock())
    executor.sdk.config.click_delay = 0
    executor.sdk.router = None
    camouflage = MagicMock()
    camouflage.human_move_and_click = AsyncMock()

    page = MagicMock()
    page.url = "https://example.com/still-here"
    page.evaluate = AsyncMock(return_value=True)

    meta = {
        "action": "click",
        "role": "link",
        "target_name": "Docs",
        "selector": '[id="docs"]',
        "_camouflage": camouflage,
        "postcondition": {
            "url_hash_equals": {"expected_hash": "0" * 64, "expected_length": 10}
        },
        "verifier": {"type": "postcondition", "checks": ["url_hash_equals"]},
    }

    result = await executor.execute(page, meta, {}, "s1")
    assert result.get("success") is False
    assert "after a retry" not in str(result.get("error") or ""), result
