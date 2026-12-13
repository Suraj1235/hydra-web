"""A goal is not a search query, and a run that cannot start is not a product.

MEASURED on OB04 -- "Use any online character-and-word counter tool to count the
characters in this text..." -- three consecutive runs, byte-identical:

    status=blocked  steps=0  wall=2.2s
    answer: "goal-only run requires Task 2 destination resolution, not yet wired"

Two defects, and the message hides the real one.

1. THE MESSAGE IS STALE. Task 2 -- `TargetResolver`, ranking, three memory
   sources, three discovery backends -- shipped long ago and runs on every
   goal-only run. What actually happened is that discovery searched and found
   nothing. A message claiming an unimplemented feature sends a reader to look
   for wiring that is already there.

2. DISCOVERY GETS EXACTLY ONE ATTEMPT, using the WHOLE GOAL as the query. A goal
   is written for a person: "Use any online character-and-word counter tool to
   count the characters in this text and tell me the number." As a search query
   that is nearly worthless -- it is a sentence, not a phrase. The goal's own
   entities ("character word counter tool") are what a person would type.

Nothing else changes: the retry only happens when the full-goal query returned
NOTHING, so a goal that resolves normally issues exactly the one query it always
did. And the retry is bounded to one, because two failed searches mean the
web has no obvious destination, not that a third phrasing will find one.

Deliberately NOT a guessed domain. Turning "character counter" into
`https://charactercounter.com` would mount whatever sits at that name --
possibly a squatter -- and answer from it. A confidently wrong source is worse
than an honest "no destination found", which is what OB12 (the fabrication trap)
exists to protect and what this must not undermine.
"""
from __future__ import annotations

import asyncio

from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime.target_resolver import parse_goal

OB04 = (
    "Use any online character-and-word counter tool to count the characters in "
    "the text `hydra-aci readiness` and tell me the number it reports."
)


def test_the_entity_query_is_shorter_than_the_goal():
    """The retry query must actually differ -- a sentence re-sent verbatim is not
    a retry."""
    parsed = parse_goal(OB04)
    query = sb._searchable_query(parsed)
    assert query
    assert len(query) < len(OB04)


def test_the_entity_query_keeps_the_subject_words():
    query = sb._searchable_query(parse_goal(OB04)).lower()
    assert "counter" in query
    assert "character" in query or "characters" in query


def test_the_entity_query_drops_the_sentence_scaffolding():
    query = sb._searchable_query(parse_goal(OB04)).lower()
    for filler in ("tell me", "use any", "and tell"):
        assert filler not in query


def test_a_goal_with_no_entities_yields_nothing_to_retry_with():
    assert sb._searchable_query(parse_goal("do it")) == ""


def test_the_retry_only_runs_when_the_first_query_found_nothing(monkeypatch):
    """A goal that resolves normally must issue exactly the one query it always
    did -- this is a fallback, not a second search on every run."""
    calls: list[str] = []

    async def _spy(goal_parse, *, sdk=None, deadline_seconds=5.0):
        calls.append(goal_parse.intent)
        return ("something",)  # non-empty: the first attempt succeeded

    monkeypatch.setattr(sb, "_discover_one", _spy)
    asyncio.run(sb.discover(parse_goal("what is the latest version of requests"), sdk=None))
    assert len(calls) == 1, f"a successful discovery issued extra queries: {calls}"


def test_the_retry_runs_when_the_first_query_found_nothing(monkeypatch):
    calls: list[str] = []

    async def _spy(goal_parse, *, sdk=None, deadline_seconds=5.0):
        calls.append(goal_parse.intent)
        return ()

    monkeypatch.setattr(sb, "_discover_one", _spy)
    asyncio.run(sb.discover(parse_goal(OB04), sdk=None))
    assert len(calls) >= 2, f"discovery gave up after one query: {calls}"
    assert calls[-1] != OB04, "the retry re-sent the whole goal verbatim"


def test_the_retry_is_bounded(monkeypatch):
    """Two failed searches mean the web has no obvious destination, not that a
    third phrasing will find one."""
    calls: list[str] = []

    async def _spy(goal_parse, *, sdk=None, deadline_seconds=5.0):
        calls.append(goal_parse.intent)
        return ()

    monkeypatch.setattr(sb, "_discover_one", _spy)
    asyncio.run(sb.discover(parse_goal(OB04), sdk=None))
    assert len(calls) <= 3, f"discovery retried without bound: {calls}"
