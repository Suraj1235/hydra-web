"""Grounding accepted an answer whose NAMED ENTITY was never retrieved.

MEASURED TWICE, on two different HEADs, by the board's own C23 verifier:

    board 25  named_in_answer=['eSoftech Inc.','ekhool','Bix Bytes Solutions AG']
              grounded_in_retrieved=[]
    board 26  named_in_answer=['Accenture in India']
              grounded_in_retrieved=[]

The board caught it both times. Hydra shipped it both times -- and silent
wrongness is the worst outcome available.

WHY IT PASSED, measured on the real shape before any code was written. The
non-numeric branch of `_answer_grounded_in_evidence` ended:

    return any(t in evidence for t in answer_tokens)

ANY. For the board-26 answer the tokens split like this:

    accenture      absent          <- the entire answer payload
    india          IN EVIDENCE
    leading        IN EVIDENCE
    services       IN EVIDENCE
    headquartered  IN EVIDENCE

so four ordinary words carried a fabricated company past the check. The guard
does refuse pure invention (an answer with NO overlap at all is rejected), which
is why this looked like it worked -- but a fabrication phrased in the page's own
vocabulary is the case that actually occurs, and it was invisible.

THE FIX IS SYMMETRY WITH THE RULE DIRECTLY ABOVE IT. The numeric branch already
requires EVERY distinctive number to appear in the retrieved evidence (or in the
goal, since a number the user supplied was not invented). Prose asked for ANY
token. A capitalised token is the one part of prose that does not paraphrase: if
the page says "Infosys" a correct answer says "Infosys", so requiring every
proper noun to be grounded costs almost nothing and closes the entity hole.

⚠ SCOPED TO CAPITALISED TOKENS, deliberately. Requiring EVERY prose token to be
grounded would reject every legitimate paraphrase -- the leniency of the existing
rule is load-bearing and is NOT weakened here: the any-token check still runs and
still decides ordinary prose. This adds one narrow veto on top of it.

⚠ THE FALLBACK IS WHAT MAKES IT SAFE. All four production call sites treat
ungrounded as "prefer what was actually read": two steer or demote, and the two
that discard fall back to the deterministic evidence-derived answer, which is
grounded by construction. A false positive costs the model's phrasing, never the
answer.
"""

from __future__ import annotations

from hydra_aci.runtime.orchestrator import _answer_grounded_in_evidence

GOAL = "Name three IT services companies headquartered in India"

#: A real retrieved listing that names NONE of the fabricated companies. The
#: vocabulary overlap with the fabricated answers is the entire point.
EVIDENCE = (
    "Top IT services companies in India. The Indian information technology "
    "sector includes software development and consulting services firms. "
    "Leading names include Tata Consultancy Services, Infosys and Wipro, "
    "headquartered in Mumbai, Bengaluru and Pune."
)


def _history(text: str = EVIDENCE) -> list[dict]:
    return [{"tool": "fetch", "status": "ok", "result": {"content": text}}]


def test_the_board_26_fabrication_is_not_grounded() -> None:
    """THE MEASURED CASE: 'Accenture' appears in no tool output, anywhere."""
    answer = "Accenture in India is a leading IT services company headquartered there."

    assert not _answer_grounded_in_evidence(answer, _history(), GOAL), (
        "the answer names a company that appears in NO retrieved evidence; four "
        "ordinary words it shares with the page must not ground it"
    )


def test_the_board_25_fabrication_is_not_grounded() -> None:
    """THE SECOND MEASURED CASE, three fabricated names at once."""
    answer = (
        "eSoftech Inc., ekhool and Bix Bytes Solutions AG are IT services "
        "companies headquartered in India."
    )

    assert not _answer_grounded_in_evidence(answer, _history(), GOAL)


def test_a_genuine_answer_still_grounds() -> None:
    """THE CONTROL, and the one that decides whether this is shippable.

    Every named entity here WAS retrieved. If this flips, the rule is rejecting
    correct answers and must be reverted -- that is the stated refutation.
    """
    answer = "Tata Consultancy Services, Infosys and Wipro are headquartered in India."

    assert _answer_grounded_in_evidence(answer, _history(), GOAL)


def test_a_sentence_opener_is_not_mistaken_for_an_entity() -> None:
    """The obvious way this fix breaks everything: prose starts with a capital.

    'However'/'Several'/'According' are capitalised and absent from the page, and
    treating them as fabricated entities would reject essentially every answer.
    """
    answer = (
        "However, several sources confirm Infosys is headquartered in India. "
        "According to the page, Wipro is as well."
    )

    assert _answer_grounded_in_evidence(answer, _history(), GOAL)


def test_an_entity_the_user_named_is_not_a_fabrication() -> None:
    """Same carve-out the numeric rule already makes, for the same reason.

    A name the USER put in the goal was not invented by the model, so an answer
    restating it is not fabricating -- even when the page never echoes it.
    """
    goal = "Does Accenture appear on this list of Indian IT companies?"
    answer = "Accenture is not named on the page; it lists Infosys and Wipro."

    assert _answer_grounded_in_evidence(answer, _history(), goal)


def test_an_all_lowercase_answer_is_unaffected() -> None:
    """The existing lenient any-token rule still owns ordinary prose."""
    answer = "the page lists several consulting firms based in india"

    assert _answer_grounded_in_evidence(answer, _history(), GOAL)


def test_a_short_or_yes_no_answer_is_still_not_checkable() -> None:
    """Unchanged: an answer with nothing checkable is not rejected."""
    assert _answer_grounded_in_evidence("Yes", _history(), GOAL)


def test_the_numeric_rule_is_untouched() -> None:
    """A number absent from evidence is still ungrounded, and one present is
    still grounded -- this unit must not disturb the branch above it."""
    ev = _history("The Indian IT sector employed 5,400,000 people in 2023.")

    assert not _answer_grounded_in_evidence("The sector employs 9,900,000.", ev, "")
    assert _answer_grounded_in_evidence("The sector employs 5,400,000.", ev, "")
