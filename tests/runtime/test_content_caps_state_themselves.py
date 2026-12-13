"""READ-15 is a CLASS: every length cap on content that reaches the driver.

The sweep for `[:NNNN]` over `hydra_aci/` found two more cuts that hand a
driver a slice of a document while calling it the document:

  * `runtime/orchestrator.py` -- the post-navigation note REPLACES the step's
    `content` with `page_md[:2000]` under the words "The current page content
    is now", so a long page arrived as 2,000 chars presented as the whole page.
  * `sdk.py` -- `extract()` cuts page prose to 6,000 chars and pairs the cut
    with "If a field cannot be found, use null", so a value at character 8,000
    comes back as a confident `null`. That is a FABRICATED ABSENCE, which is
    indistinguishable from a field the page genuinely omits.

The other `[:NNNN]` hits are not this class and are deliberately not touched:
`challenges/detector.py` and `compliance.py` cap text for an internal
predicate, `fetch_ladder.py` sniffs a byte head, `llm_policy.py` caps a
json.dumps used as a dedupe key, and `target_resolver.py` bounds a search
result that is a snippet by contract.
"""
from __future__ import annotations

import inspect

import hydra_aci.runtime.orchestrator as orchestrator_mod
import hydra_aci.sdk as sdk_mod


def test_the_post_navigation_note_states_a_cut_instead_of_claiming_the_page():
    """The note is built inline in the orchestrator, so this asserts on the
    source of the one function that builds it -- there is no seam to call."""
    src = inspect.getsource(orchestrator_mod)
    assert "The current page content is now:" in src, (
        "the note this test guards was renamed -- re-point the test"
    )
    # The claim-the-whole-page wording must no longer be reachable for a page
    # that did not fit: it is now the else-branch of an explicit length test.
    assert "if len(page_md) > len(shown):" in src, (
        "the post-navigation note still hands the driver page_md[:2000] under "
        "the words 'the current page content', with no statement that the rest "
        "of the page exists"
    )
    assert "TRUNCATED: the first" in src


def test_extract_tells_the_model_a_missing_field_may_lie_past_the_cut():
    """Without this, `extract()` cannot distinguish 'absent from the page' from
    'absent from the 6,000 characters I was shown' -- and it is instructed to
    answer `null` for both."""
    src = inspect.getsource(sdk_mod)
    assert "If a field cannot be found, use null." in src, (
        "the extract() prompt this test guards was reworded -- re-point the test"
    )
    assert "A field you cannot" in src and "past this cut" in src, (
        "extract() still cuts prose to 6000 chars and asks for null on a miss, "
        "with nothing telling the model the miss may be an artefact of the cut"
    )
