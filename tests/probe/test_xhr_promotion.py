"""Task 8 Wave 2 seam tests: the H3 auth-handle capture, the H7 challenge
bridge, and the end-to-end observed-XHR promotion gate inside
``hydra_aci.probe.run_probe_loop``.

These exercise the "small head-seam edits" the Wave-2 loop owner made:

- H3's ``to_api_tools()``/``NetworkSniffer.auth_header_names`` no longer
  always reports ``header_params: []`` -- auth-shaped header *names* (never
  values, which stay scrubbed) are now surfaced, and an unbound auth
  requirement blocks promotion until an H6 opaque handle is resolved.
- H7's ``detect_challenge(page) -> Optional[str]`` is bridged into
  ``session["challenge_events"]``, the list ``hydra_aci.probe.
  _challenge_detected`` already consumes.
- ``hydra_aci.probe.promotion_gate`` is the single choke point: schema
  present, auth bound-or-absent, origin-scoped, verifier-passed.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from hydra_aci.heads.head3_sniffer import NetworkSniffer, auth_header_names
from hydra_aci.probe import ProbeBudget, run_probe_loop
from hydra_aci.verifier import CompiledCapabilityVerifier

from tests.probe.xhr_fixture import FakePage


# ---------------------------------------------------------------------------
# H3: auth-shaped header names surfaced, values never touched
# ---------------------------------------------------------------------------


def test_auth_header_names_reports_names_never_values():
    headers = {
        "Authorization": "Bearer super-secret-token",
        "X-Api-Key": "sk_live_abc123",
        "Accept": "application/json",
    }
    names = auth_header_names(headers)
    assert names == ["Authorization", "X-Api-Key"]
    # No captured name's value leaks into the returned list.
    for name in names:
        assert "secret" not in name.lower()
        assert "sk_live" not in name


def test_auth_header_names_empty_when_no_sensitive_headers():
    assert auth_header_names({"Accept": "application/json"}) == []
    assert auth_header_names(None) == []
    assert auth_header_names({}) == []


async def _observe_authed_endpoint(sniffer: NetworkSniffer, page: FakePage) -> None:
    await page.fire_xhr(
        "GET",
        "https://shop.example/api/orders",
        request_headers={"Authorization": "Bearer [SCRUBBED-AT-SOURCE]"},
        response_body={"orders": [{"id": 1}]},
    )


def test_to_api_tools_surfaces_auth_header_params_and_never_inlines_a_handle():
    import asyncio

    sniffer = NetworkSniffer()
    page = FakePage()
    sniffer.attach(page)
    asyncio.run(_observe_authed_endpoint(sniffer, page))

    tools = sniffer.to_api_tools()
    assert len(tools) == 1
    meta = tools[0]["meta"]
    assert meta["header_params"] == ["Authorization"]
    assert meta["auth_required"] is True
    # H3 only ever reports that auth is required -- binding a real handle
    # (never an inline secret) is the probe loop's job, not H3's.
    assert meta["auth_handle"] is None


# ---------------------------------------------------------------------------
# H7 bridge: detect_challenge(page) -> session["challenge_events"]
# ---------------------------------------------------------------------------


class _StubChallengeRouter:
    def __init__(self, challenge_type: Optional[str]):
        self._challenge_type = challenge_type
        self.calls = 0

    async def detect_challenge(self, page: Any) -> Optional[str]:
        self.calls += 1
        return self._challenge_type


def test_run_probe_loop_stops_when_h7_bridge_reports_a_challenge():
    router = _StubChallengeRouter("recaptcha")
    page = FakePage(url="https://shop.example/products")
    session = {
        "capabilities": [],
        "route_plan": {"route": None},
        "page": page,
        "challenge_router": router,
        "_probe_navigate": lambda: page.fire_get_json(
            "https://shop.example/api/products", {"items": []}
        ),
    }

    result = run_probe_loop(
        "https://shop.example/products",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )

    assert result.stop_reason == "challenge_detected"
    assert router.calls >= 1
    assert session["challenge_events"], "H7's detection must land in session['challenge_events']"
    assert session["challenge_events"][0]["type"] == "recaptcha"


def test_run_probe_loop_does_not_stop_on_challenge_when_none_detected():
    router = _StubChallengeRouter(None)
    page = FakePage(url="https://shop.example/products")
    session = {
        "capabilities": [],
        "route_plan": {"route": None},
        "page": page,
        "challenge_router": router,
        "_probe_navigate": lambda: page.fire_get_json(
            "https://shop.example/api/products", {"items": [{"id": 1}]}
        ),
    }

    result = run_probe_loop(
        "https://shop.example/products",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )

    assert result.stop_reason != "challenge_detected"
    assert router.calls >= 1


# ---------------------------------------------------------------------------
# End-to-end: an auth-required observed XHR is refused until an H6 handle
# is resolvable, then promoted once the session's vault provides one.
# ---------------------------------------------------------------------------


class _FakeExecutor:
    def __init__(self, content: str):
        self._content = content

    async def execute(self, page, meta, arguments, session_id):
        return {"success": True, "status_code": 200, "content": self._content}


class _StubVault:
    """Minimal H6-shaped double: only ever answers ``is_secret_allowed``."""

    def __init__(self, allowed_keys):
        self._allowed = set(allowed_keys)

    def is_secret_allowed(self, key_name: str, *, url: Optional[str] = None) -> bool:
        return key_name in self._allowed


def _session_with_authed_xhr(page: FakePage) -> Dict[str, Any]:
    return {
        "capabilities": [],
        "route_plan": {"route": None},
        "page": page,
        "_probe_navigate": lambda: page.fire_xhr(
            "GET",
            "https://shop.example/api/orders",
            request_headers={"Authorization": "Bearer [SCRUBBED]"},
            response_body={"orders": [{"id": 1}]},
        ),
    }


def test_auth_required_xhr_is_not_promoted_without_a_bound_handle():
    page = FakePage(url="https://shop.example/app")
    session = _session_with_authed_xhr(page)

    result = run_probe_loop(
        "https://shop.example/app",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200, max_stalled_steps=1),
        verifier=CompiledCapabilityVerifier(),
        executor=_FakeExecutor('{"orders": [{"id": 1}]}'),
    )

    assert not any(
        cap.get("source_type") == "observed_xhr" for cap in result.direct_capabilities
    )


def test_auth_required_xhr_is_promoted_once_vault_resolves_a_handle():
    page = FakePage(url="https://shop.example/app")
    session = _session_with_authed_xhr(page)
    session["vault"] = _StubVault({"probe_auth::shop.example::authorization"})

    result = run_probe_loop(
        "https://shop.example/app",
        session,
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
        verifier=CompiledCapabilityVerifier(),
        executor=_FakeExecutor('{"orders": [{"id": 1}]}'),
    )

    direct_xhr = [
        cap for cap in result.direct_capabilities if cap.get("source_type") == "observed_xhr"
    ]
    assert direct_xhr
    assert direct_xhr[0]["meta"]["auth_required"] is True
    assert direct_xhr[0]["meta"]["auth_handle"] == {
        "header": "Authorization",
        "vault_key": "probe_auth::shop.example::authorization",
    }
    # Never an inline secret value anywhere on the promoted capability.
    assert "Bearer" not in str(direct_xhr[0])
