"""A goal that names its dimension as a NOUN named no value kind at all.

MEASURED at e710593 by probing `goal_value_types` on 29 ordinary web questions
whose answer IS a typed value. 16 of them returned `[]`, and the single largest
class was the dimension named as a noun:

    NONE  expected=quantity  got=[]  What is the height of Mount Everest?
    NONE  expected=quantity  got=[]  What is the length of the Nile river?
    NONE  expected=quantity  got=[]  What is the weight of an adult blue whale?
    NONE  expected=quantity  got=[]  What is the distance from the Earth to the Moon?
    NONE  expected=quantity  got=[]  What is the speed of light in a vacuum?
    NONE  expected=quantity  got=[]  What is the depth of the Mariana Trench?
    NONE  expected=quantity  got=[]  What is the width of a standard shipping container?
    NONE  expected=quantity  got=[]  What is the size of the Sun?
    OK    expected=quantity  got=['quantity']  How tall is the Burj Khalifa?
    OK    expected=quantity  got=['quantity']  How long is the Golden Gate Bridge?
    OK    expected=quantity  got=['quantity']  How far is Mars from Earth?

`_TYPE_KEYWORDS["quantity"]` knew the ADJECTIVE form of the question
(`how (?:long|far|big|heavy|fast|tall|deep|wide)`) and every one of those eight
adjectives has a noun twin -- length, distance, size, weight, speed, height,
depth, width -- and not one twin was listed. So the SAME question asked in the
other half of English named no kind.

WHAT AN EMPTY KIND LIST COSTS, in the ranker that item 33.5 is about: both
kind-aware terms are gated on this function and return a flat 0.0 for EVERY
candidate when it is empty --

    target_resolver._data_kind_fit    250_000 weight, `if not kinds: return 0.0`
    target_resolver._primary_source_fit 100_000 weight, `if not goal_value_types(...)`

-- so 350_000 of the ranking signal, more than a full trust level (100_000),
switches off silently and the destination is chosen on title words alone. That
is precisely the band where a page ABOUT the measurement outranks the page that
carries it. This module's own typed retention goes quiet for the same reason
(`retain_value_lines` iterates `goal_value_types`), so a measurement line is not
kept in the driver's render window either.

The fix is generated from the adjective list that already exists, in the same
place, so the two halves of the question cannot drift apart again.

MEASURED A/B through the real `target_resolver._rank`, same candidate sets:

    "What is the height of Mount Everest?"
      BEFORE  426050.00 fit=0.400 kind=0.00 primary=+0  Mount Everest - Wikipedia
              426050.00 fit=0.400 kind=0.00 primary=+0  A Beginner's Guide to Mount Everest
              426050.00 fit=0.400 kind=0.00 primary=+0  Everest - Elevation Statistics and Measurements
              ^ a THREE-WAY EXACT TIE, ordered by the candidate_id tie-break
      AFTER   676050.00 fit=0.400 kind=1.00 primary=+0  Everest - Elevation Statistics and Measurements
              426050.00 fit=0.400 kind=0.00 primary=+0  Mount Everest - Wikipedia
              326050.00 fit=0.400 kind=0.00 primary=-1  A Beginner's Guide to Mount Everest

    "What is the weight of a Boeing 747 at takeoff?"
      BEFORE  526050.00 fit=0.500 kind=0.00 primary=+0  The Boeing 747 Explained: Everything You Need To Know
              379383.33 fit=0.333 kind=0.00 primary=+0  747 Airplane Specifications - Boeing
      AFTER   629383.33 fit=0.333 kind=1.00 primary=+0  747 Airplane Specifications - Boeing
              426050.00 fit=0.500 kind=0.00 primary=-1  The Boeing 747 Explained: Everything You Need To Know

The second is the OB10 inversion on a fresh case: the page ABOUT the number won
on title words, and the manufacturer's own specification sheet -- which HOLDS it
-- came second. Across the 29-goal probe: named the right kind 13 -> 21, named
no kind at all 16 -> 8, and NOTHING moved from a right kind to a wrong one.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit

import pytest

from hydra_aci.text_scoring import goal_value_types

# Every adjective already in `_TYPE_KEYWORDS["quantity"]`'s how-<dimension>
# pattern, asked with its noun twin instead.
NOUN_FORM_GOALS = [
    ("height", "What is the height of Mount Everest?"),
    ("length", "What is the length of the Nile river?"),
    ("width", "What is the width of a standard shipping container?"),
    ("depth", "What is the depth of the Mariana Trench?"),
    ("weight", "What is the weight of an adult blue whale?"),
    ("distance", "What is the distance from the Earth to the Moon?"),
    ("speed", "What is the speed of light in a vacuum?"),
    ("size", "What is the size of the Sun?"),
]

ADJECTIVE_FORM_GOALS = [
    "How tall is the Burj Khalifa?",
    "How long is the Golden Gate Bridge?",
    "How wide is the Amazon river?",
    "How deep is Lake Baikal?",
    "How heavy is a grand piano?",
    "How far is Mars from Earth?",
    "How fast is a peregrine falcon?",
    "How big is Greenland?",
]


@pytest.mark.parametrize("noun,goal", NOUN_FORM_GOALS, ids=[n for n, _ in NOUN_FORM_GOALS])
def test_a_dimension_named_as_a_noun_seeks_a_quantity(noun, goal):
    assert "quantity" in goal_value_types(goal), (noun, goal)


@pytest.mark.parametrize("goal", ADJECTIVE_FORM_GOALS)
def test_the_adjective_form_still_seeks_a_quantity(goal):
    """The half that already worked must keep working."""
    assert "quantity" in goal_value_types(goal), goal


@pytest.mark.parametrize(
    "goal",
    [
        # The substring trap this table's own comment warns about: each of these
        # CONTAINS a dimension noun inside an ordinary word and asks nothing
        # about a measurement.
        "resize the uploaded image and submit the form",
        "what does the lightweight plan include",
        "summarise the highlights of the annual report",
        "who are the speedrunners featured on the site",
        "what is the refund policy",
        "who founded the company",
        "what is the sizzle reel about",
    ],
)
def test_a_dimension_noun_inside_another_word_does_not_count(goal):
    assert "quantity" not in goal_value_types(goal), goal


def test_the_other_kinds_are_untouched():
    """Adding the noun form must not swallow a goal another kind owns."""
    assert goal_value_types("what is the latest stable version") == ["version"]
    assert goal_value_types("what is the price of the annual plan") == ["price"]
    assert goal_value_types("what year was it founded") == ["date"]
    assert goal_value_types("how many questions are tagged python") == ["count"]


# --------------------------------------------------------------------------
# The observable this exists for: the kind reaches the RANKER.
# --------------------------------------------------------------------------


def _candidate(url: str, title: str):
    """Built through the real dataclass so an invented shape cannot pass."""
    from hydra_aci.runtime import target_resolver as tr

    origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    return tr.DestinationCandidate(
        schema_version="1",
        candidate_id=url,
        url=url,
        origin=origin,
        title=title,
        snippet="",
        source="public_discovery",
        trust=tr.TrustLevel.DISCOVERED,
        side_effect=tr.SideEffect.READ_ONLY,
        auth_available=False,
        capability_confidence=0.5,
        verifier_available=False,
        latency_estimate_ms=0.0,
        cost_estimate=None,
        retrieved_at=time.time(),
        provenance_digest="test",
        intent_tags=(),
    )


def _goal_parse(goal: str):
    from hydra_aci.runtime import target_resolver as tr

    return tr.GoalParse(
        intent=goal,
        entities=tuple(sorted(tr._TOKEN_RE.findall(goal.lower()))),
        constraints=(),
        side_effect_hint=tr.SideEffect.READ_ONLY,
        explicit_target=None,
        wants_multi_destination=False,
    )


def test_the_noun_form_goal_can_discriminate_candidates_in_the_ranker():
    """`_data_kind_fit` scored 0.00 on EVERY candidate for these goals -- not
    because no destination carried the measurement, but because the goal named
    no kind, so the function returned before it looked at one."""
    from hydra_aci.runtime import target_resolver as tr

    goal = "What is the height of Mount Everest?"
    parse = _goal_parse(goal)
    carries = _candidate(
        "https://www.peakbagger.com/peak.aspx?pid=10640",
        "Mount Everest - Elevation Statistics and Measurements",
    )
    explains = _candidate(
        "https://www.example-travel.com/everest-guide",
        "Everything You Need To Know Before Visiting Everest",
    )

    assert tr._data_kind_fit(carries, parse) > 0.0
    assert tr._data_kind_fit(explains, parse) == 0.0
    # And the 100_000 primary-source term, gated on the same function, wakes up.
    assert tr._primary_source_fit(explains, parse) == -1.0


def test_the_measurement_line_is_retained_for_the_noun_form_goal():
    """Retention iterates `goal_value_types`, so an empty kind list also meant
    the answer line was not kept in the driver's render window."""
    from hydra_aci.text_scoring import retain_value_lines

    lines = [
        "Mount Everest straddles the border between Nepal and Tibet.",
        "Its summit rises to 8848.86 metres above sea level.",
        "Climbers usually approach from the south col.",
    ]
    kept = retain_value_lines(lines, "What is the height of Mount Everest?")
    assert any("8848.86" in text for _, text in kept), kept
