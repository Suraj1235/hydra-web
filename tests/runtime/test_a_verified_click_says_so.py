"""FORM-C17a (second half): a click Hydra VERIFIED must say so where the driver reads.

The first half of this fix arms ``checked_equals`` on a radio whose tree
declared no prior state, so a click that changes nothing now fails loudly
instead of returning a bare success. That stops the silent wrongness. It does
not, on its own, stop the step burn -- because a click that PASSED its
postcondition still hands the driver the same six words it always did::

    {"success": True, "details": "Clicked 'No'"}

Hydra read the control back, off its own postcondition, and threw the reading
away. The evidence went to ``post_action_evidence``, and
``llm_policy._snippet_text`` renders ``content``/``text``/``extracted_data``/
``markdown``/``data``/``answer``/``value``/``result``/``details`` -- not
``post_action_evidence``. So the one field the driver actually reads said
nothing about the state, and the operator doctrine ("read back every requested
value before finishing and repair any value that changed") left it no choice
but to spend a whole ``evaluate_js`` round trip re-reading what Hydra had
already measured. MEASURED on C17a: 3 of the 10 steps of a PASSING run were
readback-only, and the failing run spent 6.

A driver round trip is ~85% of wall (see the latency note in llm_policy), so
this is the cheap half of the fix: same evidence, same honesty, one field over.

WHAT IS NOT CLAIMED. Only a check that genuinely resolved its element is
reported. An INDETERMINATE check -- the verification selector did not resolve --
already preserves the action's success and must stay silent here, because
"verified" over an element nobody found is exactly the confident wrongness this
file exists to prevent.
"""
from __future__ import annotations

from typing import Any, Optional
from unittest.mock import MagicMock

import pytest

from hydra_aci.action_executor import ActionExecutor


def _executor() -> ActionExecutor:
    sdk = MagicMock()
    sdk.config = MagicMock()
    return ActionExecutor(sdk)


def _postconditions(status: str, checks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"status": status, "checks": checks}


def _details_after(
    result: dict[str, Any], postconditions: Optional[dict[str, Any]]
) -> str:
    ActionExecutor._attach_postcondition_evidence(result, postconditions)
    return str(result.get("details") or "")


def test_a_verified_radio_click_reports_the_state_it_measured() -> None:
    result = {"success": True, "details": "Clicked 'No'"}
    details = _details_after(
        result,
        _postconditions(
            "passed",
            [{"type": "checked_equals", "passed": True, "expected": True,
              "actual": True, "element_found": True}],
        ),
    )
    assert "Clicked 'No'" in details, "the original detail must survive"
    lowered = details.lower()
    assert "checked" in lowered, (
        "the driver reads `details`; a click whose checked state Hydra already "
        f"measured must not make it spend a step re-reading. details={details!r}"
    )
    # The raw evidence is still attached -- this adds a rendering, not a replacement.
    assert result["post_action_evidence"]["postconditions"]["status"] == "passed"


def test_an_unchecked_verdict_is_reported_as_unchecked() -> None:
    """A checkbox click that correctly UNCHECKED a box says unchecked, not checked."""
    result = {"success": True, "details": "Clicked 'Email me the results'"}
    details = _details_after(
        result,
        _postconditions(
            "passed",
            [{"type": "checked_equals", "passed": True, "expected": False,
              "actual": False, "element_found": True}],
        ),
    )
    lowered = details.lower()
    assert "not checked" in lowered or "unchecked" in lowered, details
    assert "now checked" not in lowered, details


def test_an_indeterminate_check_claims_nothing() -> None:
    """The verification selector did not resolve -- so nothing was measured."""
    result = {"success": True, "details": "Clicked 'No'"}
    details = _details_after(
        result,
        _postconditions(
            "passed",
            [{"type": "checked_equals", "passed": False, "expected": True,
              "element_found": False, "indeterminate": True}],
        ),
    )
    assert details == "Clicked 'No'", (
        "an element nobody found must never be reported as verified -- "
        f"details={details!r}"
    )


def test_a_failed_postcondition_is_not_dressed_up_as_verified() -> None:
    result = {"success": True, "details": "Clicked 'No'"}
    details = _details_after(
        result,
        _postconditions(
            "failed",
            [{"type": "checked_equals", "passed": False, "expected": True,
              "actual": False, "element_found": True}],
        ),
    )
    assert "verified" not in details.lower(), details


def test_an_expanded_verdict_is_reported_too() -> None:
    result = {"success": True, "details": "Clicked 'More filters'"}
    details = _details_after(
        result,
        _postconditions(
            "passed",
            [{"type": "expanded_equals", "passed": True, "expected": True,
              "actual": True, "element_found": True}],
        ),
    )
    assert "expanded" in details.lower(), details


def test_unrelated_check_types_add_nothing() -> None:
    """Only the state checks a driver would otherwise re-read are rendered."""
    result = {"success": True, "details": "Clicked 'Docs'"}
    details = _details_after(
        result,
        _postconditions(
            "passed",
            [{"type": "url_hash_equals", "passed": True}],
        ),
    )
    assert details == "Clicked 'Docs'", details


def test_no_postconditions_is_untouched() -> None:
    result = {"success": True, "details": "Clicked 'Docs'"}
    assert _details_after(result, None) == "Clicked 'Docs'"
    assert "post_action_evidence" not in result


def test_a_result_with_no_details_gains_the_verdict_anyway() -> None:
    """`details` is the field the driver reads -- an absent one still gets it."""
    result: dict[str, Any] = {"success": True}
    details = _details_after(
        result,
        _postconditions(
            "passed",
            [{"type": "checked_equals", "passed": True, "expected": True,
              "actual": True, "element_found": True}],
        ),
    )
    assert "checked" in details.lower(), details


@pytest.mark.asyncio
async def test_the_verdict_survives_the_snippet_the_driver_actually_sees() -> None:
    """End to end on the PROMPT plane, not just the envelope.

    A verdict the driver cannot read is not a verdict -- the same lesson READ-15
    paid for when its truncation warning sat in a field `_snippet_text` never
    renders. So assert through the real renderer.
    """
    from hydra_aci import llm_policy

    result = {"success": True, "details": "Clicked 'No'"}
    ActionExecutor._attach_postcondition_evidence(
        result,
        _postconditions(
            "passed",
            [{"type": "checked_equals", "passed": True, "expected": True,
              "actual": True, "element_found": True}],
        ),
    )
    rendered = llm_policy._snippet_text(result)
    assert "checked" in rendered.lower(), (
        f"the driver's rendered view must carry the measured state: {rendered!r}"
    )
