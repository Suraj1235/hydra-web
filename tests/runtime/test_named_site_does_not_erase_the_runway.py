"""Naming a site must not erase the rest of the runway.

LIVE, off-board real-world suite:

    goal   "Compare the price of the iPhone 16 on amazon and at least two other
            Indian shopping sites, then state which is cheapest."
    result status="blocked", steps=0
    answer "Challenge blocked action 'navigate' at post_action: aws_waf"

The goal asked for THREE destinations. It got one, and when that one refused us
at the door the run was over -- `orchestrator.py`'s
`if alternate_urls and self._primary_failed_at_the_door(nav_failed)` (:3247) had
an empty list, because `resolve` had handed back a BARE candidate and the
`isinstance(selected, tuple)` branch at :3166 that fills `alternate_urls` never
ran.

Cause: `TargetResolver.resolve`'s explicit-target branch returns
`ResolverOutcome(selected=self._explicit_candidate(...))` and returns BEFORE the
discovery ladder -- so on that path discovery never runs, nothing is ranked, and
there is nothing to fall back to. And `explicit_target` is set by MERE MENTION:
one `_SERVICE_ALIASES` word (`parse_goal`, :314-317) or one `_DOMAIN_RE` hit
(:319-321). The word "amazon" inside a compare-three-sites goal is enough to
collapse the whole runway to amazon.com.

`goal_parse.wants_multi_destination` is computed at :337 and is never consulted
on this path.

This is the same defect 248bbfa fixed in the OTHER branch of this same function
("a dead primary destination no longer ends the run at step 0"), surviving one
branch earlier.

The capability under test is general and has nothing to do with Amazon, India, or
prices: when a goal wants several destinations, mentioning one of them must
PREFER it (mount it first), not delete the others.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime import target_resolver as tr


#: Names a site (`amazon` -> _SERVICE_ALIASES) AND asks for several
#: ("compare", "at least two"). Nothing here is Amazon-specific: any goal that
#: names one site while asking for more than one has the same shape.
NAMED_PLUS_MULTI_GOAL = (
    "Compare the price of the iPhone 16 on amazon and at least two other Indian "
    "shopping sites, then state which one is cheapest."
)
#: Names a site and asks for exactly that one. Must stay bare -- the established
#: contract pinned by test_alternates_survive_the_wording.py and
#: test_target_resolver.py.
NAMED_ONLY_GOAL = "read the installation docs on example.org"


def _discovered(*hosts: str) -> tuple:
    """Build real candidates through search_backends' own factory."""
    parse = tr.parse_goal(NAMED_PLUS_MULTI_GOAL)
    return tuple(
        sb._well_known_candidate(
            {"url": f"https://{host}/search", "title": host, "snippet": "", "keywords": ()},
            parse,
            1.0 + index,
        )
        for index, host in enumerate(hosts)
    )


def _resolve(goal: str, candidates: tuple, monkeypatch, *, record: list | None = None):
    """Drive resolve() with every pre-discovery source empty and discovery stubbed."""

    async def _discover(goal_parse, *, sdk=None, **kwargs):
        if record is not None:
            record.append(goal_parse.intent)
        return candidates

    monkeypatch.setattr(sb, "discover", _discover)

    resolver = tr.TargetResolver()

    async def _none(*args, **kwargs):
        return ()

    monkeypatch.setattr(resolver, "_search_mounted_sessions", _none)
    monkeypatch.setattr(resolver, "_search_h8_memory", _none)
    monkeypatch.setattr(resolver, "_search_mcp_apps", _none)
    return asyncio.run(resolver.resolve(goal, sdk=object()))


def _alternate_urls(outcome) -> list[str]:
    """Reproduce orchestrator.py:3166-3171 -- the ONLY consumer of this shape."""
    selected = outcome.selected
    if isinstance(selected, tuple):
        _primary, *alternates = selected
        return [str(alt.url) for alt in alternates if getattr(alt, "url", None)]
    return []


# ---------------------------------------------------------------------------
# The parse that sets up the defect
# ---------------------------------------------------------------------------


def test_the_goal_both_names_a_site_and_wants_several():
    """Precondition: the two flags that must be reconciled are both set."""
    parsed = tr.parse_goal(NAMED_PLUS_MULTI_GOAL)

    assert parsed.explicit_target == "https://www.amazon.com", (
        "mere mention of a _SERVICE_ALIASES word sets explicit_target"
    )
    assert parsed.wants_multi_destination is True, (
        "the goal plainly asks for several destinations"
    )


# ---------------------------------------------------------------------------
# The defect
# ---------------------------------------------------------------------------


def test_a_named_site_does_not_erase_the_alternates(monkeypatch):
    outcome = _resolve(
        NAMED_PLUS_MULTI_GOAL, _discovered("flipkart.com", "croma.com"), monkeypatch
    )

    assert isinstance(outcome.selected, tuple), (
        "one mentioned site collapsed a compare-across-sites goal to a single "
        "destination; when it refuses us at the door the run ends at step 0 "
        "with nothing to fall back to"
    )
    assert len(outcome.selected) >= 2


def test_the_orchestrator_actually_receives_a_runway(monkeypatch):
    """The shape only matters because orchestrator.py:3171 reads it."""
    outcome = _resolve(
        NAMED_PLUS_MULTI_GOAL, _discovered("flipkart.com", "croma.com"), monkeypatch
    )

    assert _alternate_urls(outcome), (
        "alternate_urls stays [] so `if alternate_urls and "
        "self._primary_failed_at_the_door(...)` (orchestrator.py:3247) can "
        "never fire, and _offer_alternate_destinations offers nothing"
    )


def test_discovery_runs_at_all_when_the_goal_wants_several(monkeypatch):
    """The explicit branch returns before the discovery ladder entirely."""
    seen: list[str] = []

    _resolve(
        NAMED_PLUS_MULTI_GOAL,
        _discovered("flipkart.com", "croma.com"),
        monkeypatch,
        record=seen,
    )

    assert seen, (
        "discovery never ran: resolve returned at the explicit-target branch, "
        "so no other destination was even looked for"
    )


# ---------------------------------------------------------------------------
# ...while the mentioned site stays PREFERRED
# ---------------------------------------------------------------------------


def test_the_named_site_is_still_the_one_mounted_first(monkeypatch):
    """Preferred means mounted first -- not merely present somewhere."""
    outcome = _resolve(
        NAMED_PLUS_MULTI_GOAL, _discovered("flipkart.com", "croma.com"), monkeypatch
    )
    selected = outcome.selected
    primary = selected[0] if isinstance(selected, tuple) else selected

    assert primary.source == "explicit_target"
    assert primary.origin == "https://www.amazon.com"


def test_the_named_site_is_never_demoted_by_a_better_ranked_discovery(monkeypatch):
    """Even when discovery outranks it, the mention wins the mount."""
    strong = _discovered("flipkart.com", "croma.com", "reliancedigital.in")
    outcome = _resolve(NAMED_PLUS_MULTI_GOAL, strong, monkeypatch)
    selected = outcome.selected
    primary = selected[0] if isinstance(selected, tuple) else selected

    assert primary.origin == "https://www.amazon.com"


def test_the_named_site_does_not_occupy_two_slots(monkeypatch):
    """A discovered candidate for the same origin must not duplicate it."""
    outcome = _resolve(
        NAMED_PLUS_MULTI_GOAL, _discovered("www.amazon.com", "flipkart.com"), monkeypatch
    )
    selected = outcome.selected
    assert isinstance(selected, tuple)
    origins = [candidate.origin for candidate in selected]

    assert len(origins) == len(set(origins)), origins
    assert "https://www.amazon.com" not in _alternate_urls(outcome)


# ---------------------------------------------------------------------------
# Established contracts that must NOT move
# ---------------------------------------------------------------------------


def test_naming_a_site_without_asking_for_several_is_untouched(monkeypatch):
    """Naming a target for a single-destination goal is still exactly that one."""
    outcome = _resolve(NAMED_ONLY_GOAL, _discovered("a.example"), monkeypatch)

    assert not isinstance(outcome.selected, tuple)
    assert "example.org" in outcome.selected.url


def test_a_single_destination_goal_never_pays_for_discovery(monkeypatch):
    """The short-circuit is the whole point of the explicit path -- keep it."""
    seen: list[str] = []

    _resolve(NAMED_ONLY_GOAL, _discovered("a.example"), monkeypatch, record=seen)

    assert seen == [], "discovery must not run when one named site is the whole goal"


def test_a_named_site_with_no_discoverable_alternates_still_resolves_to_it(monkeypatch):
    """Discovery coming back empty must degrade to today's behaviour, not no_candidates."""
    outcome = _resolve(NAMED_PLUS_MULTI_GOAL, (), monkeypatch)

    assert outcome.no_candidates is False
    assert outcome.clarification is None
    assert not isinstance(outcome.selected, tuple)
    assert outcome.selected.origin == "https://www.amazon.com"


@pytest.mark.parametrize(
    "goal, origin",
    [
        # A domain hit rather than a _SERVICE_ALIASES word -- same seam.
        (
            "compare shipping options on shopify.com and at least two other platforms",
            "https://shopify.com",
        ),
        # A different alias, a different vertical, no shopping words at all.
        (
            "research the leading rust web frameworks on reddit and several other sites",
            "https://www.reddit.com",
        ),
    ],
)
def test_the_capability_is_not_specific_to_one_goal_or_domain(goal, origin, monkeypatch):
    outcome = _resolve(goal, _discovered("one.example", "two.example"), monkeypatch)
    selected = outcome.selected

    assert isinstance(selected, tuple), goal
    assert selected[0].origin == origin
    assert _alternate_urls(outcome)
