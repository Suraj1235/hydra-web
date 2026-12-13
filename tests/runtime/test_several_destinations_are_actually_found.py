"""A goal that asks for several destinations must actually receive several.

LIVE, off-board real-world suite (2026-08-02):

    goal   "What is the current price of the Sony WH-1000XM5 headphones on at
            least two Indian shopping sites? State each price and which site,
            then say which is cheaper."
    result status="blocked", steps=0, browser_launched=True
    answer {'code': 'mfa_required', 'message': "Challenge blocked action
            'navigate' at post_action: aws_waf"}

`parse_goal` correctly said this goal wants several destinations. Discovery then
returned exactly ONE: the well-known-directory backend matched the entity
"shopping" against a single keyword row and `discover` returned at that point --

    if results:
        return _rank(tuple(results), goal_parse)[:MAX_DISCOVERY_RESULTS]

-- so DuckDuckGo/searxng were never called. `_select_multi` had one candidate,
the run mounted it, amazon's WAF blocked the first navigation, and there was no
second site to try. It is also why a goal about INDIAN shopping sites mounted
amazon.**com**: one keyword row, unchallenged.

A deterministic directory hit deserves its precedence -- but a SINGLE hit cannot
satisfy a goal that asked to compare across sites, so it must not also suppress
the real search. And the plurality vocabulary itself had a hole: the flight goal
said "at least three different booking or fare-comparison platforms" and matched
nothing, because "compare" is not a substring of "comparison".
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime.target_resolver import parse_goal


PRICE_GOAL = (
    "What is the current price of the Sony WH-1000XM5 headphones on at least two "
    "Indian shopping sites? State each price and which site, then say which is cheaper."
)
FARE_GOAL = (
    "Find the cheapest Air India fare from Visakhapatnam (VTZ) to Delhi (DEL) on "
    "30 August 2026. Check at least three different booking or fare-comparison "
    "platforms, read the Air India fare each one shows."
)
SINGLE_GOAL = "what is the current time in Tokyo"


# --- the plurality vocabulary --------------------------------------------------

@pytest.mark.parametrize("goal", [PRICE_GOAL, FARE_GOAL])
def test_a_goal_naming_several_platforms_wants_several_destinations(goal):
    assert parse_goal(goal).wants_multi_destination is True


@pytest.mark.parametrize(
    "goal",
    [
        SINGLE_GOAL,
        "buy the cheapest ticket",          # genuine one-target ambiguity
        "read the pricing page",
    ],
)
def test_a_single_target_goal_is_not_dragged_into_plurality(goal):
    assert parse_goal(goal).wants_multi_destination is False


# --- the discovery early return ------------------------------------------------

def _stub_backends(monkeypatch, directory, searched):
    async def _directory(goal_parse):
        return list(directory)

    async def _ddg(goal_parse):
        return list(searched)

    monkeypatch.setattr(sb, "_well_known_directory_backend", _directory)
    monkeypatch.setattr(sb, "_duckduckgo_html_backend", _ddg)


def _cand(host: str, goal_parse, title: str | None = None):
    # A search-backend result with zero goal overlap is dropped by design
    # (search_backends' relevance floor), so give these realistic titles.
    return sb._well_known_candidate(
        {
            "url": f"https://{host}/x",
            "title": title or f"{host} price shopping",
            "snippet": "",
            "keywords": (),
        },
        goal_parse,
        1.0,
    )


def test_one_directory_hit_does_not_suppress_the_search_for_a_multi_goal(monkeypatch):
    parsed = parse_goal(PRICE_GOAL)
    _stub_backends(monkeypatch, [_cand("amazon.com", parsed)],
                   [_cand("flipkart.com", parsed), _cand("croma.com", parsed)])

    found = asyncio.run(sb.discover(parsed, sdk=None))
    origins = {c.origin for c in found}

    assert len(origins) > 1, (
        "a goal that asked for at least two sites got exactly one destination, so "
        "one WAF block ended the run with nothing to fall back to"
    )
    assert "https://amazon.com" in origins, "the deterministic hit must be kept too"


def test_two_directory_hits_still_short_circuit_the_search(monkeypatch):
    """The directory's precedence is intact once it genuinely resolves a set."""
    parsed = parse_goal(PRICE_GOAL)
    called = {"ddg": False}

    async def _ddg(goal_parse):
        called["ddg"] = True
        return []

    monkeypatch.setattr(
        sb, "_well_known_directory_backend",
        lambda gp: _as_coro([_cand("amazon.in", parsed), _cand("flipkart.com", parsed)]),
    )
    monkeypatch.setattr(sb, "_duckduckgo_html_backend", _ddg)

    asyncio.run(sb.discover(parsed, sdk=None))
    assert called["ddg"] is False


def test_a_single_destination_goal_keeps_the_fast_deterministic_path(monkeypatch):
    """No extra public-search traffic (or latency) for a one-target goal."""
    parsed = parse_goal(SINGLE_GOAL)
    called = {"ddg": False}

    async def _ddg(goal_parse):
        called["ddg"] = True
        return []

    monkeypatch.setattr(
        sb, "_well_known_directory_backend",
        lambda gp: _as_coro([_cand("timeapi.io", parsed)]),
    )
    monkeypatch.setattr(sb, "_duckduckgo_html_backend", _ddg)

    found = asyncio.run(sb.discover(parsed, sdk=None))
    assert called["ddg"] is False
    assert [c.origin for c in found] == ["https://timeapi.io"]


async def _as_coro(value):
    return value
