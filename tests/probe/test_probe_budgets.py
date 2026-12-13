"""Pure-decision tests for ``ProbeBudget`` (Task 8 Wave 0 contract).

Covers:

1. The existing budget fields (``seconds``, ``max_actions``, ``max_requests``,
   ``stop_on_structured_match``, ``min_goal_confidence``,
   ``min_structured_caps_to_skip``) and their default values.
2. The Wave-2 stop-condition fields Wave 0 added to ``ProbeBudget``
   (``max_policy_denials``, ``max_origin_escapes``, ``max_stalled_steps``,
   ``min_info_gain_ratio``) -- declared now so the Wave-2 loop owner can
   build against a stable shape, but not yet consumed by ``_stop_reason``
   (that lands in Wave 2). These tests only assert the dataclass accepts and
   stores them; they must keep passing unmodified once Wave 2 wires them in.
3. ``ProbeBudget`` is frozen (immutable) -- a probe run must never mutate its
   own budget mid-loop.
4. ``probe_site`` boundary behavior against the existing budget thresholds
   (``>=`` semantics for time/action/request budgets).
5. The ``xhr_fixture.FakePage`` feeding a real ``NetworkSniffer`` so
   ``probe_site``'s ``requests_observed`` count is sourced from H3's live
   listeners, not a hand-built dict -- this is how the fixture "feeds H3".
"""

from __future__ import annotations

import dataclasses

import pytest

from hydra_aci.heads.head3_sniffer import NetworkSniffer
from hydra_aci.probe import ProbeBudget, probe_site

from tests.probe.xhr_fixture import FakePage


# ---------------------------------------------------------------------------
# 1. Existing budget field defaults
# ---------------------------------------------------------------------------


class TestExistingBudgetDefaults:
    def test_default_values(self):
        budget = ProbeBudget()
        assert budget.seconds == 30.0
        assert budget.max_actions == 20
        assert budget.max_requests == 200
        assert budget.stop_on_structured_match is True
        assert budget.min_goal_confidence == 0.65
        assert budget.min_structured_caps_to_skip == 3

    def test_overrides_are_stored(self):
        budget = ProbeBudget(
            seconds=5.0,
            max_actions=1,
            max_requests=10,
            stop_on_structured_match=False,
            min_goal_confidence=0.9,
            min_structured_caps_to_skip=1,
        )
        assert budget.seconds == 5.0
        assert budget.max_actions == 1
        assert budget.max_requests == 10
        assert budget.stop_on_structured_match is False
        assert budget.min_goal_confidence == 0.9
        assert budget.min_structured_caps_to_skip == 1


# ---------------------------------------------------------------------------
# 2. Wave-2 stop-condition fields (contracts only; not yet wired into
#    _stop_reason -- see hydra_aci/probe.py's Wave-2 seam comment).
# ---------------------------------------------------------------------------


class TestWave2BudgetFields:
    def test_wave2_field_defaults(self):
        budget = ProbeBudget()
        assert budget.max_policy_denials == 1
        assert budget.max_origin_escapes == 0
        assert budget.max_stalled_steps == 3
        assert budget.min_info_gain_ratio == 0.0

    def test_wave2_field_overrides(self):
        budget = ProbeBudget(
            max_policy_denials=3,
            max_origin_escapes=2,
            max_stalled_steps=10,
            min_info_gain_ratio=0.25,
        )
        assert budget.max_policy_denials == 3
        assert budget.max_origin_escapes == 2
        assert budget.max_stalled_steps == 10
        assert budget.min_info_gain_ratio == 0.25

    def test_wave2_fields_do_not_change_existing_stop_decision(self):
        """Defaulting or overriding the Wave-2 fields must not change
        probe_site's current (Wave-0) decision behavior -- they are additive
        contracts for the Wave-2 loop, not yet consulted by _stop_reason."""

        session = {"capabilities": [], "route_plan": {"route": None}}
        lenient = ProbeBudget(max_policy_denials=99, max_origin_escapes=99)
        strict = ProbeBudget(max_policy_denials=0, max_origin_escapes=0)

        lenient_result = probe_site("https://example.com", session, lenient)
        strict_result = probe_site("https://example.com", session, strict)

        assert lenient_result.stop_reason == strict_result.stop_reason
        assert lenient_result.stop_reason == "continue_browser_probe"


# ---------------------------------------------------------------------------
# 3. Immutability
# ---------------------------------------------------------------------------


class TestBudgetIsFrozen:
    def test_budget_is_a_frozen_dataclass(self):
        assert dataclasses.is_dataclass(ProbeBudget)
        fields = {f.name for f in dataclasses.fields(ProbeBudget)}
        assert {
            "seconds",
            "max_actions",
            "max_requests",
            "stop_on_structured_match",
            "min_goal_confidence",
            "min_structured_caps_to_skip",
            "max_policy_denials",
            "max_origin_escapes",
            "max_stalled_steps",
            "min_info_gain_ratio",
        }.issubset(fields)

    def test_budget_raises_on_mutation(self):
        budget = ProbeBudget()
        with pytest.raises(dataclasses.FrozenInstanceError):
            budget.max_actions = 5


# ---------------------------------------------------------------------------
# 4. probe_site boundary behavior against existing thresholds
# ---------------------------------------------------------------------------


class TestProbeSiteBudgetBoundaries:
    def test_action_budget_exhausted_at_threshold(self):
        session = {"capabilities": [], "route_plan": {"route": None}}
        budget = ProbeBudget(max_actions=5)
        result = probe_site(
            "https://example.com", session, budget, actions_attempted=5
        )
        assert result.stop_reason == "action_budget_exhausted"
        assert result.should_continue_browser is False

    def test_action_budget_not_exhausted_below_threshold(self):
        session = {"capabilities": [], "route_plan": {"route": None}}
        budget = ProbeBudget(max_actions=5)
        result = probe_site(
            "https://example.com", session, budget, actions_attempted=4
        )
        assert result.stop_reason == "continue_browser_probe"
        assert result.should_continue_browser is True

    def test_time_budget_exhausted_at_threshold(self):
        session = {"capabilities": [], "route_plan": {"route": None}}
        budget = ProbeBudget(seconds=10.0)
        result = probe_site(
            "https://example.com", session, budget, elapsed_seconds=10.0
        )
        assert result.stop_reason == "time_budget_exhausted"

    def test_request_budget_exhausted_at_threshold(self):
        session = {"capabilities": [], "route_plan": {"route": None}}
        budget = ProbeBudget(max_requests=2)
        result = probe_site(
            "https://example.com", session, budget, requests_observed=2
        )
        assert result.stop_reason == "request_budget_exhausted"

    def test_request_budget_not_exhausted_below_threshold(self):
        session = {"capabilities": [], "route_plan": {"route": None}}
        budget = ProbeBudget(max_requests=2)
        result = probe_site(
            "https://example.com", session, budget, requests_observed=1
        )
        assert result.stop_reason == "continue_browser_probe"


# ---------------------------------------------------------------------------
# 5. xhr_fixture.FakePage feeding H3's live listeners into probe_site's
#    request-budget accounting -- this is how the fixture "feeds H3".
# ---------------------------------------------------------------------------


class TestFakePageFeedsH3IntoProbeSite:
    @pytest.mark.asyncio
    async def test_fake_spa_xhr_observation_counts_toward_request_budget(self):
        sniffer = NetworkSniffer()
        page = FakePage(url="https://spa.example/app")
        # Production code attaches H3 exactly this way (head3_sniffer.py:320).
        sniffer.attach(page)

        # No real browser: the fake SPA page fires a GET /api/products XHR
        # directly into the listeners sniffer.attach() registered.
        await page.fire_get_json(
            "https://spa.example/api/products",
            {"items": [{"id": 1, "name": "Widget"}]},
        )

        session = {
            "capabilities": [],
            "route_plan": {"route": None},
            "sniffer": sniffer,
        }
        # max_requests=1 so the single observed XHR call exhausts the budget,
        # proving probe_site's request count is sourced from H3's sniffer
        # (via _observed_endpoints -> sniffer.get_endpoints()), not a
        # hand-supplied override.
        budget = ProbeBudget(max_requests=1)
        result = probe_site("https://spa.example/app", session, budget)

        assert len(result.observed_endpoints) == 1
        observed = result.observed_endpoints[0]
        assert observed["method"] == "GET"
        assert observed["path"] == "/api/products"
        assert observed["response"]["status"] == 200
        assert result.stop_reason == "request_budget_exhausted"

    @pytest.mark.asyncio
    async def test_fake_spa_below_request_budget_continues(self):
        sniffer = NetworkSniffer()
        page = FakePage()
        sniffer.attach(page)

        await page.fire_get_json(
            "https://spa.example/api/products", {"items": []}
        )

        session = {
            "capabilities": [],
            "route_plan": {"route": None},
            "sniffer": sniffer,
        }
        budget = ProbeBudget(max_requests=5)
        result = probe_site("https://spa.example/app", session, budget)

        assert result.requests_observed == 1
        assert result.stop_reason == "continue_browser_probe"
