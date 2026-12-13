"""A two-letter subject is still a subject.

MEASURED by a fresh-context acceptance run of "the latest stable versions of
Python, Node.js and Go":

    entities: ('are', 'each', 'from.', 'latest', 'node.js', 'now', 'one',
               'own', 'project', 'python', 'read', 'right', 'site', 'stable',
               'tell', 'versions', 'website')

`python` and `node.js` are there. **`go` is not.** `_TOKEN_RE` is
`[a-z0-9][a-z0-9._-]{2,}` -- three characters minimum -- so a two-letter name is
invisible to the entity extractor. Discovery never searches for it, no
destination is ever resolved for it, no sub-run runs, and the merged answer can
only say the source was never read.

This is the same class as the substring bugs already fixed today (`compare` not
matching `comparison`, `order` inside `author order`, `version` inside
`conversion`): a lexical rule silently dropping signal the rest of the system
then cannot recover.

The floor exists for a good reason -- it keeps `of`, `in`, `to`, `is` out of the
entity set, and those tokens would poison `_fit_score`, which divides by
`len(entities)`. So the fix is NOT to lower it globally. A short token counts
only when the goal itself marks it as a name: capitalised in the ORIGINAL text
while not sentence-initial. "Go" in "versions of Python, Node.js and Go"
qualifies; "go" in "go to the pricing page" does not.
"""
from __future__ import annotations

import pytest

from hydra_aci.runtime.target_resolver import parse_goal


R01 = (
    "what are the latest stable versions of Python, Node.js and Go right now? "
    "Get each one from that project's own website and tell me which site you "
    "read each from."
)


def test_the_two_letter_subject_is_an_entity():
    assert "go" in parse_goal(R01).entities, (
        "'Go' is named as one of three subjects and is invisible to discovery, "
        "so no destination is ever resolved for it"
    )


def test_the_other_subjects_are_unaffected():
    entities = parse_goal(R01).entities
    assert "python" in entities and "node.js" in entities


@pytest.mark.parametrize(
    "goal,name",
    [
        ("compare R and Julia for statistics", "r"),
        ("what is the latest release of Vue and Go", "go"),
        ("is C faster than Rust here", "c"),
    ],
)
def test_other_short_proper_names_are_kept(goal, name):
    assert name in parse_goal(goal).entities


@pytest.mark.parametrize(
    "goal,noise",
    [
        ("go to the pricing page and read it", "go"),          # lowercase verb
        ("find the cost of the annual plan", "of"),            # stopword
        ("is it in stock at the moment", "in"),
        ("Go to the checkout page", "go"),                     # sentence-initial
    ],
)
def test_ordinary_short_words_stay_out(goal, noise):
    """The floor exists to keep these out -- `_fit_score` divides by the entity
    count, so admitting them dilutes every real match."""
    assert noise not in parse_goal(goal).entities


def test_a_lowercase_goal_is_unchanged():
    """No capitalisation signal available -- behave exactly as before."""
    assert "go" not in parse_goal(
        "what are the latest versions of python, node.js and go"
    ).entities
