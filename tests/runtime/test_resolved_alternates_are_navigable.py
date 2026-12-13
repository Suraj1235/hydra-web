"""Destinations Hydra itself resolved must be navigable from the session it mounted.

Live, the flight compare goal finally mounted a real browser and then failed FOUR
navigations in a row:

    1. navigate  failed  https://www.ixigo.com/search/result/flight?...
    4. navigate  failed  https://www.cleartrip.com/flights/results?...
    5. navigate  failed  https://flight.yatra.com/air-search-ui/...
    6. navigate  failed  https://flight.easemytrip.com/FlightList/...
    -> status=pending_human, no answer

Cause: `kernel.create_session` scopes a session to a SINGLE origin --
`allowed_origins or (_origin_for_target(target),)` -- so every alternate platform is
cross-origin and refused. The resolver had picked those exact destinations for this
goal, and the session then forbade visiting them.

This does NOT widen egress generally: only the destinations the resolver itself
selected for THIS goal are added, and nothing else changes.
"""
from __future__ import annotations

import importlib

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


def test_alternate_origins_are_added_to_the_session():
    session = {"allowed_origins": ("https://a.example",)}
    orch._permit_resolved_destinations(
        session, ["https://b.example/deep/path?x=1", "https://c.example/y"]
    )
    assert set(session["allowed_origins"]) == {
        "https://a.example", "https://b.example", "https://c.example",
    }


def test_only_the_origin_is_added_not_the_path():
    session = {"allowed_origins": ("https://a.example",)}
    orch._permit_resolved_destinations(session, ["https://b.example/deep/path?q=1"])
    assert "https://b.example" in session["allowed_origins"]
    assert not any("/deep" in o for o in session["allowed_origins"])


def test_duplicates_are_not_added_twice():
    session = {"allowed_origins": ("https://a.example",)}
    orch._permit_resolved_destinations(session, ["https://a.example/x", "https://a.example/y"])
    assert list(session["allowed_origins"]).count("https://a.example") == 1


def test_no_alternates_leaves_the_session_untouched():
    session = {"allowed_origins": ("https://a.example",)}
    orch._permit_resolved_destinations(session, [])
    assert session["allowed_origins"] == ("https://a.example",)
    orch._permit_resolved_destinations(session, None)
    assert session["allowed_origins"] == ("https://a.example",)


def test_a_session_without_allowed_origins_is_not_given_any():
    """If the session never restricted origins, do not invent a restriction."""
    session: dict = {}
    orch._permit_resolved_destinations(session, ["https://b.example/x"])
    assert "allowed_origins" not in session or session["allowed_origins"] is None


def test_malformed_urls_are_ignored():
    session = {"allowed_origins": ("https://a.example",)}
    orch._permit_resolved_destinations(session, ["not-a-url", "", None, "https://b.example/x"])
    assert set(session["allowed_origins"]) == {"https://a.example", "https://b.example"}
