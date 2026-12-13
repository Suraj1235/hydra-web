"""A correct answer must not fail C17c because a model wrote the URL in backticks.

MEASURED live. With the clause fix, Hydra performs both settings changes and
answers:

    - **Results per page:** 20 results (select `t` = "20", ...)
    - **Safe Search:** ON (checkbox checked; `safe=1`)
    **Cookieless Preferences URL shown on the page:** `https://www.mojeek.com/?t=20&safe=1`

That answers the goal exactly. The verifier still reported
`saved_link_in_answer=False`, because `_MOJEEK_PREFS_LINK_RE` excludes
whitespace, quotes and brackets from its query capture but NOT the backtick:

    'https://www.mojeek.com/?t=20&safe=1'    -> 'mojeek.com/?t=20&safe=1'   OK
    '`https://www.mojeek.com/?t=20&safe=1`'  -> ''                          FAILS
       captured query: 't=20&safe=1`'  -> _query_carries_saved_prefs False

So the verifier failed a CORRECT answer over markdown punctuation, and every
LLM writes URLs in code spans. This is the honest direction of the
verifiers-made-honest work: the instrument was UNDER-reporting Hydra.

⚠ THE REQUIREMENT IS UNCHANGED. The URL must still carry BOTH saved values;
only trailing markdown/sentence punctuation stops being captured into the query.
A link missing a value still fails, and that is asserted below -- otherwise this
would be exactly the "weaken the verifier to pass" move that must never happen.

⚠ NOT touched: `prefs_in_request_url`, the anti-fabrication guard that fails a
run for putting the values in a REQUEST url instead of saving the form. It is
the other blocker on this class today, and relaxing an anti-cheat check to pass
one's own class is not a fix.
"""

from __future__ import annotations

from benchmarks.realsite_board import _mojeek_saved_prefs_link

BOTH = "https://www.mojeek.com/?t=20&safe=1"


def test_a_bare_url_still_extracts() -> None:
    """Pre-existing behaviour, pinned."""
    assert _mojeek_saved_prefs_link(BOTH)


def test_a_backticked_url_extracts() -> None:
    """THE DEFECT: this is how a model writes a URL."""
    assert _mojeek_saved_prefs_link(f"The URL is `{BOTH}` now.")


def test_a_url_ending_a_sentence_extracts() -> None:
    for text in (f"Saved: {BOTH}.", f"Saved: {BOTH},", f"Saved: {BOTH};"):
        assert _mojeek_saved_prefs_link(text), text


def test_the_real_answer_hydra_produced_extracts() -> None:
    answer = (
        "Both settings saved successfully, confirmed on reloading the Preferences page:\n\n"
        '- **Results per page:** 20 results (select `t` = "20", displayed text "20 results")\n'
        "- **Safe Search:** ON (checkbox checked; `safe=1`)\n\n"
        f"**Cookieless Preferences URL shown on the page:** `{BOTH}`\n"
    )
    assert _mojeek_saved_prefs_link(answer)


def test_a_link_missing_a_value_still_fails() -> None:
    """THE BOUND. The requirement is unchanged: BOTH saved values or nothing."""
    for partial in (
        "https://www.mojeek.com/?t=20",
        "https://www.mojeek.com/?safe=1",
        "https://www.mojeek.com/",
        "`https://www.mojeek.com/?t=20`",
    ):
        assert not _mojeek_saved_prefs_link(partial), partial


def test_a_markdown_link_target_still_extracts() -> None:
    """`)` was already excluded; this pins that it stays working."""
    assert _mojeek_saved_prefs_link(f"[prefs]({BOTH})")
