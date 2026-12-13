"""Asking "which ONE did you mean?" contradicts a goal that asked for several.

Found by running a real use case: "Find the cheapest Air India flight from Vizag to
Delhi on 30 August 2026. Check more than one booking platform, compare the fares...
Do NOT book anything."

Live, that returned status=no_tools_executed, stop_reason=needs_clarification, in
4.4s with zero steps and no browser. Discovery had worked perfectly -- five good
candidates (travelocity, flightconnections, goibibo, kayak, directflights) -- but:

  * the words "booking platform" set side_effect_hint = FINANCIAL, even though the
    goal explicitly says do NOT book; and
  * _is_ambiguous_consequential then fired because the top two candidates sat inside
    the tie band, and asked the user to choose ONE destination.

The goal had already said `wants_multi_destination=True`. Demanding a single choice
from a goal that asked to compare several is incoherent -- and it stops the run dead
before a single step.
"""
from __future__ import annotations

from hydra_aci.runtime.target_resolver import (
    _is_ambiguous_consequential,
    parse_goal,
)


FLIGHT_GOAL = (
    "Find the cheapest Air India flight from Visakhapatnam (Vizag, VTZ) to Delhi "
    "(DEL) on 30 August 2026. Check more than one booking platform, compare the "
    "fares you actually see, and state the cheapest total price you found, the "
    "platform you found it on, and the flight number. Do NOT book anything."
)


class _Cand:
    """Minimal stand-in with the fields _candidate_score reads."""

    def __init__(self, url: str, origin: str) -> None:
        self.url = url
        self.origin = origin
        self.title = url
        self.snippet = ""
        self.source = "public_discovery"
        self.trust = "discovered"
        self.side_effect = "financial"
        self.auth_available = False
        self.capability_confidence = 0.35
        self.verifier_available = False
        self.latency_estimate_ms = 300.0
        self.cost_estimate = None
        self.intent_tags = ()


def test_the_real_flight_goal_wants_several_destinations():
    """Anchor: the parse really does ask for more than one."""
    parsed = parse_goal(FLIGHT_GOAL)
    assert parsed.wants_multi_destination is True
    # This used to assert "financial" -- the misclassification described in this
    # file's own docstring, pinned as an anchor while the fix lived downstream in
    # the ambiguity gate. The classifier itself now reads "Do NOT book anything"
    # as the negation it is, so the goal is no longer consequential at the
    # source. The gate below stays as defence in depth and is unchanged.
    assert str(parsed.side_effect_hint.value) != "financial"


def test_a_multi_destination_goal_is_never_ambiguous():
    parsed = parse_goal(FLIGHT_GOAL)
    ranked = (
        _Cand("https://www.travelocity.com/x", "https://www.travelocity.com"),
        _Cand("https://www.goibibo.com/y", "https://www.goibibo.com"),
    )
    assert _is_ambiguous_consequential(parsed, ranked) is False, (
        "asked which ONE destination was meant, on a goal that explicitly asked to "
        "compare across several"
    )


def test_a_single_destination_consequential_goal_can_still_clarify():
    """The guard must stay narrow -- genuine one-target ambiguity still asks."""
    parsed = parse_goal("buy the cheapest ticket")
    assert parsed.wants_multi_destination is False
    ranked = (
        _Cand("https://shop-a.example/x", "https://shop-a.example"),
        _Cand("https://shop-b.example/y", "https://shop-b.example"),
    )
    assert _is_ambiguous_consequential(parsed, ranked) is True
