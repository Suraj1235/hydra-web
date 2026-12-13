"""C16 must ask for the route its ground truth measures, and accept the units the UI shows.

Two defects, found while auditing for the route-vs-answer class of bug that the C1
fix exposed:

1. SELF-INFLICTED (bc3d93f). verify_c16's ground truth is a FIXED OSRM query for
   -0.1194,51.5033 -> -0.1246,51.5007, i.e. the London Eye -> Big Ben. The raw-web
   goal I wrote named "Trafalgar Square to Westminster" -- a different origin
   (Trafalgar Square is ~51.508,-0.128). Hydra would have routed correctly and been
   scored against a route nobody asked it for.

2. PRE-EXISTING. The answer regex accepts only km, but OpenStreetMap renders
   distances in miles under a non-metric locale. A correct "0.65 mi" scored FAIL for
   using the units the page displayed -- scoring the route, not the answer.
"""
from __future__ import annotations

import pytest

import benchmarks.realsite_board as board


def _c16(tasks):
    return next(t for t in tasks if t.n == "C16")


def test_raw_web_goal_names_the_route_the_ground_truth_measures():
    goal = _c16(board.apply_raw_web(board.build_tasks())).goal.lower()
    assert "london eye" in goal, goal
    assert "big ben" in goal, goal
    assert "trafalgar" not in goal, "the ground truth does not measure this route"


@pytest.mark.asyncio
async def test_a_distance_in_miles_is_accepted(monkeypatch):
    """OSM shows miles under a non-metric locale; that is still the right answer."""
    async def fake_truth():
        return 1.0408

    monkeypatch.setattr(board, "_c16_ground_truth_km", fake_truth)
    ok, evidence = await board.verify_c16(
        "The driving distance is about 0.65 mi, passing the London Eye.", {}
    )
    assert ok is True, evidence


@pytest.mark.asyncio
async def test_a_distance_in_km_is_still_accepted(monkeypatch):
    async def fake_truth():
        return 1.0408

    monkeypatch.setattr(board, "_c16_ground_truth_km", fake_truth)
    ok, evidence = await board.verify_c16("About 1.0 km, near the London Eye.", {})
    assert ok is True, evidence


@pytest.mark.asyncio
async def test_a_wrong_distance_still_fails(monkeypatch):
    async def fake_truth():
        return 1.0408

    monkeypatch.setattr(board, "_c16_ground_truth_km", fake_truth)
    ok, evidence = await board.verify_c16("The driving distance is 42 km.", {})
    assert ok is False, evidence


@pytest.mark.asyncio
async def test_no_distance_at_all_fails(monkeypatch):
    async def fake_truth():
        return 1.0408

    monkeypatch.setattr(board, "_c16_ground_truth_km", fake_truth)
    ok, _ = await board.verify_c16("I found the route but did not read a distance.", {})
    assert ok is False
