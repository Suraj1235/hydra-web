"""Integration-shaped hermetic tests: HydraOrchestrator.run(goal, target=None)
end-to-end through the Task 2 TargetResolver wiring (plan.md L1183-1230).

Real ``HydraSDK()`` + real ``KnowledgeArchive``/``MCPAppBridge`` (hermetic
tmp-path db via the repo's ``HYDRA_ARCHIVE_DB``-pinning conftest fixture);
``mount``/``_agent_loop`` (the actual browser/agent pipeline) are always
mocked out, and ``search_backends.discover`` is monkeypatched per-scenario --
so no real network or browser is ever touched, and the local Flask refapp is
never used, per the real-site mandate (hermetic tests are the regression
net, not acceptance proof).
"""

from __future__ import annotations

import importlib
import time
from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime import search_backends
from hydra_aci.runtime.run_contract import RunStatus
from hydra_aci.runtime.target_resolver import DestinationCandidate
from hydra_aci.sdk import HydraSDK


orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")

MOUNTED = {
    "session_id": "goal-only-session",
    "status": "mounted",
    "route_plan": {"primary": None, "fallbacks": [], "runtime_fallbacks": []},
    "browser_launched": False,
}

_AGENT_LOOP_COMPLETED = {
    # The real ``_agent_loop`` already returns a ``merge_legacy_run_result``-
    # wrapped dict (see ``run_contract.merge_legacy_run_result`` and
    # ``orchestrator.py``'s own two ``_agent_loop`` return statements), so
    # this mock mirrors that already-merged shape rather than a bare legacy
    # dict.
    "session_id": "goal-only-session",
    "status": "completed",
    "stop_reason": None,
    "steps": 1,
    "trace": [],
    "results": [{"answer": "ok"}],
    "catalog_id": None,
    "route_plan": {"primary": None, "fallbacks": [], "runtime_fallbacks": []},
    "browser_launched": False,
    "verification": {"status": "passed", "passed": True, "reason": "ok", "evidence": {}},
    "run_id": "goal-only-run",
    "run_status": RunStatus.VERIFIED.value,
    "answer": "ok",
    "data": None,
    "destinations": (),
    "provenance": (),
    "route_summary": {},
    "recoverable": False,
    "resume_token": None,
    "error": None,
}


def _make_orchestrator(sdk):
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.mount = AsyncMock(return_value=dict(MOUNTED))
    orchestrator._agent_loop = AsyncMock(return_value=dict(_AGENT_LOOP_COMPLETED))
    return orchestrator


def _epoch_to_sql(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))


def _candidate(candidate_id: str, url: str, **overrides) -> DestinationCandidate:
    from hydra_aci.capabilities import TrustLevel
    from hydra_aci.side_effects import SideEffect

    now = overrides.pop("retrieved_at", time.time())
    base = dict(
        schema_version="1",
        candidate_id=candidate_id,
        url=url,
        origin=url,
        title=overrides.pop("title", candidate_id),
        snippet=overrides.pop("snippet", f"{candidate_id} snippet"),
        source=overrides.pop("source", "public_discovery"),
        trust=overrides.pop("trust", TrustLevel.DISCOVERED),
        side_effect=overrides.pop("side_effect", SideEffect.READ_ONLY),
        auth_available=overrides.pop("auth_available", False),
        capability_confidence=overrides.pop("capability_confidence", 0.5),
        verifier_available=overrides.pop("verifier_available", False),
        latency_estimate_ms=overrides.pop("latency_estimate_ms", 100.0),
        cost_estimate=overrides.pop("cost_estimate", None),
        retrieved_at=now,
        provenance_digest=overrides.pop("provenance_digest", f"sha256:{candidate_id}"),
        intent_tags=overrides.pop("intent_tags", ()),
    )
    base.update(overrides)
    return DestinationCandidate(**base)


@pytest.mark.asyncio
async def test_goal_naming_service_resolves_without_url():
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    try:
        result = await orchestrator.run("search wikipedia for X", None)
    finally:
        await sdk.stop()

    orchestrator.mount.assert_awaited_once()
    (mounted_target,), mounted_kwargs = orchestrator.mount.call_args
    assert mounted_target == "https://www.wikipedia.org"
    assert result["run_status"] == RunStatus.VERIFIED.value


@pytest.mark.asyncio
async def test_generic_research_goal_yields_multi_destination_route_summary(monkeypatch):
    fake_candidates = tuple(
        _candidate(f"c-{name}", f"https://{name}.example", intent_tags=("cloud", "pricing"))
        for name in ("aws", "gcp", "azure")
    )

    async def _fake_discover(goal_parse, *, sdk=None, deadline_seconds=5.0):
        return fake_candidates

    monkeypatch.setattr(search_backends, "discover", _fake_discover)

    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    try:
        result = await orchestrator.run("compare pricing across cloud providers", None)
    finally:
        await sdk.stop()

    # CONTRACT CHANGE (fan-out): "compare pricing across cloud providers" is a
    # multi-source goal that resolved three providers, so it now runs one
    # INDEPENDENT sub-run per provider instead of mounting the primary and
    # keeping the rest as metadata. This test previously pinned the old
    # architecture; the assertions below keep its real purpose -- the route
    # summary still records the alternates, and the mounted target is not
    # among them -- while the mount count reflects that every destination is
    # actually visited.
    assert orchestrator.mount.await_count == 3
    assert orchestrator._agent_loop.await_count == 3
    alternates = result.get("route_plan", {}).get("alternate_destinations")
    assert alternates is not None
    assert 1 <= len(alternates) <= 2
    alternate_origins = {entry["origin"] for entry in alternates}
    # call_args is the LAST call and gather completion order is not fixed, so
    # assert against the FIRST mount -- the primary.
    (mounted_target,), _ = orchestrator.mount.call_args_list[0]
    assert mounted_target not in alternate_origins


@pytest.mark.asyncio
async def test_existing_mcp_app_wins_over_browser_search_end_to_end(monkeypatch):
    mcp_capability = {
        "name": "github__create_issue",
        "tool_name": "github__create_issue",
        "namespace": "mcp_app.github",
        "description": "Create a github issue",
        "side_effect": "mutation",
        "auth_required": True,
        "confidence": 0.95,
        "verifier": {"type": "mcp_upstream_response", "checks": ["jsonrpc_result"]},
    }

    async def _raise_if_called(*args, **kwargs):
        raise AssertionError("public/browser discovery must not run when an MCP app already matched")

    monkeypatch.setattr(search_backends, "discover", _raise_if_called)

    sdk = HydraSDK()
    sdk.mcp_app_bridge.compile_available_capabilities = AsyncMock(return_value=[mcp_capability])
    orchestrator = _make_orchestrator(sdk)
    try:
        result = await orchestrator.run("create an issue for this bug", None)
    finally:
        await sdk.stop()

    orchestrator.mount.assert_awaited_once()
    (mounted_target,), _ = orchestrator.mount.call_args
    assert mounted_target == "https://github.com"
    assert result["run_status"] == RunStatus.VERIFIED.value


@pytest.mark.asyncio
async def test_fresh_h8_memory_wins_end_to_end(monkeypatch):
    async def _raise_if_called(*args, **kwargs):
        raise AssertionError("rediscovery must not run when H8 memory is fresh")

    monkeypatch.setattr(search_backends, "discover", _raise_if_called)

    sdk = HydraSDK()
    sdk.archive.save_profile(
        "shop.example",
        "hash1",
        axtree={},
        jit_tools=[{"name": "list_products", "description": "list products"}],
        discovered_apis=[],
        capabilities=[{"capability_id": "cap1"}],
    )
    orchestrator = _make_orchestrator(sdk)
    try:
        result = await orchestrator.run("list products", None)
    finally:
        await sdk.stop()

    orchestrator.mount.assert_awaited_once()
    (mounted_target,), _ = orchestrator.mount.call_args
    assert mounted_target == "https://shop.example"
    assert result["run_status"] == RunStatus.VERIFIED.value


@pytest.mark.asyncio
async def test_stale_h8_memory_triggers_refresh_end_to_end(monkeypatch):
    sdk = HydraSDK()
    sdk.archive.save_profile(
        "shop.example",
        "hash1",
        axtree={},
        jit_tools=[{"name": "list_products", "description": "list products"}],
        discovered_apis=[],
        capabilities=[{"capability_id": "cap1"}],
    )
    stale_ts = _epoch_to_sql(time.time() - 999_999)
    with sdk.archive._get_connection() as conn:
        conn.execute(
            "UPDATE site_profiles SET updated_at = ? WHERE domain = ?",
            (stale_ts, "shop.example"),
        )
        conn.commit()

    fallback = _candidate("fresh-fallback", "https://fresh.example", intent_tags=("list", "products"))

    async def _fake_discover(goal_parse, *, sdk=None, deadline_seconds=5.0):
        return (fallback,)

    monkeypatch.setattr(search_backends, "discover", _fake_discover)

    orchestrator = _make_orchestrator(sdk)
    try:
        result = await orchestrator.run("list products", None)
    finally:
        await sdk.stop()

    orchestrator.mount.assert_awaited_once()
    (mounted_target,), _ = orchestrator.mount.call_args
    assert mounted_target == "https://fresh.example"
    assert result["run_status"] == RunStatus.VERIFIED.value


@pytest.mark.asyncio
async def test_ambiguous_consequential_goal_returns_needs_clarification_and_no_side_effect(monkeypatch):
    from hydra_aci.side_effects import SideEffect

    candidates = tuple(
        _candidate(
            f"shop-{name}",
            f"https://shop{name}.example",
            side_effect=SideEffect.FINANCIAL,
            intent_tags=("buy", "widget"),
        )
        for name in ("a", "b")
    )

    async def _fake_discover(goal_parse, *, sdk=None, deadline_seconds=5.0):
        return candidates

    monkeypatch.setattr(search_backends, "discover", _fake_discover)

    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    try:
        result = await orchestrator.run("buy a widget", None)
    finally:
        await sdk.stop()

    orchestrator.mount.assert_not_awaited()
    orchestrator._agent_loop.assert_not_awaited()
    assert result["run_status"] == RunStatus.NEEDS_CLARIFICATION.value
    assert result.get("clarification_question")
    assert result.get("candidates")


@pytest.mark.asyncio
async def test_bare_sdk_no_candidates_still_fails_closed_target_required(monkeypatch):
    async def _no_candidates(*_args, **_kwargs):
        return ()

    monkeypatch.setattr(search_backends, "discover", _no_candidates)
    sdk = HydraSDK()
    try:
        result = await sdk.orchestrator.run("find me a widget", None)
    finally:
        await sdk.stop()

    assert result["run_status"] == RunStatus.BLOCKED.value
    assert result["error"]["type"] == "target_required"


@pytest.mark.asyncio
async def test_resolver_exception_fails_closed_to_blocked_target_required(monkeypatch):
    """A resolver-internal crash must degrade like the no-candidates case,
    never propagate a raw exception out of ``run()`` (plan.md 2A.1: fail
    closed, never crash). Simulates e.g. a future field failing a
    ``DestinationCandidate.__post_init__`` invariant deep inside resolve().
    """
    from hydra_aci.runtime.target_resolver import TargetResolver

    async def _boom(self, goal, *, sdk=None, request=None, tenant="default"):
        raise ValueError("capability_confidence must be within [0.0, 1.0]")

    monkeypatch.setattr(TargetResolver, "resolve", _boom)

    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    try:
        result = await orchestrator.run("find me a widget", None)
    finally:
        await sdk.stop()

    orchestrator.mount.assert_not_awaited()
    orchestrator._agent_loop.assert_not_awaited()
    assert result["run_status"] == RunStatus.BLOCKED.value
    assert result["status"] == "blocked"
    assert result["stop_reason"] == "target_required"
    assert result["error"]["type"] == "target_required"


@pytest.mark.asyncio
async def test_malformed_mounted_session_target_fails_closed_not_raises():
    """A malformed mounted-session target (e.g. a scheme with no hostname)
    makes ``TargetResolver._search_mounted_sessions``'s ``_origin_only(...)``
    call raise ``ValueError`` with no per-call guard of its own -- this must
    still fail closed to blocked/target_required from ``run()``, not raise.
    """
    sdk = HydraSDK()
    sdk.kernel.sessions["malformed"] = {"target": "http://", "goal": "irrelevant"}
    orchestrator = _make_orchestrator(sdk)
    try:
        result = await orchestrator.run("please find this", None)
    finally:
        await sdk.stop()

    orchestrator.mount.assert_not_awaited()
    orchestrator._agent_loop.assert_not_awaited()
    assert result["run_status"] == RunStatus.BLOCKED.value
    assert result["error"]["type"] == "target_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome_kind", ["no_candidates", "clarification", "selected"])
async def test_resolver_never_performs_unapproved_side_effect_on_any_outcome(monkeypatch, outcome_kind):
    from hydra_aci.side_effects import SideEffect

    if outcome_kind == "no_candidates":
        async def _fake_discover(goal_parse, *, sdk=None, deadline_seconds=5.0):
            return ()
        goal = "find me a widget"
    elif outcome_kind == "clarification":
        candidates = tuple(
            _candidate(f"shop-{n}", f"https://shop{n}.example", side_effect=SideEffect.FINANCIAL, intent_tags=("buy", "widget"))
            for n in ("a", "b")
        )

        async def _fake_discover(goal_parse, *, sdk=None, deadline_seconds=5.0):
            return candidates
        goal = "buy a widget"
    else:
        candidates = (_candidate("only-one", "https://only.example", intent_tags=("widget",)),)

        async def _fake_discover(goal_parse, *, sdk=None, deadline_seconds=5.0):
            return candidates
        goal = "find me a widget"

    monkeypatch.setattr(search_backends, "discover", _fake_discover)

    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    try:
        await orchestrator.run(goal, None)
    finally:
        await sdk.stop()

    if outcome_kind == "selected":
        orchestrator.mount.assert_awaited_once()
    else:
        orchestrator.mount.assert_not_awaited()
        orchestrator._agent_loop.assert_not_awaited()
