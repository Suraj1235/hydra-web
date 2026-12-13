"""An upload waited the full deadline and could never report success.

`set_input_files` IS in `_SERVER_WORK_ACTIONS`, so every upload runs
`_settle_after_server_work`. But it was NOT in
`_VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS` (`action_executor.py:526`), so
`before_text` was None (`:2580`), so `baseline` was None (`:2114`), so:

    if baseline is not None and current != baseline:   # :2119
        evidence["changed"] = True

`changed` could never be set, therefore `settled` could never be set, therefore
the loop always ran to the budget. MEASURED by execution:

    upload TODAY (before_text=None) -> changed=False settled=False polls=9 waited_s=2.0
    WITH a baseline                 -> changed=True  settled=True  polls=2 waited_s=0.25

At the production deadline (`_SETTLE_DEADLINE_SECONDS = 15.0`) that is a flat
15s per upload, spent to learn nothing. C26's failing runs uploaded two and three
times -- 30-45s of a 400s run, waiting in a way that could not succeed.

⚠ THE IDENTICAL DEFECT WAS ALREADY FOUND AND FIXED FOR `submit_form`, and the
comment recording it sits three lines above the omission (`:534-540`): "It also
starved `_settle_after_server_work` of its baseline, so every submit polled to
the full 15s deadline and still reported `changed: false`." Uploads were simply
left out of the same set.

⚠ BLAST RADIUS, STATED BECAUSE THIS SET IS SHARED VOCABULARY. Membership does two
things, not one:
  1. it gives the settle its baseline (the timing fix), and
  2. it makes `_attach_visible_text_change_evidence` (`:2151`) run, which stamps
     `visible_text_changed` -- and `verifier.py:190/376/403` treats that as
     DETERMINISTIC EVIDENCE.
So an upload that visibly changed the page now carries verified evidence. That is
the readback an upload should always have had, and it is the same argument
already accepted for `submit_form` -- but it is a semantic change, not just a
faster one, and it is asserted below rather than left implicit.
"""

from __future__ import annotations

import pytest

from hydra_aci.action_executor import (
    _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS,
    ActionExecutor,
)


class _Page:
    """A page whose visible text differs from the pre-action snapshot."""

    def __init__(self, text: str = "Uploaded: report.pdf  [Compress PDF]") -> None:
        self._text = text

    async def evaluate(self, *_a, **_k) -> str:
        return self._text


def test_an_upload_is_a_visible_text_change_action() -> None:
    """THE DEFECT: it starts server work but was denied the baseline that lets
    the wait ever finish."""
    assert "set_input_files" in _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS


def test_the_actions_that_already_had_it_keep_it() -> None:
    """THE BOUND: this is additive. `submit_form` earned its place by the same
    argument and must not be disturbed."""
    for action in ("click", "type", "id_click", "select_option", "submit_form"):
        assert action in _VISIBLE_TEXT_CHANGE_EVIDENCE_ACTIONS, action


@pytest.mark.asyncio
async def test_an_upload_that_changed_the_page_settles_early() -> None:
    """THE EFFECT, measured against the real settle rather than the set."""
    ex = ActionExecutor(sdk=None)
    before = ex._text_snapshot("Drop your PDF here")

    evidence = await ex._settle_after_server_work(
        _Page(), before, deadline=2.0, interval=0.25
    )

    assert evidence["changed"] is True
    assert evidence["settled"] is True
    assert evidence["waited_s"] < 2.0, evidence


@pytest.mark.asyncio
async def test_an_upload_on_an_unchanging_page_still_stops() -> None:
    """THE BOUND THAT MATTERS MOST -- unattended means bounded. A page that never
    moves must end at the deadline, not hang, and must say honestly that it never
    changed rather than claim it settled."""
    ex = ActionExecutor(sdk=None)
    same = "Drop your PDF here"

    evidence = await ex._settle_after_server_work(
        _Page(same), ex._text_snapshot(same), deadline=1.0, interval=0.25
    )

    assert evidence["changed"] is False
    assert evidence["settled"] is False
    assert evidence["waited_s"] <= 2.0, evidence


def test_an_upload_that_changed_the_page_carries_that_evidence() -> None:
    """⚠ THE SEMANTIC HALF OF THE BLAST RADIUS, asserted deliberately.
    `visible_text_changed` is deterministic evidence to `TraceVerifier`
    (verifier.py:403), so an upload can now contribute it. Asserted so the
    consequence is a decision on the record, not a side effect nobody noticed."""
    result: dict = {}
    ActionExecutor._attach_visible_text_change_evidence(
        result,
        {"hash": "BEFORE"},
        {"hash": "AFTER"},
    )

    assert result["post_action_evidence"]["visible_text_changed"] is True


def test_an_upload_that_changed_nothing_claims_no_evidence() -> None:
    """The other direction: identical hashes must stamp nothing at all, or every
    upload would look like proof of itself."""
    result: dict = {}
    ActionExecutor._attach_visible_text_change_evidence(
        result, {"hash": "SAME"}, {"hash": "SAME"}
    )

    assert "post_action_evidence" not in result
