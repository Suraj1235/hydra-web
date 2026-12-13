"""Failing-test coverage for the multi-source combiner's source-key + budget
defects.

``HydraOrchestrator._derive_multisource_answer`` (hydra_aci/runtime/orchestrator.py,
current HEAD 4d5db69) keys each source on the history entry's ``args["url"]``,
falling back to the TOOL NAME when no url is present. The per-step history-append
in ``_agent_loop`` only ever stamps ``args["url"]`` when the tool call's OWN
arguments carried a ``url`` (``read_web_page(url=..., ...)``) -- a browser-native
read that acts on "whatever page is currently loaded" (``extract_page_content``,
``query_semantic_data``, ``semantic_extract``, a read-only ``evaluate_js``) never
puts a url in its own arguments, so its history entry carries none at all. Reading
the SAME such tool on N different pages during one run then collapses all N
entries onto the identical tool-name key, and only the LAST page's content
survives -- ANY task that gathers evidence from several pages via in-browser
reads loses all but the last page, regardless of what the task is about.

The two ``test_agent_loop_*`` tests below drive ``_agent_loop`` for real -- only
``call_tool`` and ``_session_page_url`` are faked, so the per-step
history-append logic that must carry the fix runs completely unmodified -- on
two unrelated scenario shapes (different tool, different domain, different goal
wording), proving the restored capability is general rather than tied to one
tool name or subject.

``test_derive_multisource_answer_scales_evidence_budget_with_source_count``
covers the sibling defect in the same function: the per-source focus limit
(1500 chars) times the source count can exceed the combiner's total 6000-char
cap, and the naive ``"\\n\\n".join(parts)[:6000]`` then drops whichever sources
were inserted last instead of giving every source a fair, shrunk share.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime.orchestrator import RuntimeOrchestrator, _derive_multisource_answer
from hydra_aci.sdk import HydraSDK


def _make_orchestrator(sdk: HydraSDK) -> RuntimeOrchestrator:
    """Minimal orchestrator fixture (mirrors tests/runtime/test_goal_loop.py)."""
    orchestrator = RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    orchestrator.sdk.refresh_schemas = AsyncMock()
    return orchestrator


def _step(*, tool, action="", success=True, verified=None, output=None):
    """Build one deterministic call_tool() return value (mirrors test_goal_loop.py)."""
    result: dict = {
        "status": "completed" if success else "failed",
        "success": success,
        "tool": tool,
        "tool_name": tool,
        "trace": [{"action": action, "tool": tool}] if action else [],
    }
    if success:
        result["output"] = output if output is not None else {"content": f"{tool} result"}
    if verified is not None:
        result["verification"] = {
            "status": "passed" if verified else "unverified",
            "passed": verified,
        }
    return result


async def _run(orchestrator, session_id, mounted, goal, fake_policy, max_steps):
    return await orchestrator._agent_loop(session_id, mounted, goal, max_steps, fake_policy)


@pytest.mark.asyncio
async def test_agent_loop_preserves_every_page_for_urlless_browser_reads():
    """Primary repro: the SAME browser-native read tool (``extract_page_content``,
    which never takes a url argument -- it reads whatever page is loaded) is
    called on THREE different pages during one run. The final answer must carry
    all three pages' facts, not just the last one."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)

    current_page = {"url": "https://shop.example/alpha"}
    page_facts = {
        "https://shop.example/alpha": "The alpha unit's serial code is ALPHA-7.",
        "https://shop.example/beta": "The beta unit's serial code is BETA-9.",
        "https://shop.example/gamma": "The gamma unit's serial code is GAMMA-3.",
    }
    executed: list[tuple[str, dict]] = []

    async def fake_call_tool(session_id, tool_name, arguments):
        executed.append((tool_name, dict(arguments or {})))
        if tool_name == "navigate_to":
            current_page["url"] = arguments["url"]
            return _step(tool=tool_name, action="navigate", success=True, output={})
        # extract_page_content: reads WHATEVER page is currently loaded, exactly
        # like the real tool -- it takes no url argument.
        return _step(
            tool=tool_name, action="extract_content", verified=True,
            output={"content": page_facts[current_page["url"]]},
        )

    orchestrator.call_tool = fake_call_tool
    # The live browser's current-page URL, exactly as _agent_loop reads it
    # (self._session_page_url) before every step -- faked here because this
    # harness runs no real Playwright page.
    orchestrator._session_page_url = lambda session_id: current_page["url"]

    script = [
        ("extract_page_content", {"_probe": 1}),
        ("navigate_to", {"url": "https://shop.example/beta"}),
        ("extract_page_content", {"_probe": 2}),
        ("navigate_to", {"url": "https://shop.example/gamma"}),
        ("extract_page_content", {"_probe": 3}),
    ]
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        idx = calls["n"]
        calls["n"] += 1
        return script[idx] if idx < len(script) else ("done", {})

    goal = (
        "Cross-reference the three product pages this session visits and "
        "combine the serial code found on each source."
    )
    mounted = {
        "session_id": "s-multi-url",
        "browser_launched": True,
        "tools": [
            {"name": "extract_page_content", "description": "read the current page",
             "parameters": {}, "meta": {"action": "extract_content"}},
            {"name": "navigate_to", "description": "navigate to a url",
             "parameters": {}, "meta": {"action": "navigate"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-multi-url", mounted, goal, fake_policy, max_steps=5)

    assert len(executed) == 5, f"expected all 5 scripted steps to run, got {executed}"
    answer = result.get("answer") or ""
    assert "ALPHA-7" in answer, f"page 1's fact is missing from the final answer: {answer!r}"
    assert "BETA-9" in answer, f"page 2's fact is missing from the final answer: {answer!r}"
    assert "GAMMA-3" in answer, f"page 3's fact is missing from the final answer: {answer!r}"


@pytest.mark.asyncio
async def test_agent_loop_source_key_fix_generalizes_to_another_tool_and_domain():
    """Generality companion: a DIFFERENT browser-native read tool
    (``semantic_extract``, one of the three named in the defect report), a
    DIFFERENT domain (weather stations, not product pages), a DIFFERENT
    multi-source goal phrasing ("both facts" rather than "cross-reference"), and
    only two sources. The same fix must handle this shape too -- it is a
    property of ANY urlless browser-native read, never a property of one tool
    name or subject."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)

    current_page = {"url": "https://weather.example/station-a"}
    page_facts = {
        "https://weather.example/station-a": "Station Alpha reports a temperature of 71F.",
        "https://weather.example/station-b": "Station Bravo reports a temperature of 54F.",
    }
    executed: list[tuple[str, dict]] = []

    async def fake_call_tool(session_id, tool_name, arguments):
        executed.append((tool_name, dict(arguments or {})))
        if tool_name == "navigate_to":
            current_page["url"] = arguments["url"]
            return _step(tool=tool_name, action="navigate", success=True, output={})
        # semantic_extract: a structured, query-scoped read of the CURRENT page --
        # its own arguments carry a query, never a url.
        return _step(
            tool=tool_name, action="semantic_extract", verified=True,
            output={"content": page_facts[current_page["url"]]},
        )

    orchestrator.call_tool = fake_call_tool
    orchestrator._session_page_url = lambda session_id: current_page["url"]

    script = [
        ("semantic_extract", {"queries": ["temperature"]}),
        ("navigate_to", {"url": "https://weather.example/station-b"}),
        ("semantic_extract", {"queries": ["temperature"]}),
    ]
    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        idx = calls["n"]
        calls["n"] += 1
        return script[idx] if idx < len(script) else ("done", {})

    goal = (
        "Read both facts from the two weather-station pages this session "
        "visits: the temperature reading at each source."
    )
    mounted = {
        "session_id": "s-multi-url-2",
        "browser_launched": True,
        "tools": [
            {"name": "semantic_extract", "description": "query the current page",
             "parameters": {}, "meta": {"action": "semantic_extract"}},
            {"name": "navigate_to", "description": "navigate to a url",
             "parameters": {}, "meta": {"action": "navigate"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-multi-url-2", mounted, goal, fake_policy, max_steps=3)

    assert len(executed) == 3, f"expected all 3 scripted steps to run, got {executed}"
    answer = result.get("answer") or ""
    assert "71F" in answer, f"station A's fact is missing from the final answer: {answer!r}"
    assert "54F" in answer, f"station B's fact is missing from the final answer: {answer!r}"


def test_derive_multisource_answer_scales_evidence_budget_with_source_count():
    """Sibling defect: the per-source focus limit (1500 chars, ``_focus_text_
    on_goal``'s default) times the source count can exceed the combiner's total
    6000-char cap. The naive ``"\\n\\n".join(parts)[:6000]`` then keeps sources
    in insertion order and drops whichever ones do not fit -- losing whole
    sources instead of giving every source a fair, shrunk share. Eight distinct,
    ALREADY correctly-keyed sources (explicit ``args["url"]`` -- this test is
    about the aggregation cap, not the source-key defect above), each safely
    under the per-source limit alone, still overflow the total cap in
    aggregate."""
    goal = (
        "Cross-reference every source visited this session and combine each "
        "one's distinctive fact."
    )
    history = []
    for i in range(8):
        # ~1.4KB each -- comfortably under _focus_text_on_goal's own 1500-char
        # per-source limit, so THAT limit truncates nothing here; it is the SUM
        # across 8 such sources that overflows the combiner's 6000-char total.
        text = f"UNIQUEMARK{i} " + ("filler word " * 115)
        history.append({
            "tool": "read_web_page",
            "success": True,
            "args": {"url": f"https://example.com/source{i}"},
            "content": text,
        })

    ans = _derive_multisource_answer(goal, history)

    assert ans is not None, "combiner returned nothing for 8 correctly-keyed sources"
    missing = [i for i in range(8) if f"UNIQUEMARK{i}" not in ans]
    assert not missing, (
        f"source(s) {missing} were silently truncated away by the flat "
        "join-then-slice cap -- the evidence budget must scale with source "
        "count (fair redistribution), not drop whichever sources were "
        "inserted last"
    )
