"""C-DETERMINISM (council Ruling 8): the same goal must resolve to the same place.

MEASURED, five consecutive live resolutions of ONE fixed goal
("What is the latest stable version of Python? Get it from Python's own
website."), at 6f6526f, minutes apart::

    run 0 WINNER=https://www.python.org/downloads/latest/
    run 1 WINNER=https://www.python.org/downloads/latest/
    run 2 WINNER=https://www.liquidweb.com/blog/latest-python-version/
    run 3 WINNER=https://www.liquidweb.com/blog/latest-python-version/
    run 4 WINNER=https://www.liquidweb.com/blog/latest-python-version/
    DISTINCT WINNERS: 2

Nothing in Hydra changed between those runs. DuckDuckGo's result SET changed,
and `_candidate_score` reads only the candidate's title and url, so the winner
follows whichever page the index happened to return this minute. The decomposed
scores show there is no ranking bug to find -- the ranking is faithfully scoring
the wrong evidence::

    liquidweb blog   776_035 = fit .500 (latest/python/version in the title)
                               + kind 250_000 + trust/safety/confidence
    python.org/downloads/latest/
                     729_368 = fit .333 + kind 250_000 + primary 100_000
                               + own_site 20_000 + ...
    python.org/downloads/
                     562_707 = fit .167 + ...

A commercial blog wins on TITLE WORDS by 46_667, and the authority's deeper
page loses by 213_334. Freezing the ranking, caching the winner, or widening the
verifier to accept either answer were all rejected by the council: the first two
pin a wrong answer forever and the third fits the instrument to the defect.

THE MECHANISM (Ruling 8): after ranking, GROUND the top-K candidates -- fetch
each through the ladder's cache/static rungs only, never a browser -- and
re-score them against the BODY that comes back, using the goal's own entities
and value kind. What a page SAYS is stable minute to minute; what an index says
about it is not. Two rules keep it honest, and both are tested here:

  * a grounding fetch that FAILS contributes ZERO, never negative -- a 403 on
    the true authority must not demote it, because a wall is a defect and must
    never quietly become a demotion; and
  * when nothing grounds, the resolution says so (low confidence) instead of
    answering from a parasite.

This is the FIRST of the ruling's two halves: grounding decides the DESTINATION
and records `source_agreement` as a REPORTED field. It does not gate
`verified_success` -- that is half two, deliberately a separate commit, so any
board movement is attributable.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime import target_resolver as tr


GOAL = "What is the latest stable version of Python? Get it from Python's own website."

#: The real live titles, measured (see the module docstring).
AUTHORITY_URL = "https://www.python.org/downloads/"
SEO_A_URL = "https://www.liquidweb.com/blog/latest-python-version/"
SEO_B_URL = "https://www.pythoncentral.io/latest-python-version-guide/"

#: The authority's real body says the thing. Both SEO bodies are reachable but
#: say nothing the goal asked about -- the shape a content farm actually has
#: once you look past its title.
BODIES = {
    AUTHORITY_URL: (
        "Download Python\n"
        "Python releases by version number\n"
        "Latest Python 3 Release - Python 3.14.0\n"
        "Stable Releases\n"
        "Looking for a specific release? Python releases by version number.\n"
    ),
    SEO_A_URL: (
        "Sign up for our newsletter\n"
        "Managed hosting plans starting at $9/mo\n"
        "Contact sales | Careers | Legal\n"
    ),
    SEO_B_URL: (
        "Subscribe to get our best deals\n"
        "Related posts you may enjoy\n"
        "Cookie preferences\n"
    ),
}


def _candidate(url: str, title: str, goal: str = GOAL):
    """Built through the backends' own factory, so these are exactly the
    candidates discovery produces."""
    return sb._well_known_candidate(
        {"url": url, "title": title, "snippet": "", "keywords": ()},
        tr.parse_goal(goal),
        0.0,
    )


#: Titles chosen to reproduce the MEASURED live scores, not to be winnable:
#: SEO_A lands on 776_040 and the authority on 562_707 -- the 213_334 gap the
#: grounding weight is sized against. An invented title with one more goal word
#: in it would be testing a gap the web never showed us.
AUTHORITY = _candidate(AUTHORITY_URL, "Download Python | Python.org")
SEO_A = _candidate(SEO_A_URL, "What is the Latest Python Version")
SEO_B = _candidate(SEO_B_URL, "The Latest Python Version Explained")


def _fetcher(bodies, calls=None):
    async def fetch(url: str) -> str | None:
        if calls is not None:
            calls.append(url)
        return bodies.get(url)

    return fetch


def _resolve_order(candidates, *, bodies=BODIES, calls=None, goal: str = GOAL):
    parsed = tr.parse_goal(goal)
    ranked = tr._rank(tuple(candidates), parsed)
    grounding = asyncio.run(
        tr.ground_candidates(ranked, parsed, sdk=None, fetcher=_fetcher(bodies, calls))
    )
    return tr._grounded_rank(ranked, grounding, parsed), grounding


# ---------------------------------------------------------------------------
# The ruling's named failing test: two search orders, one winner.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "order,label",
    [
        ((AUTHORITY, SEO_A, SEO_B), "authority first"),
        ((SEO_A, SEO_B, AUTHORITY), "authority third"),
    ],
)
def test_the_same_destination_whatever_order_the_index_returned(order, label):
    ranked, _ = _resolve_order(order)
    assert ranked[0].url == AUTHORITY_URL, (
        f"{label}: the index's ordering still decided the destination -- "
        f"{[c.url for c in ranked]}"
    )


def test_ungrounded_ranking_really_does_pick_the_seo_page():
    """The premise, pinned. If this ever stops holding, the test above is
    passing for a reason that has nothing to do with grounding."""
    parsed = tr.parse_goal(GOAL)
    assert tr._rank((AUTHORITY, SEO_A, SEO_B), parsed)[0].url != AUTHORITY_URL


# ---------------------------------------------------------------------------
# A wall is a defect, not a demotion.
# ---------------------------------------------------------------------------


def test_a_grounding_fetch_failure_contributes_zero_never_negative():
    """The authority 403s; every other candidate is unreachable too. Its
    grounded contribution must be exactly 0.0 -- not a penalty."""
    _, grounding = _resolve_order((AUTHORITY, SEO_A), bodies={})
    by_url = {g.url: g for g in grounding}
    assert by_url[AUTHORITY_URL].score == 0.0
    assert by_url[AUTHORITY_URL].fetched is False
    assert by_url[AUTHORITY_URL].reason == "unreachable"


def test_when_nothing_grounds_the_order_is_untouched_and_says_so():
    parsed = tr.parse_goal(GOAL)
    before = tr._rank((AUTHORITY, SEO_A, SEO_B), parsed)
    after, grounding = _resolve_order((AUTHORITY, SEO_A, SEO_B), bodies={})
    assert [c.url for c in after] == [c.url for c in before]
    assert tr.source_agreement(grounding)["status"] == "no_source_grounded"


# ---------------------------------------------------------------------------
# Kind-presence is not relevance. Found by LIVE verification, not by this file:
# the first build scored an English Wikipedia article about COFFEE at 0.583 for
# this Python goal -- 0.17 entity coverage (`latest`/`version` are request
# words, not subject words) plus a full half-mark for "carries a version",
# because the coffee article contains "495.50" and `VALUE_PATTERNS["version"]`
# matches any `\d+\.\d+`. It beat python.org/downloads/ live.
# ---------------------------------------------------------------------------

COFFEE = _candidate("https://en.wikipedia.org/wiki/Coffee", "What is the Latest Python Version")
COFFEE_BODY = (
    "Coffee is a beverage brewed from roasted coffee beans.\n"
    "The latest ICO composite indicator price was 495.50 US cents per pound.\n"
    "Version 3 of the standard covers arabica grading.\n"
)


def test_a_page_about_something_else_does_not_ground():
    coverage, carries, values, score = tr._body_evidence(COFFEE_BODY, tr.parse_goal(GOAL))
    assert coverage == 0.0, f"a coffee article covered the goal's subject: {coverage}"
    assert carries is False, f"a coffee price was reported as a Python version: {values}"
    assert score == 0.0


def test_the_goals_subject_is_what_a_body_is_checked_for():
    """`latest`, `stable`, `version`, `own` and `website` describe the REQUEST.
    `Python` is what the goal is about, and it is the only term that counts."""
    assert tr._grounding_terms(tr.parse_goal(GOAL)) == ("python",)


def test_a_lowercase_goal_still_grounds_on_its_entities():
    """`_goal_names` needs capitalisation, so a goal that names nothing falls
    back to its significant entities rather than grounding on nothing at all."""
    parsed = tr.parse_goal("what is the latest stable version of python")
    assert "python" in tr._grounding_terms(parsed)
    coverage, carries, _, score = tr._body_evidence(BODIES[AUTHORITY_URL], parsed)
    assert coverage > 0.0 and carries is True and score > 0.0


def test_a_value_far_from_the_subject_is_not_the_subjects_value():
    """The line rule, in isolation: the page IS about Python, but the version-
    shaped number sits on a line about something else entirely."""
    body = (
        "Python is a programming language.\n"
        "Our office moved to suite 4.12 last year.\n"
    )
    _, carries, values, _ = tr._body_evidence(body, tr.parse_goal(GOAL))
    assert carries is False, values


def test_a_reachable_page_that_says_nothing_loses_to_one_that_says_it():
    """The live case, offline: this is proof B of the live axis."""
    bodies = {COFFEE.url: COFFEE_BODY, AUTHORITY_URL: BODIES[AUTHORITY_URL]}
    parsed = tr.parse_goal(GOAL)
    assert tr._candidate_score(COFFEE, parsed) > tr._candidate_score(AUTHORITY, parsed)
    ranked, _ = _resolve_order((COFFEE, AUTHORITY), bodies=bodies)
    assert ranked[0].url == AUTHORITY_URL


# ---------------------------------------------------------------------------
# The bound.
# ---------------------------------------------------------------------------


def test_grounding_fetches_at_most_three_pages():
    calls: list[str] = []
    extra = [
        _candidate(f"https://filler{i}.example/latest-python-version", "Latest Python Version")
        for i in range(6)
    ]
    _resolve_order([SEO_A, SEO_B, AUTHORITY, *extra], calls=calls)
    assert len(calls) <= 3, calls


def test_a_candidate_that_cannot_overtake_the_leader_is_not_fetched():
    """Grounding is worth at most `_GROUNDED_WEIGHT`. A candidate further behind
    than that cannot win however perfect its body, so fetching it would buy a
    reported field at the price of a live request -- measured at up to 8s each."""
    calls: list[str] = []
    hopeless = _candidate("https://unrelated.example/x", "Unrelated")
    parsed = tr.parse_goal(GOAL)
    gap = tr._candidate_score(SEO_A, parsed) - tr._candidate_score(hopeless, parsed)
    assert gap > tr._GROUNDED_WEIGHT, gap
    _resolve_order([SEO_A, AUTHORITY, hopeless], calls=calls)
    assert hopeless.url not in calls
    assert set(calls) == {SEO_A_URL, AUTHORITY_URL}


def test_the_named_entitys_own_site_at_the_top_is_not_fetched_at_all():
    """Free determinism: when ranking already put the entity's own site first
    there is nothing for grounding to decide, and the ruling's bound says spend
    nothing on it."""
    calls: list[str] = []
    unrelated = _candidate("https://example.com/unrelated", "Unrelated")
    ranked, grounding = _resolve_order([AUTHORITY, unrelated], calls=calls)
    assert calls == []
    assert ranked[0].url == AUTHORITY_URL
    assert all(g.reason == "not_attempted" for g in grounding)


def test_a_skipped_grounding_is_not_reported_as_a_failed_one():
    """`not_attempted` and `no_source_grounded` mean opposite things -- "we did
    not need to look" versus "we looked and nobody stood up". Collapsing them
    would report low confidence on the resolution that had the most."""
    unrelated = _candidate("https://example.com/unrelated", "Unrelated")
    _, grounding = _resolve_order([AUTHORITY, unrelated])
    assert tr.source_agreement(grounding)["status"] == "not_attempted"


# ---------------------------------------------------------------------------
# Grounding is a tie-break on evidence, not a freeze.
# ---------------------------------------------------------------------------


def test_a_genuinely_better_source_still_wins():
    """Grounding is not a freeze and not a pin: a source that RANKED LOWER but
    whose body genuinely carries the answer takes the destination."""
    better = _candidate("https://phoenixnap.com/kb/python-release", "Python Version")
    bodies = dict(BODIES)
    bodies[better.url] = "The latest stable Python release is Python 3.14.0.\n"
    parsed = tr.parse_goal(GOAL)
    assert tr._candidate_score(better, parsed) < tr._candidate_score(SEO_A, parsed)
    ranked, _ = _resolve_order([SEO_A, better], bodies=bodies)
    assert ranked[0].url == better.url


def test_grounding_cannot_overturn_a_large_genuine_fit_gap():
    """The weight is a BAND, sized against the measured 213_334 gap. A candidate
    that fits the goal far better still wins even if it does not ground."""
    parsed = tr.parse_goal(GOAL)
    perfect = _candidate(
        "https://example.org/latest-stable-python-version-own-website",
        "Latest Stable Python Version - own website",
    )
    gap = tr._candidate_score(perfect, parsed) - tr._candidate_score(AUTHORITY, parsed)
    assert gap > tr._GROUNDED_WEIGHT, gap
    ranked, _ = _resolve_order([perfect, AUTHORITY], bodies=BODIES)
    assert ranked[0].url == perfect.url


# ---------------------------------------------------------------------------
# The REPORTED half: sources surface, agreement is recorded, nothing is gated.
# ---------------------------------------------------------------------------


def test_both_candidates_surface_with_their_sources():
    _, grounding = _resolve_order((SEO_A, AUTHORITY))
    urls = {g.url for g in grounding}
    assert AUTHORITY_URL in urls and SEO_A_URL in urls
    report = tr.source_agreement(grounding)
    assert {row["url"] for row in report["sources"]} <= urls
    assert all("values" in row for row in report["sources"])


#: Titled so it sits INSIDE the grounding band -- a second source further behind
#: than `_GROUNDED_WEIGHT` is deliberately never fetched, so it could not report
#: a value to agree or disagree with.
SECOND_SOURCE = _candidate("https://endoflife.date/python", "Python version releases")


def _agreement_for(second_body: str):
    bodies = dict(BODIES)
    bodies[SECOND_SOURCE.url] = second_body
    _, grounding = _resolve_order((SEO_A, AUTHORITY, SECOND_SOURCE), bodies=bodies)
    return tr.source_agreement(grounding)


def test_two_sources_stating_the_same_value_agree():
    report = _agreement_for("Python 3.14.0 is the latest stable release.\n")
    assert report["status"] == "agree", report
    assert "3.14.0" in report["shared_values"]


def test_two_sources_stating_different_values_are_reported_as_disagreeing():
    report = _agreement_for("Python 2.7.9 is the latest stable release.\n")
    assert report["status"] == "disagree", report
    assert report["shared_values"] == []


def test_the_reported_half_does_not_gate_anything():
    """Half one of the ruling: grounding decides the DESTINATION and REPORTS
    agreement. It must not carry a verdict field -- that is half two, and
    landing both at once makes any board movement unattributable."""
    report = _agreement_for("Python 2.7.9 is the latest stable release.\n")
    assert "verified_success" not in report
    assert report["gates_verdict"] is False


# ---------------------------------------------------------------------------
# No browser, ever.
# ---------------------------------------------------------------------------


def test_the_default_fetcher_never_reaches_the_browser_rung(monkeypatch):
    """`FetchLadder.fetch` is the rung set that ENDS in a browser launch.
    Grounding must use `fetch_document` (local/cache/static/reader only)."""
    from hydra_aci.data import fetch_ladder as fl

    async def boom(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("grounding reached the full ladder (browser rung)")

    seen: list[str] = []

    async def document(self, url, *, sdk, authenticated=False):
        seen.append(url)
        return None

    monkeypatch.setattr(fl.FetchLadder, "fetch", boom)
    monkeypatch.setattr(fl.FetchLadder, "_from_browser", boom)
    monkeypatch.setattr(fl.FetchLadder, "fetch_document", document)

    parsed = tr.parse_goal(GOAL)
    ranked = tr._rank((SEO_A, AUTHORITY), parsed)
    asyncio.run(tr.ground_candidates(ranked, parsed, sdk=None))
    assert seen, "grounding did not fetch anything through fetch_document"
