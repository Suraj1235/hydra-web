"""Destination ranking must know what KIND of data a destination carries.

`_candidate_score` ranks a destination on lexical overlap and then on trust /
auth / safety / confidence / verifier. Nothing in that ladder asks the only
question that decides whether a destination can answer the goal at all: does it
carry the KIND of value being sought -- a price, a schedule, a version, a count?

So a destination that merely SHARES WORDS with the goal outranks one that
actually holds the answer. Measured live: a timetable site carrying zero fares
was ranked above fare-carrying sites for a fare goal, mounted, and the run spent
itself reading departure times.

The capability is general and has nothing to do with fares: rank a destination by
whether it carries the kind of value the goal seeks. The goal-side vocabulary is
NOT re-invented here -- `hydra_aci.text_scoring.goal_value_types` already names
the value kinds (the same ones `retain_value_lines` keeps out of a page), and the
destination side is keyed on exactly those names so the two can never drift.

Placement invariants pinned below, each of which a wrong implementation breaks:
  * bonus-only, never a penalty -- `search_backends.discover` DELETES any
    candidate whose `_fit_score` is <= 0, so folding this into fit would turn a
    wrong-kind destination into no destination at all;
  * title + url only -- a `snippet` is attacker-authored discovery metadata and
    `intent_tags` is, for session/memory/mcp candidates, the goal's own words
    echoed back, so either one would let a destination claim a kind it lacks;
  * a tier BELOW lexical fit and ABOVE trust;
  * exactly zero for a goal that implies no value kind.
"""
from __future__ import annotations

import asyncio
import time

from hydra_aci.capabilities import TrustLevel
from hydra_aci.runtime import search_backends as sb
from hydra_aci.runtime.target_resolver import (
    DestinationCandidate,
    _candidate_score,
    _fit_score,
    _rank,
    parse_goal,
)
from hydra_aci.side_effects import SideEffect
from hydra_aci.text_scoring import goal_value_types


# A fare/price goal and a version goal: two unrelated shapes, one capability.
PRICE_GOAL = "Find the cheapest Alpha to Beta fare and state the price you actually see."
VERSION_GOAL = "What is the latest stable version of the Foobar toolkit?"
# CHANGED, deliberately. This was "what is the current time in Tokyo", which was
# only kind-LESS because a clock time was not one of the recognised kinds. It is
# now `["time"]` -- see tests/test_a_clock_time_is_a_value_kind.py, added because
# a live time goal returned the EMPTY STRING three passes running with every
# kind-aware mechanism silently switched off. A goal genuinely implying no typed
# value is needed here instead, and a policy question is one.
NO_KIND_GOAL = "what is the refund policy for annual plans"
# Names its value kind with a domain word only -- never the generic word "price".
DOMAIN_WORD_GOAL = "Find the cheapest fare from Alpha to Beta and say which platform showed it."


def _cand(candidate_id: str, url: str, title: str, **overrides) -> DestinationCandidate:
    base = dict(
        schema_version="1",
        candidate_id=candidate_id,
        url=url,
        origin=overrides.pop("origin", url.split("/")[0] + "//" + url.split("/")[2]),
        title=title,
        snippet=overrides.pop("snippet", ""),
        source="public_discovery",
        trust=overrides.pop("trust", TrustLevel.DISCOVERED),
        side_effect=overrides.pop("side_effect", SideEffect.READ_ONLY),
        auth_available=overrides.pop("auth_available", False),
        capability_confidence=overrides.pop("capability_confidence", 0.4),
        verifier_available=overrides.pop("verifier_available", False),
        latency_estimate_ms=overrides.pop("latency_estimate_ms", 100.0),
        cost_estimate=None,
        retrieved_at=time.time(),
        provenance_digest=f"sha256:{candidate_id}",
        intent_tags=overrides.pop("intent_tags", ()),
    )
    base.update(overrides)
    return DestinationCandidate(**base)


# --- anchors: this test isolates the data-kind term, nothing else -------------


def test_the_goal_side_vocabulary_is_the_existing_shared_one():
    """No second vocabulary: the kinds come from `text_scoring.goal_value_types`,
    the same table the read path uses to retain a typed value line."""
    assert goal_value_types(PRICE_GOAL) == ["price"]
    assert goal_value_types(VERSION_GOAL) == ["version"]
    assert goal_value_types(NO_KIND_GOAL) == []


def test_a_kind_named_by_a_domain_word_is_still_that_kind():
    """Goals name a value kind with the word their domain uses -- a fare, a
    tariff, the cheapest one -- not the dictionary word "price". A kind detector
    that only knows the dictionary word reports no kind at all, and every
    kind-aware behaviour downstream (this ranking term, and the read path's
    typed value-line retention) silently switches off."""
    assert goal_value_types(DOMAIN_WORD_GOAL) == ["price"]
    assert goal_value_types("which laptop is cheaper") == ["price"]
    # ... without dragging in goals that merely transact.
    assert goal_value_types("log in and check out") == []


def test_the_two_fare_destinations_have_identical_lexical_fit():
    """Anchor for the test below: whatever flips the ranking cannot be word
    overlap, because word overlap is tied."""
    parsed = parse_goal(PRICE_GOAL)
    timetable, fares = _fare_pair()
    assert _fit_score(timetable, parsed) == _fit_score(fares, parsed)


# --- the defect ---------------------------------------------------------------


def _fare_pair() -> tuple[DestinationCandidate, DestinationCandidate]:
    # The wrong-kind destination is strictly BETTER on every tier below fit --
    # verified trust, auth, full confidence, a verifier, lower latency -- so only
    # a term that knows it carries no fares can put the fare site first.
    timetable = _cand(
        "cand_aaa_timetable",
        "https://schedules.example/alpha-beta-timetable",
        "Alpha Beta timetable",
        trust=TrustLevel.VERIFIED,
        auth_available=True,
        capability_confidence=1.0,
        verifier_available=True,
        latency_estimate_ms=0.0,
    )
    fares = _cand(
        "cand_zzz_fares",
        "https://tickets.example/alpha-beta-fares",
        "Alpha Beta fares",
    )
    return timetable, fares


def test_a_fare_goal_ranks_the_destination_that_carries_fares_first():
    parsed = parse_goal(PRICE_GOAL)
    timetable, fares = _fare_pair()

    ranked = _rank((timetable, fares), parsed)

    assert ranked[0].candidate_id == "cand_zzz_fares", (
        "a timetable site carrying zero fares outranked a fare site for a fare "
        "goal -- ranking never asks what KIND of value a destination carries"
    )


def test_a_version_goal_ranks_the_destination_that_carries_versions_first():
    """Generality: a different value kind, and the wrong-kind destination is the
    price page this time. The same term must decide both."""
    parsed = parse_goal(VERSION_GOAL)
    pricing = _cand(
        "cand_aaa_pricing",
        "https://store.example/foobar-toolkit-pricing",
        "Foobar toolkit pricing",
        trust=TrustLevel.VERIFIED,
        auth_available=True,
        capability_confidence=1.0,
        verifier_available=True,
        latency_estimate_ms=0.0,
    )
    releases = _cand(
        "cand_zzz_releases",
        "https://downloads.example/foobar-toolkit-changelog",
        "Foobar toolkit releases",
    )
    assert _fit_score(pricing, parsed) == _fit_score(releases, parsed)

    ranked = _rank((pricing, releases), parsed)

    assert ranked[0].candidate_id == "cand_zzz_releases", (
        "a pricing page outranked the releases page for a version goal"
    )


def test_a_small_word_overlap_lead_does_not_save_a_wrong_kind_destination():
    """The tier's whole point: sharing a few more of the goal's words than the
    destination that actually holds the answer must not be enough. The kind term
    is a quarter of the fit tier, so it overturns a fit gap narrower than 0.25 --
    and (see below) never a wider one."""
    parsed = parse_goal(DOMAIN_WORD_GOAL)
    timetable = _cand(
        "cand_aaa_timetable",
        "https://schedules.example/alpha-beta",
        "Alpha to Beta flight schedule and timetable",
    )
    fares = _cand("cand_zzz_fares", "https://tickets.example/beta", "Beta fares")
    gap = _fit_score(timetable, parsed) - _fit_score(fares, parsed)
    assert 0.0 < gap < 0.25

    ranked = _rank((timetable, fares), parsed)

    assert ranked[0].candidate_id == "cand_zzz_fares"


# --- what may NOT be used as evidence that a destination carries a kind -------


def test_a_snippet_cannot_claim_a_kind_the_destination_does_not_carry():
    """`snippet` is untrusted, attacker-authored discovery text -- already barred
    from `_fit_score` for that reason. It must not become a back door here."""
    parsed = parse_goal(PRICE_GOAL)
    snippet_only = _cand(
        "cand_aaa_snippet",
        "https://schedules.example/alpha-beta-timetable",
        "Alpha Beta timetable",
        snippet="cheapest fare price ticket booking checkout deals buy",
        trust=TrustLevel.VERIFIED,
    )
    real_carrier = _cand(
        "cand_zzz_fares",
        "https://tickets.example/alpha-beta-fares",
        "Alpha Beta fares",
    )

    ranked = _rank((snippet_only, real_carrier), parsed)

    assert ranked[0].candidate_id == "cand_zzz_fares"


def test_intent_tags_cannot_claim_a_kind_the_destination_does_not_carry():
    """Session/H8/MCP candidates are built with `intent_tags=goal_parse.entities`
    -- the goal's own words. Scoring them as destination-side evidence would hand
    every remembered destination a free match on the goal it is being ranked for."""
    parsed = parse_goal(PRICE_GOAL)
    echoed = _cand(
        "cand_aaa_echo",
        "https://schedules.example/alpha-beta",
        "Alpha Beta listing",
        intent_tags=("ticket", "booking", "checkout"),
        trust=TrustLevel.VERIFIED,
    )
    real_carrier = _cand(
        "cand_zzz_fares",
        "https://tickets.example/alpha-beta",
        "Alpha Beta fares",
    )
    assert _fit_score(echoed, parsed) == _fit_score(real_carrier, parsed)

    ranked = _rank((echoed, real_carrier), parsed)

    assert ranked[0].candidate_id == "cand_zzz_fares"


# --- placement invariants (green before and after; they pin the tier) ---------


def test_a_goal_with_no_value_kind_scores_exactly_zero_for_the_new_term():
    """Real discovery pins a specific top host for the current-time goal. A goal
    that implies no value kind must leave ranking bit-for-bit as it was."""
    parsed = parse_goal(NO_KIND_GOAL)
    a = _cand("cand_a", "https://a.example/fares-price-booking", "Fares price booking")
    b = _cand("cand_b", "https://b.example/plain", "Plain")

    assert _candidate_score(a, parsed) == _candidate_score(b, parsed)


def test_lexical_fit_still_outranks_the_data_kind_term():
    """The new term is a tier BELOW fit: a candidate that matches materially more
    of the goal still wins even though it carries the wrong kind."""
    parsed = parse_goal("state the price of widgetron")
    assert goal_value_types("state the price of widgetron") == ["price"]
    # 2 of 3 entities, carries no price
    better_fit = _cand("cand_a", "https://wiki.example/widgetron", "Widgetron state")
    # 1 of 3 entities, carries prices
    right_kind = _cand("cand_b", "https://shop.example/widgetron", "Widgetron fares")
    assert _fit_score(better_fit, parsed) > _fit_score(right_kind, parsed)

    ranked = _rank((right_kind, better_fit), parsed)

    assert ranked[0].candidate_id == "cand_a"


def test_the_discovery_relevance_floor_is_untouched(monkeypatch):
    """`discover` drops every candidate whose `_fit_score` is <= 0. The kind term
    is additive and bonus-only, so a relevant destination that carries the wrong
    kind is still a destination -- never deleted, never scored below zero."""
    parsed = parse_goal(PRICE_GOAL)
    wrong_kind_but_relevant = _cand(
        "cand_a", "https://schedules.example/x", "Alpha Beta timetable"
    )

    async def _none(*args, **kwargs):
        return ()

    async def _one(goal_parse):
        return (wrong_kind_but_relevant,)

    monkeypatch.setattr(sb, "_well_known_directory_backend", _none)
    monkeypatch.setattr(sb, "_duckduckgo_html_backend", _one)
    monkeypatch.setattr(sb, "_wikipedia_opensearch_backend", _none)
    monkeypatch.setattr(sb, "_searxng_backend", _none)
    found = asyncio.run(sb.discover(parsed, sdk=None, deadline_seconds=2.0))

    assert _fit_score(wrong_kind_but_relevant, parsed) > 0.0
    assert [c.candidate_id for c in found] == ["cand_a"]
