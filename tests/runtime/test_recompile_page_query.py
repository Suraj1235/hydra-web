"""recompile_page must be able to surface tools the token budget dropped.

Measured live, every compile: Head 4 admits ~47-53 dynamic tools of ~109 and
DISCARDS the rest ("Token budget (4000) reached after 53 dynamic tools. Dropping
56"). The dropped tools are not retained anywhere -- export_dynamic_tools returns
`selected_tools + helpers` -- and the goal-loop driver has no primitive that can
reach a tool outside its catalog (hydra_search_tools is MCP-only). That is the
documented C10/C17d dead end: "for C17d and C10 every executed tool was click_*
and not one type/input call appears in any trace".

Ranking is done against `session["goal"]`, so the fix needs no new plumbing and no
new tool in the catalog: let the driver re-rank the SAME recompile against a query
of its choosing. Without a query, behaviour is unchanged.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.sdk import HydraSDK


def _orch(sdk):
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RuntimeOrchestrator(sdk)


class _FakePage:
    url = "https://example.test/form"


class _FakeEnclave:
    page = _FakePage()


@pytest.fixture
def wired(monkeypatch):
    sdk = HydraSDK()
    orch = _orch(sdk)
    seen: dict[str, object] = {}

    async def fake_refresh(session_id, api_results=None, *, settle=False):
        # Ranking reads session["goal"] at recompile time -- capture what it saw.
        seen["goal_at_recompile"] = sdk.kernel.sessions[session_id].get("goal")
        seen["settle"] = settle

    monkeypatch.setattr(sdk, "refresh_schemas", fake_refresh)
    monkeypatch.setattr(sdk, "_merge_sniffer_tools", lambda sid: False)
    monkeypatch.setattr(sdk, "_sync_session_capabilities", lambda sid: None)

    session = {
        "enclave": _FakeEnclave(),
        "goal": "subscribe to a newsletter",
        "_registry_seed_tools": [{"name": "a"}, {"name": "b"}],
    }
    sdk.kernel.sessions["s1"] = session
    return orch, session, seen


@pytest.mark.asyncio
async def test_a_query_reranks_the_recompile_so_dropped_tools_can_surface(wired):
    orch, session, seen = wired
    result = await orch._recompile_page("s1", session, {"query": "email address input"})

    assert result["success"] is True
    assert seen["goal_at_recompile"] == "email address input", (
        "the recompile must rank against the driver's query, otherwise it "
        "re-selects the exact same tools the budget already admitted"
    )
    assert session["goal"] == "subscribe to a newsletter", (
        "the run's real goal must be restored -- a query is scoped to one recompile"
    )


@pytest.mark.asyncio
async def test_no_query_keeps_the_previous_behaviour_exactly(wired):
    orch, session, seen = wired
    result = await orch._recompile_page("s1", session)

    assert result["success"] is True
    assert seen["goal_at_recompile"] == "subscribe to a newsletter"
    assert seen["settle"] is True


@pytest.mark.asyncio
async def test_a_blank_or_non_string_query_is_ignored_not_applied(wired):
    orch, session, seen = wired
    await orch._recompile_page("s1", session, {"query": "   "})
    assert seen["goal_at_recompile"] == "subscribe to a newsletter"

    await orch._recompile_page("s1", session, {"query": 42})
    assert seen["goal_at_recompile"] == "subscribe to a newsletter"


@pytest.mark.asyncio
async def test_the_real_goal_is_restored_even_if_the_recompile_fails(wired, monkeypatch):
    orch, session, _ = wired

    async def boom(*a, **kw):
        raise RuntimeError("compile exploded")

    monkeypatch.setattr(orch.sdk, "refresh_schemas", boom)
    result = await orch._recompile_page("s1", session, {"query": "email input"})

    assert result["success"] is False
    assert session["goal"] == "subscribe to a newsletter", (
        "a failed query-recompile must not leave the run ranking against the query"
    )


def test_the_descriptor_advertises_the_query_parameter():
    from hydra_aci.heads.head4_schema import _helper_tools

    tool = next(t for t in _helper_tools() if t["name"] == "recompile_page")
    props = tool["parameters"]["properties"]
    assert "query" in props, "the driver cannot use a parameter it is never told about"
    assert not tool["parameters"].get("required"), "query must stay optional"
