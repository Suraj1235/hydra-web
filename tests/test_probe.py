import json

from hydra_aci.probe import ProbeBudget, probe_site


def _capability(cap_id, source_type, *, confidence=0.9, side_effect="read", tool_name=None):
    return {
        "id": cap_id,
        "name": f"shop__{tool_name or cap_id}",
        "namespace": "shop.example",
        "description": cap_id,
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "source_type": source_type,
        "auth_required": False,
        "side_effect": side_effect,
        "confidence": confidence,
        "verifier": {"type": "none", "checks": []},
        "fallback_chain": [],
        "redaction_policy": {},
        "tool_name": tool_name or cap_id,
        "meta": {"identity": {"kind": source_type, "id": cap_id}},
    }


class _Sniffer:
    def __init__(self, endpoints):
        self._endpoints = endpoints

    def get_endpoints(self):
        return list(self._endpoints)


def test_probe_stops_when_structured_tool_available():
    direct = _capability("cap_api", "openapi", confidence=0.92, tool_name="listProducts")
    browser = _capability(
        "cap_browser",
        "browser_dom",
        confidence=0.8,
        side_effect="browser_mutation",
        tool_name="clickProducts",
    )
    session = {
        "capabilities": [direct, browser],
        "route_plan": {"route": direct, "ordered_capabilities": [direct, browser]},
    }

    result = probe_site(
        "https://shop.example/products?token=secret-canary",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )

    assert result.should_continue_browser is False
    assert result.stop_reason == "structured_match"
    assert result.discovered_capabilities[0]["meta"]["discovered_by"] == "probe"
    assert result.direct_capabilities == [result.discovered_capabilities[0]]
    assert "secret-canary" not in json.dumps(result.to_dict(), default=str)


def test_probe_respects_time_budget():
    session = {"capabilities": [], "route_plan": {"route": None}}

    result = probe_site(
        "https://shop.example",
        session,
        ProbeBudget(seconds=10, max_actions=20, max_requests=200),
        elapsed_seconds=10,
    )

    assert result.should_continue_browser is False
    assert result.stop_reason == "time_budget_exhausted"


def test_probe_respects_action_budget():
    session = {"capabilities": [], "route_plan": {"route": None}}

    result = probe_site(
        "https://shop.example",
        session,
        ProbeBudget(seconds=30, max_actions=2, max_requests=200),
        actions_attempted=2,
    )

    assert result.should_continue_browser is False
    assert result.stop_reason == "action_budget_exhausted"


def test_probe_respects_request_budget():
    session = {
        "capabilities": [],
        "route_plan": {"route": None},
        "sniffer": _Sniffer([{"path": "/a"}, {"path": "/b"}]),
    }

    result = probe_site(
        "https://shop.example",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=2),
    )

    assert result.should_continue_browser is False
    assert result.stop_reason == "request_budget_exhausted"
    assert result.requests_observed == 2


def test_probe_stops_on_h7_challenge():
    session = {
        "capabilities": [],
        "route_plan": {"route": None},
        "challenge_events": [{"type": "captcha", "status": "blocked"}],
    }

    result = probe_site(
        "https://shop.example",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )

    assert result.should_continue_browser is False
    assert result.stop_reason == "challenge_detected"


def test_probe_only_clicks_stable_a11y_targets():
    link = _capability("cap_link", "html_link", tool_name="navigateDocs")
    route = _capability("cap_route", "route_transition", tool_name="routeSettings")
    download = _capability("cap_download", "download", tool_name="downloadReport")
    form = _capability(
        "cap_form",
        "html_form",
        side_effect="browser_mutation",
        tool_name="submitForm",
    )
    button = _capability(
        "cap_button",
        "browser_dom",
        side_effect="browser_mutation",
        tool_name="clickMystery",
    )
    session = {
        "capabilities": [link, route, download, form, button],
        "route_plan": {"route": None},
    }

    result = probe_site(
        "https://shop.example",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )

    assert [candidate["tool_name"] for candidate in result.route_map["stable_action_candidates"]] == [
        "navigateDocs",
        "routeSettings",
        "downloadReport",
    ]
    assert result.should_continue_browser is True
    assert result.stop_reason == "continue_browser_probe"


def test_probe_records_replayable_trace_without_raw_target_secret():
    session = {"capabilities": [], "route_plan": {"route": None}}

    result = probe_site(
        "https://shop.example/dashboard?token=secret-canary",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )

    payload = result.to_dict()
    assert payload["replay_trace_id"].startswith("probe_")
    assert payload["trace"][0]["target_hash"]
    assert "secret-canary" not in json.dumps(payload, default=str)
