"""Ranked alternates must survive, whatever words the goal happened to use.

LIVE, off-board real-world suite (2026-08-02):

    goal   "Find the cheapest Air India fare from Visakhapatnam (VTZ) to Delhi
            (DEL) on 30 August 2026. Check at least three different booking or
            fare-comparison platforms, read the Air India fare each one shows..."
    result status="failed", steps=0, browser_launched=True, wall=33.5s
    answer "Navigation to https://www.travelocity.com/... returned HTTP 429"

A single HTTP 429 on the first destination killed a run that had explicitly asked
for three platforms. The fallback machinery was all present and correct --
`_primary_failed_at_the_door` returns True for that result -- but
`orchestrator.py`'s `if alternate_urls and self._primary_failed_at_the_door(...)`
had an EMPTY alternate list to work with, so there was nothing to fall through to.

Cause: `resolve` only carried alternates when `wants_multi_destination`, which is
a substring test over `_MULTI_DEST_TERMS`. The goal said "fare-comparison", and
"compare" is not a substring of "comparison". One word of phrasing, and every
other ranked platform was discarded at the `return ResolverOutcome(selected=ranked[0])`.

Ranking already put the best candidate first and `_select_multi` preserves that
order, so carrying the alternates cannot change which destination is MOUNTED --
it only stops throwing away the runway. Deciding whether a goal wants several
destinations is still `wants_multi_destination`'s job everywhere it actually
matters (the clarification gate); it just should not double as "may this run
recover from a dead primary".
"""
from __future__ import annotations

import asyncio

from hydra_aci.runtime import target_resolver as tr


FARE_GOAL = (
    "Find the cheapest Air India fare from Visakhapatnam (VTZ) to Delhi (DEL) on "
    "30 August 2026. Check at least three different booking or fare-comparison "
    "platforms, read the Air India fare each one shows, then state the LOWEST "
    "fare you actually saw and which platform showed it. Do NOT book."
)
PLAIN_GOAL = "what is the current time in Tokyo"


def _candidates(*hosts: str) -> tuple:
    """Build real candidates through search_backends' own factory."""
    from hydra_aci.runtime import search_backends as sb

    parse = tr.parse_goal(FARE_GOAL)
    return tuple(
        sb._well_known_candidate(
            {"url": f"https://{h}/search", "title": h, "snippet": "", "keywords": ()},
            parse,
            1.0 + index,
        )
        for index, h in enumerate(hosts)
    )


def _resolve(goal, candidates, monkeypatch):
    """Drive resolve() with discovery stubbed to `candidates`."""
    from hydra_aci.runtime import search_backends

    async def _discover(goal_parse, *, sdk=None, **kw):
        return candidates

    monkeypatch.setattr(search_backends, "discover", _discover)

    resolver = tr.TargetResolver()

    async def _none(*a, **kw):
        return ()

    monkeypatch.setattr(resolver, "_search_mounted_sessions", _none)
    monkeypatch.setattr(resolver, "_search_h8_memory", _none)
    monkeypatch.setattr(resolver, "_search_mcp_apps", _none)
    return asyncio.run(resolver.resolve(goal, sdk=object()))


def test_carrying_alternates_no_longer_depends_on_the_flag():
    """The flag is a substring test, so it will always have blind spots.

    "cheapest ... read the fare each one shows" plainly wants more than one
    source and still parses False. Recovery from a dead primary must not hinge
    on that -- which is the whole point of the tests below.
    """
    blind_spot = (
        "Find the cheapest Air India fare from Vizag to Delhi, read the fare each "
        "one shows, and state the lowest you actually saw."
    )
    assert tr.parse_goal(blind_spot).wants_multi_destination is False


def test_alternates_are_carried_even_when_the_wording_misses(monkeypatch):
    cands = _candidates("travelocity.com", "goibibo.com", "kayak.co.in")

    outcome = _resolve(FARE_GOAL, cands, monkeypatch)

    assert isinstance(outcome.selected, tuple), (
        "the resolver discarded every alternate it had already ranked, so a dead "
        "primary leaves the run with nothing to fall back to"
    )
    assert len(outcome.selected) >= 2


def test_the_mounted_primary_is_unchanged(monkeypatch):
    """Carrying alternates must not change WHICH destination gets mounted."""
    cands = _candidates("travelocity.com", "goibibo.com", "kayak.co.in")
    ranked = tr._rank(cands, tr.parse_goal(FARE_GOAL))

    outcome = _resolve(FARE_GOAL, cands, monkeypatch)
    primary = outcome.selected[0] if isinstance(outcome.selected, tuple) else outcome.selected

    assert primary.url == ranked[0].url


def test_a_plain_single_source_goal_also_keeps_its_runway(monkeypatch):
    """A dead primary is just as fatal for a simple goal -- same treatment."""
    cands = _candidates("a.example", "b.example")

    outcome = _resolve(PLAIN_GOAL, cands, monkeypatch)

    assert isinstance(outcome.selected, tuple)
    assert outcome.selected[0].origin == "https://a.example"


def test_an_explicit_target_still_resolves_to_exactly_that_one(monkeypatch):
    """Naming a target is not a request for alternatives -- that path is untouched."""
    outcome = _resolve("read the docs on example.org", _candidates("a.example"), monkeypatch)

    assert not isinstance(outcome.selected, tuple)
    assert "example.org" in outcome.selected.url


def test_a_single_candidate_still_resolves(monkeypatch):
    outcome = _resolve(FARE_GOAL, _candidates("only.example"), monkeypatch)
    selected = outcome.selected
    primary = selected[0] if isinstance(selected, tuple) else selected
    assert primary.origin == "https://only.example"
