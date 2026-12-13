"""OB01 hit a 403 at the door and the wall detector said it was not a wall.

MEASURED, driver present, run shape verbatim:

    1. read_web_page {"url": "https://sec.gov"}
       answer: "Navigation to https://sec.gov returned HTTP 403 -- this is an
                error page, not the content you wanted."
    status='completed'  stop_reason='no_answer_found'  steps=1
    _looks_walled(run) -> False

`_looks_walled` already carries a door-block check written for exactly this
text ("http 403" / "http 429" in the blob), added because a door-level block
often names no challenge at all. But it sits BELOW a progress guard:

    if status not in _WALLED_STATUSES:
        if status != "failed" or int(result.get("steps") or 0) != 0:
            return False

OB01 is `completed`/1, so the check it needs is unreachable.

The guard's intent is sound -- "a run that did REAL WORK and then failed is not
a wall, and retrying it doubles the wall clock for nothing". The mistake is
measuring work by STEP COUNT. OB01's single step IS the wall.

AND "no successful steps" cannot stand in for it. MEASURED: the 403 read is
recorded

    tool='read_web_page' success=True status='success' executed=True

-- the TOOL worked, the PAGE was a wall -- so every success-based test would
call this progress too. What is actually true is that the run produced NO
ANSWER, which `stop_reason` states outright.

Why it matters beyond one class: `data.sec.gov` serves the browser UA a 200 and
`fetch_structured` already returns FY2023 val=383,285,000,000 ($383,285
millions), which is precisely what OB01 asks for. The answer is reachable and
only the routing is shut -- the wall detector is the first of the two closed
gates.
"""
from __future__ import annotations

import importlib

import pytest

orch = importlib.import_module("hydra_aci.runtime.orchestrator")

#: OB01's run, as the SDK actually returned it -- flags copied from the live
#: dump rather than invented, including `success=True` on the blocked read.
OB01_RUN = {
    "status": "completed",
    "stop_reason": "no_answer_found",
    "steps": 1,
    "answer": (
        "Navigation to https://sec.gov returned HTTP 403 -- this is an error "
        "page, not the content you wanted. Do NOT build a URL from a title or "
        "slug; open the link on the page instead (a click_* tool), or use a "
        "URL that appeared verbatim in a tool output."
    ),
    "trace": [
        {
            "tool": "read_web_page",
            "args": {"url": "https://sec.gov"},
            "success": True,
            "status": "success",
            "executed": True,
        }
    ],
    "results": [
        {"tool": "read_web_page", "args": {"url": "https://sec.gov"}, "success": True}
    ],
}


def test_a_door_block_that_produced_no_answer_is_a_wall():
    """THE DEFECT."""
    assert orch._looks_walled(OB01_RUN) is True


def test_the_blocked_read_is_recorded_as_a_SUCCESS():
    """Pins the measurement the fix had to be built around: any rule keyed on
    'no step succeeded' would have missed this run entirely."""
    assert OB01_RUN["trace"][0]["success"] is True
    assert OB01_RUN["trace"][0]["status"] == "success"


def test_a_run_that_answered_is_not_a_wall_even_if_it_saw_a_403():
    """The guard must keep its real job. A run that produced an answer did the
    work; re-routing it to an API doubles the wall clock for nothing, and a 403
    mentioned in passing must not undo that."""
    answered = dict(OB01_RUN)
    answered["stop_reason"] = "verified_success"
    answered["answer"] = (
        "Apple's total net sales were $383,285 million. (One sub-request "
        "returned HTTP 403 and was skipped.)"
    )

    assert orch._looks_walled(answered) is False


def test_a_long_run_that_simply_ran_out_is_not_a_wall():
    """`max_steps_reached` after real work is exhaustion, not a door block."""
    exhausted = {
        "status": "completed",
        "stop_reason": "max_steps_reached",
        "steps": 26,
        "answer": "I could not find the figure.",
        "trace": [{"tool": "read_web_page", "success": True} for _ in range(26)],
    }

    assert orch._looks_walled(exhausted) is False


def test_no_answer_alone_is_not_a_wall():
    """The door-block evidence is still REQUIRED -- a run that found nothing on
    a perfectly readable page is a miss, not a wall, and routing it to an API
    would fire on every empty-handed run there is."""
    empty = {
        "status": "completed",
        "stop_reason": "no_answer_found",
        "steps": 3,
        "answer": "The page does not state the figure.",
        "trace": [{"tool": "read_web_page", "success": True}],
    }

    assert orch._looks_walled(empty) is False


@pytest.mark.parametrize("code", ["HTTP 403", "HTTP 429", "status 403", "status 429"])
def test_every_door_block_wording_counts(code: str) -> None:
    run = dict(OB01_RUN)
    run["answer"] = f"Navigation to https://sec.gov returned {code} -- an error page."

    assert orch._looks_walled(run) is True


def test_the_original_failed_with_zero_steps_case_still_holds():
    """The shape this guard was written for must keep working."""
    assert (
        orch._looks_walled(
            {
                "status": "failed",
                "steps": 0,
                "answer": "Navigation returned HTTP 403 -- this is an error page.",
            }
        )
        is True
    )
