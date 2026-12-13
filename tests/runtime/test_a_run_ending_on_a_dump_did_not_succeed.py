"""A run handed back page text and called itself verified_success.

MEASURED LIVE on a counting goal ("how many top-level domains are in the DNS
root zone?"):

    status=completed  stop_reason=verified_success  steps=17
    answer: "Root Zone Management
             \tThe Domain Name System (DNS) root zone is the highest-level of
             the naming hierarchy, principally composed of delegations of
             top-level domains (such as .edu or .in). In managing the ..."

No number anywhere. The page's own prose, returned as the answer, under a
success verdict.

`_guard_run_answer` is the choke point every finished result passes through,
and it carries the half of the `_finalize_answer(...) or keep` pattern that
c181530 fixed at the other call site:

    tidied = _finalize_answer(result.get("answer"), goal)
    if tidied: result["answer"] = tidied
    # else keep it -- INCLUDING a dump nothing could compress

WHY THIS IS SAFE TO CHANGE, proven rather than sampled -- it runs on EVERY
result, so "probably fine" was not good enough:

  * OB: all 12 checkers gate on `terse(a, N)`, `0 < len(strip) <= N`, max
    N = 900; `_is_dump_answer` fires above 900 or on 3+ markdown links; and
    `_MARKDOWN_LINK_RE` requires `](http...)`, exactly what the suite's own
    `is_a_page_dump` counts, so its matches are a SUBSET. A passing answer can
    therefore never be a dump.
  * board: a needle greped out of a raw dump already scores `dump_grep`, and
    `genuine_pass` requires `answered`, so no genuine pass can be a dump either.

AND WHY BLANKING ALONE WOULD BE WRONG: the measured run claimed success WITH
the dump. Remove the text and it claims success with NOTHING -- worse, not
better. So the verdict is corrected too, exactly as
`_run_result_from_api_fallback` already does ("a rescue must not report the
verdict of the run it was rescuing"). Only the CLAIM changes: `status` and
`success` mean "the run executed", and callers branch on them.
"""
from __future__ import annotations

import importlib

orch = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = "How many top-level domains are currently in the DNS root zone?"

#: The live answer, padded past `_STATED_ANSWER_MAX_CHARS` as the real one was,
#: with no figure anywhere -- nothing for the compressor to retain.
ROOT_ZONE_DUMP = (
    "Root Zone Management\n\tThe Domain Name System (DNS) root zone is the "
    "highest-level of the naming hierarchy, principally composed of delegations "
    "of top-level domains (such as .edu or .in). In managing the root zone, "
    "IANA is responsible for processing change requests and maintaining the "
    "published files. "
) + ("Delegation records are administered under policies set by the community. " * 12)


def _result(answer: str, stop_reason: str = "verified_success") -> dict:
    return {
        "status": "completed",
        "success": True,
        "stop_reason": stop_reason,
        "steps": 17,
        "answer": answer,
        "results": [{"tool": "read_web_page", "answer": answer, "success": True}],
    }


def test_the_fixture_really_is_an_uncompressible_dump():
    """Pins the premise: if the compressor could rescue this text, the guard
    would already handle it and there would be no defect to fix."""
    assert orch._is_dump_answer(ROOT_ZONE_DUMP) is True
    assert orch._finalize_answer(ROOT_ZONE_DUMP, GOAL) is None


def test_page_text_is_not_kept_as_the_answer():
    """THE DEFECT."""
    result = orch._guard_run_answer(_result(ROOT_ZONE_DUMP), GOAL)

    assert str(result["answer"]).strip() == ""


def test_a_run_that_ended_on_a_dump_stops_claiming_success():
    """Blanking alone would leave `verified_success` over an empty answer --
    a success claim with nothing behind it, which is worse than the dump."""
    result = orch._guard_run_answer(_result(ROOT_ZONE_DUMP), GOAL)

    assert result["stop_reason"] == "no_answer_found"


def test_only_the_claim_is_corrected():
    """`status`/`success` mean "the run executed" and callers branch on them;
    overloading them to describe the ANSWER would conflate two questions -- the
    same line `_run_result_from_api_fallback` already draws."""
    result = orch._guard_run_answer(_result(ROOT_ZONE_DUMP), GOAL)

    assert result["status"] == "completed"
    assert result["success"] is True


def test_the_recorded_step_answer_is_cleared_too():
    """`run_contract._extract_answer` reads `results[-1]["answer"]`, so leaving
    the dump there would hand it straight back through another door."""
    result = orch._guard_run_answer(_result(ROOT_ZONE_DUMP), GOAL)

    assert str(result["results"][-1]["answer"]).strip() == ""


def test_a_compressible_dump_still_yields_its_values():
    """Unchanged behaviour, and the reason the compressor runs first: a page
    carrying the sought values is reduced to them, never blanked."""
    page = "\n".join(
        ["Root zone statistics as published by IANA:", "Delegated top-level domains: 1438"]
        + [f"Commentary line {i} about delegation policy and process." for i in range(400)]
    )

    result = orch._guard_run_answer(_result(page), GOAL)

    assert "1438" in str(result["answer"])
    assert result["stop_reason"] == "verified_success", "a real answer keeps its verdict"


def test_a_stated_answer_is_left_entirely_alone():
    result = orch._guard_run_answer(
        _result("There are 1,438 top-level domains in the root zone."), GOAL
    )

    assert result["answer"] == "There are 1,438 top-level domains in the root zone."
    assert result["stop_reason"] == "verified_success"


def test_an_already_failing_run_keeps_its_own_reason():
    """The correction must not overwrite a more specific terminal a run already
    reported -- a wall or an exhausted budget says more than "no answer"."""
    result = orch._guard_run_answer(
        _result(ROOT_ZONE_DUMP, stop_reason="corrective_turn_budget_exhausted"), GOAL
    )

    assert result["stop_reason"] == "corrective_turn_budget_exhausted"
    assert str(result["answer"]).strip() == ""
