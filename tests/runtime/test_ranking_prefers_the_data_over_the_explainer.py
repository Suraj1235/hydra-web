"""Ranking picked the page ABOUT the data over the page that IS the data.

MEASURED at c79a230 by instrumenting `target_resolver._rank` and printing every
component of `_candidate_score` for OB10's real candidate set:

    353227  fit=0.308  kind=0.00  own=True   /americas-finance-guide/national-debt/
            'Understanding the National Debt | U.S. Treasury Fiscal Data'
    276304  fit=0.231  kind=0.00  own=True   /datasets/debt-to-the-penny
            'Debt to the Penny - U.S. Treasury Fiscal Data'      <- HOLDS the figure

The explainer wins BECAUSE its title describes the question better. The dataset
that actually carries the number has a terse, domain-specific title, so it loses
on lexical fit by 0.077 -- a 77k gap at the 1_000_000 fit tier.

The term meant to catch exactly this contributes NOTHING: `_data_kind_fit`
weighs 250_000 and scored **0.00 on every candidate**, because
`_DATA_KIND_MARKERS["count"]` is statistics/census/population/ranking/... and
`["date"]` is schedule/calendar/history/archive -- a dataset called "Debt to the
Penny" at `/datasets/` matches none of them. And `_OWN_SITE_WEIGHT` is 20_000
against fit's 1_000_000, so it can only break a <0.02 gap; raising it was tried
and reverted, and three tests pin it.

So the fix is a new, KIND-INDEPENDENT term. It cannot live in
`_DATA_KIND_MARKERS`, which is keyed per value kind -- "dataset" is not evidence
of a *price* any more than of a *count*.

GATED ON VALUE-SEEKING GOALS, which is what makes it safe: when the goal implies
no value kind it asks for an EXPLANATION, and then a guide is the right answer,
so the term is inert. C7 ("what does Array.prototype.flatMap() return?") reads
MDN and must not be demoted for living under a /Guide/ path.

HONEST SCOPE: this does NOT address OB01. There, `last10k.com/sec-filings/aapl/...`
beats `investor.apple.com/sec-filings/...`, and NEITHER carries a data or
commentary marker -- the term is inert on both and the ordering is unchanged.
OB01's failure was "No source ... was read", which is a read failure, not
necessarily a ranking one.
"""
from __future__ import annotations

import time
from urllib.parse import urlsplit

import pytest

from hydra_aci.runtime import target_resolver as tr

VALUE_GOAL = (
    "What is the current total U.S. national debt, according to the "
    "U.S. Treasury's own official published figure?"
)
PROSE_GOAL = "According to MDN, what does Array.prototype.flatMap() return?"


def _candidate(url: str, title: str) -> tr.DestinationCandidate:
    """Built through the real dataclass, so a field rename or a validation rule
    breaks this test rather than it silently passing on an invented shape --
    which is exactly what happened on the first three attempts here (a
    non-existent TrustLevel, a missing provenance_digest, an invalid source)."""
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


# VERBATIM from the measured candidate set.
EXPLAINER = _candidate(
    "https://fiscaldata.treasury.gov/americas-finance-guide/national-debt/",
    "Understanding the National Debt | U.S. Treasury Fiscal Data",
)
DATASET = _candidate(
    "https://fiscaldata.treasury.gov/datasets/debt-to-the-penny",
    "Debt to the Penny - U.S. Treasury Fiscal Data",
)


def test_the_measured_ordering_is_now_correct():
    """THE REGRESSION -- the explainer outscored the dataset by ~77k."""
    parse = tr.parse_goal(VALUE_GOAL)
    assert tr._candidate_score(DATASET, parse) > tr._candidate_score(EXPLAINER, parse)


def test_the_explainer_still_loses_on_lexical_fit_alone():
    """Pins WHY the old ordering happened, so nobody 'fixes' fit instead."""
    parse = tr.parse_goal(VALUE_GOAL)
    assert tr._fit_score(EXPLAINER, parse) > tr._fit_score(DATASET, parse)


@pytest.mark.parametrize(
    "url,title",
    [
        ("https://example.gov/datasets/thing", "Thing"),
        ("https://example.gov/api/v2/thing", "Thing API"),
        ("https://example.gov/thing/download.csv", "Thing"),
    ],
)
def test_a_data_bearing_destination_is_promoted_for_a_value_goal(url, title):
    parse = tr.parse_goal(VALUE_GOAL)
    assert tr._primary_source_fit(_candidate(url, title), parse) > 0


@pytest.mark.parametrize(
    "url,title",
    [
        ("https://example.gov/guide/thing/", "Understanding Thing"),
        ("https://example.gov/thing/", "Thing Explained"),
        ("https://example.gov/learn/thing/", "An Introduction to Thing"),
    ],
)
def test_commentary_is_demoted_for_a_value_goal(url, title):
    parse = tr.parse_goal(VALUE_GOAL)
    assert tr._primary_source_fit(_candidate(url, title), parse) < 0


def test_a_prose_goal_leaves_ranking_exactly_as_it_was():
    """THE SAFETY GATE. C7 reads MDN, whose reference lives under /Guide/ paths;
    a goal seeking an explanation must not demote the explanation."""
    parse = tr.parse_goal(PROSE_GOAL)
    assert tr.goal_value_types(parse.intent) == []
    guide = _candidate(
        "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Guide/Arrays",
        "Indexed collections - JavaScript | MDN",
    )
    assert tr._primary_source_fit(guide, parse) == 0.0


def test_an_unmarked_destination_is_untouched():
    """Most pages carry neither signal and must score exactly zero, so the term
    only ever decides between a data page and a commentary page."""
    parse = tr.parse_goal(VALUE_GOAL)
    plain = _candidate("https://example.gov/thing/2026", "Thing 2026")
    assert tr._primary_source_fit(plain, parse) == 0.0


def test_the_term_cannot_overturn_a_large_fit_gap():
    """Sized deliberately: it reorders only candidates whose fit differs by less
    than a tenth, so a clearly-better-fitting destination still wins."""
    assert tr._PRIMARY_SOURCE_WEIGHT <= 0.1 * 1_000_000.0


def test_ob01s_candidates_are_unaffected():
    """HONEST SCOPE -- neither carries a marker, so this term does not claim
    OB01."""
    parse = tr.parse_goal(
        "In Apple's FY2023 Form 10-K, what were total net sales?"
    )
    third_party = _candidate(
        "https://last10k.com/sec-filings/aapl/0000320193-23-000106.htm",
        "Apple Inc (AAPL) 10-K Annual Report November 2023",
    )
    own = _candidate(
        "https://investor.apple.com/sec-filings/sec-filings-details/default.aspx",
        "SEC Filings - SEC Filings Details - Apple",
    )
    assert tr._primary_source_fit(third_party, parse) == 0.0
    assert tr._primary_source_fit(own, parse) == 0.0
