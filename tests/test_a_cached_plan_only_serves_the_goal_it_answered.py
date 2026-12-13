"""A stored plan must not answer a question it was never asked.

MEASURED LIVE on `books.toscrape.com/catalogue/a-light-in-the-attic_1000/`, one
pinned archive, after seeding it with "What is the price of this book?":

    SEED   served=False  answer='£51.77'
    TITLE  served=True   status=replayed  answer=''

Asking for the TITLE was served the PRICE plan, and the caller got an empty
answer under a confident `status="replayed"`. The run never attempted the
question it was given.

WHY: `get_replay_plan` falls back to raw Jaccard token overlap
(`_token_overlap_similarity`) at `min_similarity=0.6` whenever
SentenceTransformer is absent -- and it IS absent here, measured. Jaccard counts
the imperative scaffolding and ignores the one token carrying the task:

    0.692 served  "What is the TITLE of this book? Reply with just the title."
    0.375 missed  "How much does this book COST? Reply with just the price."

The metric is ANTI-CORRELATED with task identity: a different question scores
HIGHER than the same question reworded.

⚠ THIS WAS MINE TO FIX. `60e945c` wired the replay consult into `sdk.run()`, so
this defect moved from the single-capability surface onto the agent path, where
it is reached by every repeat visit.

THE RULE: every distinctive term of the CURRENT goal must appear in the STORED
goal. If the caller asks for something the stored goal never mentioned, that
plan cannot answer it. Asymmetric containment, using `text_scoring.tokenize_goal`
(the named owner -- it already drops short tokens and GROUNDING_STOPWORDS).

⚠ A CONTAINMENT PREDICATE, DELIBERATELY, NOT A TUNED THRESHOLD. Three lexical
scoring heuristics have been measured WORSE in this repo. A threshold that
"mostly" separates these cases is the fourth; a rule that refuses whenever the
question contains something the plan never saw is not tunable and fails closed.

⚠ SCOPE STATED HONESTLY. This fixes the SAFETY half only. "How much does this
book cost?" is the same task and still will not replay -- recognising that needs
real embeddings, which the stdlib fallback cannot do. Paying full price for a
correct answer beats being served a fast wrong one, so the miss is the right
side to err on and is recorded rather than papered over.
"""

from __future__ import annotations

from hydra_aci.heads.head8_archive import KnowledgeArchive

SEED = "What is the price of this book? Reply with just the price."


def _may_serve(current: str, stored: str) -> bool:
    return KnowledgeArchive._goal_is_answerable_by(current, stored)


def test_a_different_question_is_refused_the_cached_plan() -> None:
    """THE DEFECT, measured live: served the price plan, answered nothing."""
    assert not _may_serve(
        "What is the title of this book? Reply with just the title.", SEED
    )


def test_other_different_questions_stay_refused() -> None:
    for other in (
        "Who is the author of this book? Reply with just the name.",
        "How many stars does this book have?",
        "What is the availability of this book?",
    ):
        assert not _may_serve(other, SEED), other


def test_the_same_question_still_serves() -> None:
    """THE BOUND THAT MATTERS MOST. The whole amortized path -- measured at 53%
    of a fresh run's wall -- depends on the identical and trimmed forms still
    hitting. Making replay safe by making it unreachable is not a fix."""
    assert _may_serve(SEED, SEED)
    assert _may_serve("What is the price of this book?", SEED)
    assert _may_serve("price of this book", SEED)


def test_a_goal_asking_for_more_than_the_plan_saw_is_refused() -> None:
    """Conservative on purpose: extra detail the stored goal never mentioned
    means the stored plan was not asked for it."""
    assert not _may_serve(
        "What is the price of this book in US dollars?", SEED
    )


def test_an_empty_or_missing_goal_is_refused() -> None:
    """Nothing distinctive to match on is not a match; fail closed."""
    assert not _may_serve("", SEED)
    assert not _may_serve(SEED, "")
    assert not _may_serve("the of a", SEED)


def test_case_and_punctuation_do_not_decide_it() -> None:
    assert _may_serve("WHAT IS THE PRICE OF THIS BOOK?", SEED)
