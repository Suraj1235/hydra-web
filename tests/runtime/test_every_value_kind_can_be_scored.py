"""Half the value kinds a goal can seek were unscorable, so the biggest ranking
signal was silently inert for them.

`_DATA_KIND_MARKERS` (`target_resolver.py:563`) carries this comment:

    keyed by the SAME names as text_scoring.VALUE_PATTERNS / goal_value_types --
    the goal side and the destination side are one vocabulary, SO THEY CANNOT
    DRIFT.

They had drifted. MEASURED:

    kinds the goal parser can emit : count date hexid percent price quantity time version
    kinds that have any markers    : count date price version
    EMITTED BUT UNSCORABLE         : hexid percent quantity time

`_data_kind_fit` does `_DATA_KIND_MARKERS.get(kind, ())`, so a kind with no entry
contributes an empty marker tuple -> `carried = 0` -> **0.0, for every candidate,
on every such goal**. And `_DATA_KIND_WEIGHT` is 250_000.0 -- by its own docstring
larger than the sum of EVERY lower tier at maximum (trust + auth + safety +
confidence + verifier). So on any goal seeking a percentage, a quantity or a time,
the single largest source-selection signal was switched off and nothing said so.

That is the recorded "value-kind" defect class: a missing value kind silently kills
several mechanisms at once, and the failure mode is silence rather than an error.

⚠ THE REAL FIX IS THE INVARIANT, NOT THE FOUR STRINGS. Adding markers fixes today's
four; `test_the_two_vocabularies_cannot_drift` is what stops the ninth kind drifting
in silently tomorrow. An exclusion needs a reason recorded next to it, not an
accidental omission.

⚠ MARKERS MUST STAY DISTINCTIVE. The table's own comment warns that a loose marker
(it names "date", a substring of "update" and "candidate") "would hand out a bonus
no destination earned". `test_no_marker_fires_on_an_unrelated_page` pins that.
"""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from hydra_aci.runtime import target_resolver as tr
from hydra_aci.text_scoring import VALUE_PATTERNS, goal_value_types


def _candidate(url: str, title: str = "") -> tr.DestinationCandidate:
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


def _parse(intent: str) -> tr.GoalParse:
    return tr.GoalParse(
        intent=intent,
        entities=(),
        constraints=(),
        side_effect_hint=tr.SideEffect.READ_ONLY,
        explicit_target=None,
        wants_multi_destination=False,
    )


def test_the_two_vocabularies_cannot_drift() -> None:
    """THE INVARIANT the table's own comment claims and did not hold.

    Every kind the goal side can emit must be scorable on the destination side,
    or be listed as a deliberate exclusion with a reason.
    """
    emitted = set(VALUE_PATTERNS)
    scorable = set(tr._DATA_KIND_MARKERS) | set(tr._UNMARKABLE_VALUE_KINDS)

    assert emitted <= scorable, f"unscorable kinds: {sorted(emitted - scorable)}"


def test_no_exclusion_is_silent() -> None:
    """An exclusion must be a decision, not an omission -- so it carries a reason."""
    for kind, reason in tr._UNMARKABLE_VALUE_KINDS.items():
        assert reason.strip(), kind
        assert kind not in tr._DATA_KIND_MARKERS, f"{kind} is both excluded and marked"


def test_a_time_goal_can_tell_an_opening_hours_page_from_an_explainer() -> None:
    """THE DEFECT, in the shape a user actually hits: "what time does it open"."""
    goal = _parse("what time does the louvre open")
    assert "time" in goal_value_types(goal.intent), goal_value_types(goal.intent)

    hours = _candidate("https://www.louvre.fr/en/opening-hours", "Opening hours")
    explainer = _candidate("https://example.com/blog/visiting-the-louvre", "Visiting the Louvre")

    assert tr._data_kind_fit(hours, goal) > 0.0
    assert tr._data_kind_fit(explainer, goal) == 0.0


def test_a_percent_goal_can_find_the_page_that_carries_the_rate() -> None:
    goal = _parse("what percentage of households have broadband")
    assert "percent" in goal_value_types(goal.intent), goal_value_types(goal.intent)

    data = _candidate("https://www.ons.gov.uk/statistics/broadband", "Broadband statistics")
    explainer = _candidate("https://example.com/blog/what-is-broadband", "What is broadband")

    assert tr._data_kind_fit(data, goal) > 0.0
    assert tr._data_kind_fit(explainer, goal) == 0.0


def test_a_quantity_goal_can_find_a_specification_page() -> None:
    goal = _parse("how many litres is the boot of a Golf")
    assert "quantity" in goal_value_types(goal.intent), goal_value_types(goal.intent)

    specs = _candidate("https://www.vw.com/golf/specifications", "Golf specifications")
    explainer = _candidate("https://example.com/blog/why-we-love-the-golf", "Why we love it")

    assert tr._data_kind_fit(specs, goal) > 0.0
    assert tr._data_kind_fit(explainer, goal) == 0.0


def test_a_covered_kind_is_completely_unchanged() -> None:
    """THE BOUND. `_DATA_KIND_WEIGHT` is 250_000 and outranks every lower tier
    combined, so a shift here reorders real runs. The four kinds that already
    worked must score exactly as before."""
    price_goal = _parse("find the price of a Tesla Model 3")
    shop = _candidate("https://www.tesla.com/model3/pricing", "Pricing")
    assert tr._data_kind_fit(shop, price_goal) == 1.0

    count_goal = _parse("what is the population of France")
    census = _candidate("https://www.insee.fr/population", "Population")
    assert tr._data_kind_fit(census, count_goal) == 1.0

    version_goal = _parse("what is the latest version of python")
    downloads = _candidate("https://www.python.org/downloads/", "Downloads")
    assert tr._data_kind_fit(downloads, version_goal) == 1.0


def test_a_goal_with_no_data_kind_still_scores_zero() -> None:
    """Pre-existing contract: no kind implied means ranking is left exactly as
    it was -- never negative, never a bonus."""
    goal = _parse("read the introduction of this article")
    assert goal_value_types(goal.intent) == []
    assert tr._data_kind_fit(_candidate("https://example.com/specs"), goal) == 0.0


def test_no_marker_fires_on_an_unrelated_page() -> None:
    """The table's own warning: a loose marker "would hand out a bonus no
    destination earned". A marker that is a substring of a common unrelated word
    is exactly that, so every new marker is checked against real page vocabulary.
    """
    innocuous = _candidate(
        "https://example.com/corporate/update-candidate-generated-shares",
        "Updated candidate information generated for shareholders",
    )
    for kind in VALUE_PATTERNS:
        goal = _parse({"time": "what time does it open",
                       "percent": "what percentage of users",
                       "quantity": "how many litres",
                       "price": "what is the price",
                       "count": "how many people",
                       "date": "when was it released",
                       "version": "what version is it",
                       "hexid": "what is the commit hash"}[kind])
        assert tr._data_kind_fit(innocuous, goal) == 0.0, kind
