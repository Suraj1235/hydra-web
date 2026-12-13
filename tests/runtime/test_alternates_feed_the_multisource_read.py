"""RETIRED with the pre-loop sweep. Its requirement moved; it did not go away.

This file pinned that a compare-across-platforms goal actually READS the
platforms it resolved. Measured for the flight goal ("cheapest Air India
VTZ->DEL, check at least four booking platforms, compare the fares"):

    wants_multi_destination = True
    discovery returned 5 route-specific candidates, correctly ranked:
        187325  flights.airindiaexpress.com/en/visakhapatnam-to-delhi-flights
        187325  airindia.com/en/book-flights/visakhapatnam-to-delhi-flights
        155067  skyscanner.co.in/routes/vtz/del/...
         90551  makemytrip.com/flights/visakhapatnam-new_delhi-cheap-airtickets
    _select_multi picked 3

...and then run() mounted ONLY the first and kept the rest as route_summary
metadata. So "compare across platforms" read exactly one platform. Discovery and
ranking were never the problem.

That requirement is UNCHANGED and still enforced -- by a different mechanism.
The fix recorded here fed the resolver's alternates to the pre-loop proactive
reader, which fetched each one before the driver loop. The fan-out replaced it:
each destination gets its own sub-run, its own mount, its own step budget and its
own share of the evidence window, instead of one run reading several pages into
one context.

Afterwards the sweep was not merely redundant, it was harmful. Every sub-run of a
fan-out shares the goal string, so every sub-run also swept -- and its
`extra_sources` were exactly its SIBLINGS' destinations. Measured live on the
three-project version goal: the sub-run mounted at nodejs.org answered about
Python, because it had gone and read python.org itself, and so had the other two.
The same work up to three times, and none of the isolation the fan-out exists to
provide.

Where the original assertions now live:
  * "a multi-source goal reaches every destination" ->
    test_a_multi_destination_goal_fans_out.py
  * "a sub-run does not wander into a sibling's source" ->
    test_a_sub_run_does_not_read_its_siblings_sources.py
  * "a url the user NAMED still gets read" -> kept below, because that is the one
    part of `_next_unread_source` the reactive done-boundary gate still uses.

Kept as a tombstone rather than deleted: the flight measurement above is the
evidence for why multi-destination reading exists at all, and a reader finding a
gap where this file was would have to rediscover it.
"""
from __future__ import annotations

import importlib
from pathlib import Path

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


GOAL = "compare the cheapest fare across booking platforms"


def test_a_goal_named_url_is_still_offered():
    """The surviving half of `_next_unread_source`. A url the user typed cannot
    belong to another sub-run -- the goal names it for whoever is running."""
    goal = "compare https://named.example/page against other sites"
    assert orch._next_unread_source(goal, history=[]) == "https://named.example/page"


def test_an_already_read_goal_url_is_not_offered_again():
    history = [{
        "tool": "read_web_page", "success": True,
        "args": {"url": "https://named.example/page"}, "content": "read already",
    }]
    goal = "compare https://named.example/page against other sites"
    assert orch._next_unread_source(goal, history=history) is None


def test_a_goal_naming_no_url_and_no_alternates_offers_nothing():
    assert orch._next_unread_source(GOAL, history=[]) is None


def test_alternates_are_offered_again_on_the_single_destination_path():
    """CORRECTED. This asserted `_next_unread_source` no longer accepts
    alternates. Measured, that removal cost the single-destination path its
    recovery runway -- the fan-out only fires for a multi-source goal, so nothing
    was left reading the resolver's other destinations. Isolation is guaranteed
    instead by the fan-out handing each sub-run `alternate_urls=[]`."""
    picked = orch._next_unread_source(
        GOAL, history=[], extra_sources=["https://a.example/x", "https://b.example/y"]
    )
    assert picked == "https://a.example/x"


def test_the_requirement_this_file_pinned_is_still_covered():
    here = Path(__file__).parent
    assert (here / "test_a_multi_destination_goal_fans_out.py").exists(), (
        "the fan-out tests that inherited this file's requirement are gone"
    )
    assert (here / "test_a_sub_run_does_not_read_its_siblings_sources.py").exists()
