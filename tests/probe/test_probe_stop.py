"""Pure-decision tests for ``hydra_aci.probe._stop_reason``.

``_stop_reason`` is the single choke point ``probe_site`` (and, later, the
Wave-2 ``run_probe_loop``) calls to decide whether a mounted session should
keep browser-probing. These tests exercise it directly -- branch by branch
and in combination -- to lock down precedence before Wave 2 adds the
policy-denied / origin-escape / info-gain-stall conditions on top.

Precedence under test (first match wins, per hydra_aci/probe.py:197-216):

    1. challenge_detected
    2. elapsed_seconds >= budget.seconds
    3. actions_attempted >= budget.max_actions
    4. requests_observed >= budget.max_requests
    5. stop_on_structured_match and route is a direct-capability match
    6. continue_browser_probe
"""

from __future__ import annotations

from hydra_aci.probe import ProbeBudget, _stop_reason, probe_site


def _stop(
    *,
    route=None,
    budget=None,
    elapsed_seconds=0.0,
    actions_attempted=0,
    requests_observed=0,
    challenge_detected=False,
):
    return _stop_reason(
        route=route,
        budget=budget or ProbeBudget(),
        elapsed_seconds=elapsed_seconds,
        actions_attempted=actions_attempted,
        requests_observed=requests_observed,
        challenge_detected=challenge_detected,
    )


# ---------------------------------------------------------------------------
# Individual branches
# ---------------------------------------------------------------------------


class TestIndividualStopBranches:
    def test_continue_when_nothing_triggers(self):
        assert _stop() == "continue_browser_probe"

    def test_challenge_detected_wins(self):
        assert _stop(challenge_detected=True) == "challenge_detected"

    def test_time_budget_exhausted(self):
        budget = ProbeBudget(seconds=10.0)
        assert _stop(budget=budget, elapsed_seconds=10.0) == "time_budget_exhausted"
        assert _stop(budget=budget, elapsed_seconds=15.0) == "time_budget_exhausted"

    def test_time_budget_not_exhausted_just_below(self):
        budget = ProbeBudget(seconds=10.0)
        assert _stop(budget=budget, elapsed_seconds=9.99) == "continue_browser_probe"

    def test_action_budget_exhausted(self):
        budget = ProbeBudget(max_actions=3)
        assert _stop(budget=budget, actions_attempted=3) == "action_budget_exhausted"
        assert _stop(budget=budget, actions_attempted=4) == "action_budget_exhausted"

    def test_action_budget_not_exhausted_just_below(self):
        budget = ProbeBudget(max_actions=3)
        assert _stop(budget=budget, actions_attempted=2) == "continue_browser_probe"

    def test_request_budget_exhausted(self):
        budget = ProbeBudget(max_requests=50)
        assert _stop(budget=budget, requests_observed=50) == "request_budget_exhausted"

    def test_request_budget_not_exhausted_just_below(self):
        budget = ProbeBudget(max_requests=50)
        assert _stop(budget=budget, requests_observed=49) == "continue_browser_probe"


# ---------------------------------------------------------------------------
# Structured-match branch
# ---------------------------------------------------------------------------


class TestStructuredMatchBranch:
    def test_structured_match_when_route_is_direct_and_confident(self):
        route = {"source_type": "openapi", "confidence": 0.9}
        budget = ProbeBudget(min_goal_confidence=0.65)
        assert _stop(route=route, budget=budget) == "structured_match"

    def test_no_structured_match_when_confidence_too_low(self):
        route = {"source_type": "openapi", "confidence": 0.5}
        budget = ProbeBudget(min_goal_confidence=0.65)
        assert _stop(route=route, budget=budget) == "continue_browser_probe"

    def test_no_structured_match_when_route_not_direct_capability(self):
        route = {"source_type": "browser_action", "confidence": 0.99}
        assert _stop(route=route) == "continue_browser_probe"

    def test_no_structured_match_when_route_is_none(self):
        assert _stop(route=None) == "continue_browser_probe"

    def test_structured_match_disabled_by_budget_flag(self):
        route = {"source_type": "openapi", "confidence": 0.99}
        budget = ProbeBudget(stop_on_structured_match=False)
        assert _stop(route=route, budget=budget) == "continue_browser_probe"

    def test_read_only_html_link_counts_as_direct_capability(self):
        route = {"source_type": "html_link", "side_effect": "read", "confidence": 0.9}
        assert _stop(route=route) == "structured_match"

    def test_mutating_html_link_does_not_count_as_direct_capability(self):
        route = {"source_type": "html_link", "side_effect": "write", "confidence": 0.9}
        assert _stop(route=route) == "continue_browser_probe"


# ---------------------------------------------------------------------------
# Precedence combinations
# ---------------------------------------------------------------------------


class TestStopReasonPrecedence:
    def test_challenge_beats_time_and_action_and_request_budgets(self):
        budget = ProbeBudget(seconds=1.0, max_actions=1, max_requests=1)
        result = _stop(
            budget=budget,
            elapsed_seconds=999.0,
            actions_attempted=999,
            requests_observed=999,
            challenge_detected=True,
        )
        assert result == "challenge_detected"

    def test_time_beats_action_and_request_budgets(self):
        budget = ProbeBudget(seconds=1.0, max_actions=1, max_requests=1)
        result = _stop(
            budget=budget,
            elapsed_seconds=1.0,
            actions_attempted=999,
            requests_observed=999,
        )
        assert result == "time_budget_exhausted"

    def test_action_beats_request_budget(self):
        budget = ProbeBudget(seconds=999.0, max_actions=1, max_requests=1)
        result = _stop(
            budget=budget,
            elapsed_seconds=0.0,
            actions_attempted=1,
            requests_observed=999,
        )
        assert result == "action_budget_exhausted"

    def test_request_budget_beats_structured_match(self):
        route = {"source_type": "openapi", "confidence": 0.99}
        budget = ProbeBudget(
            seconds=999.0, max_actions=999, max_requests=1, min_goal_confidence=0.1
        )
        result = _stop(
            route=route,
            budget=budget,
            requests_observed=1,
        )
        assert result == "request_budget_exhausted"


# ---------------------------------------------------------------------------
# End-to-end through probe_site (public API), not just _stop_reason directly.
# ---------------------------------------------------------------------------


class TestProbeSiteStopReasonEndToEnd:
    def test_structured_match_via_probe_site_route_plan(self):
        session = {
            "capabilities": [],
            "route_plan": {
                "route": {
                    "id": "cap_products_api",
                    "source_type": "openapi",
                    "confidence": 0.95,
                }
            },
        }
        result = probe_site("https://example.com", session, ProbeBudget())
        assert result.stop_reason == "structured_match"
        assert result.should_continue_browser is False
        assert result.route_map["route"]["id"] == "cap_products_api"

    def test_continue_browser_probe_via_probe_site_when_no_route(self):
        session = {"capabilities": [], "route_plan": {"route": None}}
        result = probe_site("https://example.com", session, ProbeBudget())
        assert result.stop_reason == "continue_browser_probe"
        assert result.should_continue_browser is True

    def test_replay_trace_id_is_stable_hash_of_url_not_raw_url(self):
        session = {"capabilities": [], "route_plan": {"route": None}}
        result = probe_site("https://secret-internal-host.example/x", session, ProbeBudget())
        assert result.replay_trace_id.startswith("probe_")
        assert "secret-internal-host" not in result.replay_trace_id
