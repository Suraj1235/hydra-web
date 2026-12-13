"""A click that changes the page reports what the page now says.

COUNCIL RULING (1 fable + 2 opus, 2026-08-15), the SECOND of two seams. The
first shipped at `dc08122`: a run now observes the page its action produced
before reporting done. That makes the RUN's evidence honest. This makes the
DRIVER's answer honest, which is a different thing and matters for the
non-navigating shape.

MEASURED, board class C17c (mojeek preferences): the driver clicks Save, the page
answers in place, and the driver is handed `"Clicked 'Save'"` -- six words that
say nothing about whether the save was accepted. It then reports completion
having never learned the outcome.

THE DATA IS ALREADY MEASURED AND THEN DISCARDED. Verified:

  * `_VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS` (action_executor.py:379) already
    contains click, type, id_click, select_option, press_key, hover, drag --
    so a before/after visible-text snapshot IS taken around every click.
  * `_attach_visible_text_change_evidence` (:1853) keeps only the two HASHES and
    the lengths. The words are thrown away.
  * `_changed_text_segment` (:1326) -- which trims the common head and tail to
    yield exactly the banner a page inserts in reply -- is called from ONE place:
    `_attach_submit_effect_verdict`, reached only when `result["submitted"] is
    True` (:1901), i.e. for `submit_form` alone.

So Hydra pays for the observation on every click and hides the answer from the
only consumer that needed it. `_snippet_text` (llm_policy.py) renders `details`;
it does not render `post_action_evidence`.

DELIBERATELY NOT TAKEN: the third outcome of `_attach_submit_effect_verdict` --
flipping success to FAILURE when nothing moved at all. That is right for a
submit, whose whole purpose is to change something. It is wrong for a click: a
click that dismisses an already-dismissed banner, or selects an already-active
tab, legitimately changes no visible text, and failing it would break flows that
work today. Evidence is additive; the verdict is not. If the flip is ever wanted
for clicks it needs its own measurement and its own unit.
"""

from __future__ import annotations

from hydra_aci.action_executor import ActionExecutor


def _snap(text: str) -> dict:
    return {"text": text, "hash": str(abs(hash(text)))[:12], "length": len(text)}


BEFORE = "Preferences Appearance Search Results Save Reset"
AFTER = "Preferences Appearance Search Results Your preferences have been saved. Save Reset"


class TestTheClickCarriesThePagesAnswer:
    def test_the_page_words_reach_details(self) -> None:
        result = {"success": True, "details": "Clicked 'Save'"}
        ActionExecutor._attach_action_effect_evidence(
            result, "click", _snap(BEFORE), _snap(AFTER)
        )
        assert "saved" in str(result["details"]).lower(), (
            "the driver is still handed only \"Clicked 'Save'\" and cannot tell "
            "whether the save was accepted"
        )

    def test_the_original_detail_is_kept(self) -> None:
        result = {"success": True, "details": "Clicked 'Save'"}
        ActionExecutor._attach_action_effect_evidence(
            result, "click", _snap(BEFORE), _snap(AFTER)
        )
        assert "Clicked 'Save'" in str(result["details"])

    def test_the_segment_is_also_kept_as_structured_evidence(self) -> None:
        result = {"success": True, "details": "Clicked 'Save'"}
        ActionExecutor._attach_action_effect_evidence(
            result, "click", _snap(BEFORE), _snap(AFTER)
        )
        evidence = result.get("post_action_evidence") or {}
        assert "saved" in str(evidence.get("page_says_after_action") or "").lower()

    def test_it_covers_every_actuator_not_just_click(self) -> None:
        for action in ("click", "id_click", "select_option", "press_key", "type"):
            result = {"success": True, "details": f"did {action}"}
            ActionExecutor._attach_action_effect_evidence(
                result, action, _snap(BEFORE), _snap(AFTER)
            )
            assert "saved" in str(result["details"]).lower(), action


class TestItStaysAdditive:
    """Evidence only. It must never turn a passing action into a failure."""

    def test_an_unchanged_page_is_not_a_failure(self) -> None:
        result = {"success": True, "details": "Clicked 'Dismiss'"}
        ActionExecutor._attach_action_effect_evidence(
            result, "click", _snap(BEFORE), _snap(BEFORE)
        )
        assert result["success"] is True
        assert result["details"] == "Clicked 'Dismiss'"

    def test_a_missing_snapshot_says_nothing(self) -> None:
        # Silence is not evidence: a page that could not be snapshotted must not
        # produce an invented verdict.
        result = {"success": True, "details": "Clicked 'Save'"}
        ActionExecutor._attach_action_effect_evidence(result, "click", None, None)
        assert result["details"] == "Clicked 'Save'"

    def test_a_failed_action_is_left_alone(self) -> None:
        result = {"success": False, "error": "boom"}
        ActionExecutor._attach_action_effect_evidence(
            result, "click", _snap(BEFORE), _snap(AFTER)
        )
        assert result["success"] is False

    def test_submit_form_is_left_to_its_own_verdict(self) -> None:
        # submit_form keeps `_attach_submit_effect_verdict`, which additionally
        # flips success to failure when nothing moved. Running both would append
        # the same segment twice.
        result = {"success": True, "details": "Filled 2 field(s) and submitted."}
        ActionExecutor._attach_action_effect_evidence(
            result, "submit_form", _snap(BEFORE), _snap(AFTER)
        )
        assert result["details"] == "Filled 2 field(s) and submitted."


class TestTheSubmitVerdictIsUntouched:
    def test_submit_still_flips_on_a_dead_page(self) -> None:
        result = {
            "success": True,
            "submitted": True,
            "details": "submitted",
            "post_action_evidence": {"url_changed": False, "visible_text_changed": False},
        }
        ActionExecutor._attach_submit_effect_verdict(result, _snap(BEFORE), _snap(BEFORE))
        assert result["success"] is False
