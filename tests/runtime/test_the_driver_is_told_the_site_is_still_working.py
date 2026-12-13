"""The run waited, learned the answer, and never told the driver.

`_settle_after_server_work` now actually fires (it could not before: the gate
read `tool_meta.get("name")`, which is None for every browser click). So its
verdict is finally real -- and it is written to
`result["post_action_evidence"]["settle"]`, which the driver never reads.

MEASURED on the exact production shape:

    result = {"success": True,
              "details": "Clicked 'Compress PDF'.",
              "post_action_evidence": {"settle": {"changed": False,
                                                  "settled": False,
                                                  "polls": 21,
                                                  "waited_s": 15.01}}}

    _snippet_text(result) -> "Clicked 'Compress PDF'."

The driver is told the click succeeded and NOTHING ELSE. It is not told that the
page never moved, or that fifteen seconds were spent establishing that. So it
does the only thing a driver can do with "success": it acts again. That is the
measured C26 cycle -- upload, compress, upload, compress -- at
`step_success_rate = 1.0`.

`_snippet_text` (`llm_policy.py:393-395`) reads the first non-empty of
content/text/extracted_data/markdown/data/answer/value/result/details.
`post_action_evidence` is not in that list and never has been. It appears only
when NO known key is present, via the whole-result JSON fallback -- and a real
click always has `details`, so in production it is invisible.

⚠ THIS IS THE SAME DEFECT THIS PROJECT HAS SHIPPED REPEATEDLY: evidence computed
and not delivered. It was already fixed once for downloads, by
`_state_download_outcome` (`action_executor.py:1249`), which appends its outcome
to `details` -- the channel that IS read. That is the named owner and the proven
pattern; this reuses it rather than inventing a second one.

⚠ AND THE SENTENCE MUST BE SHORT. `llm_policy` renders a step's guidance as
`err[:600]`, and this project has already shipped a refusal whose one actionable
line fell past that cut (`build_repeated_call_refusal` leads with the address for
exactly that reason).
"""

from __future__ import annotations

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.llm_policy import _snippet_text


def _settled(**over) -> dict:
    base = {"changed": True, "settled": True, "polls": 3, "waited_s": 1.79}
    base.update(over)
    return base


def test_a_finished_wait_reaches_the_driver() -> None:
    """THE DEFECT: the verdict existed and the driver could not see it."""
    result = {"success": True, "details": "Clicked 'Compress PDF'."}

    ActionExecutor._state_settle_outcome(result, _settled())

    seen = _snippet_text(result)
    assert "Clicked 'Compress PDF'." in seen, seen
    assert "finish" in seen.lower() or "settled" in seen.lower(), seen


def test_an_unfinished_wait_says_so_and_says_how_long() -> None:
    """THE CASE THAT CAUSED THE CYCLE: 15 seconds spent proving the page never
    moved, and the driver told only 'success'."""
    result = {"success": True, "details": "Clicked 'Compress PDF'."}

    ActionExecutor._state_settle_outcome(
        result, _settled(changed=False, settled=False, waited_s=15.01)
    )

    seen = _snippet_text(result)
    assert "15" in seen, seen
    assert "not" in seen.lower(), seen


def test_the_pages_own_reply_is_never_lost() -> None:
    """THE BOUND: `details` already carries what the page said, and that is the
    other half of what the driver needs. Append, exactly as
    `_state_download_outcome` does -- never replace."""
    result = {"success": True, "details": "Clicked 'Compress PDF'."}

    ActionExecutor._state_settle_outcome(result, _settled())

    assert result["details"].startswith("Clicked 'Compress PDF'.")


def test_an_action_that_never_waited_is_untouched() -> None:
    """THE BOUND THAT MATTERS MOST -- 31 of 34 click steps measured across a full
    board start no server work and must be byte-identical."""
    result = {"success": True, "details": "Clicked 'More information'."}
    before = dict(result)

    ActionExecutor._state_settle_outcome(result, None)

    assert result == before


def test_the_sentence_fits_the_guidance_render_cap() -> None:
    """`llm_policy` renders a step's guidance as `err[:600]`. A sentence that
    falls past that cut is one the driver never reads -- already paid for once."""
    result: dict = {}
    ActionExecutor._state_settle_outcome(
        result, _settled(changed=False, settled=False, waited_s=15.01)
    )

    assert len(result["details"]) <= 300, len(result["details"])


def test_a_malformed_settle_block_is_ignored_rather_than_fatal() -> None:
    """Evidence is data; a shape this cannot read must not take down the step."""
    for bad in ({}, {"waited_s": "soon"}, "settled", 17):
        result = {"success": True, "details": "Clicked."}
        ActionExecutor._state_settle_outcome(result, bad)
        assert result["details"].startswith("Clicked.")
