"""Task 4 (plan.md lines 1412-1458): deterministic multi-step fixtures for the
autonomous goal loop's 10-step contract, driving
``HydraOrchestrator._agent_loop`` via a fake/deterministic policy (never a
real LLM).

Each fixture asserts:
  (a) structured capabilities are compiled before any browser launch when
      sufficient -- ``mounted['browser_launched']`` stays False for an
      API-satisfiable fixture across the whole run.
  (b) recompile (``refresh_schemas``) is invoked only after a nav-class
      action (navigate/click/id_click/submit_form), never after a read-only
      structured call.
  (c) the run stops on exactly one of: verified completion
      (stop_reason == 'verified_success'), a typed blocker (pending_human or
      a FallbackReason-carrying blocked result), a user decision (resume
      path), budget_exhausted, a bounded correction-budget stop, or a bounded
      driver-no-progress stop -- never an untyped terminal shape.
  (d) the mutation fixture executes exactly once even when the fake policy
      tries to re-select the identical mutating tool+args on a later turn.
"""
from __future__ import annotations

import asyncio
import importlib
import json
from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime.orchestrator import (
    _AGENT_LOOP_NAV_ACTIONS,
    RuntimeOrchestrator,
    _first_unread_goal_url,
)
from hydra_aci.sdk import HydraSDK


def test_first_unread_goal_url_steers_to_the_unread_second_source():
    """Deterministic tool-steering: when the goal names a URL not yet read, it
    is surfaced (with balanced-paren trimming for Wikipedia-style URLs) so the
    stuck-read nudge can name the exact second source. Once read, it clears."""
    wiki = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    goal = f"Read python.org for the version AND read {wiki} for the first-release year."
    assert _first_unread_goal_url(goal, []) == wiki                       # unread -> named
    hist = [{"tool": "read_web_page", "args": {"url": wiki}, "success": True}]
    assert _first_unread_goal_url(goal, hist) is None                     # read -> cleared
    # url wrapped in parens by the goal text ("(read <url>)") still trims correctly
    goal2 = f"note the version (read {wiki})."
    assert _first_unread_goal_url(goal2, []) == wiki
    # a goal with no URL -> None (no false steer on a normal single-page read)
    assert _first_unread_goal_url("what is the latest stable version?", []) is None


def test_first_unread_goal_url_resolves_named_wikipedia_source():
    """C6 real phrasing names the second source in PROSE ('Wikipedia's X
    article'), not as a URL. It must still resolve to the canonical wiki URL --
    Wikipedia article titles map 1:1 to en.wikipedia.org/wiki/<Title> -- so the
    multi-source gate can steer to it. A real user cross-references by name, not
    by pasting URLs; requiring a literal URL would sidestep the real capability."""
    wiki = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    goal = (
        "Cross-reference (a) python.org's currently listed latest stable Python "
        "version and (b) Wikipedia's Python (programming language) article's "
        "stated first-release year."
    )
    assert _first_unread_goal_url(goal, []) == wiki                       # prose name -> URL
    hist = [{"tool": "read_web_page", "args": {"url": wiki}, "success": True}]
    assert _first_unread_goal_url(goal, hist) is None                     # read -> cleared
    # "Wikipedia article on <X>" phrasing also resolves
    assert (
        _first_unread_goal_url("summarize the Wikipedia article on Alan Turing", [])
        == "https://en.wikipedia.org/wiki/Alan_Turing"
    )
    # a goal that merely mentions no external source does not false-steer
    assert _first_unread_goal_url("what is the current UTC time?", []) is None


@pytest.mark.asyncio
async def test_proactive_multisource_read_fetches_named_source_before_policy():
    """A cross-reference goal proactively reads each goal-NAMED source up front
    (deterministic), so the run has every fact even when the model never reliably
    chooses to read them (the loop-variance that leaves C6 non-deterministic).
    Here the FIRST executed tool must be the named Wikipedia source, before the
    policy's first decision runs."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executed: list[tuple[str, dict]] = []

    async def fake_call_tool(session_id, tool_name, arguments):
        executed.append((tool_name, dict(arguments or {})))
        return _step(
            tool=tool_name,
            action="web_read" if tool_name == "read_web_page" else "static_data_query",
            verified=True,
            output={"content": "fact"},
        )

    orchestrator.call_tool = fake_call_tool

    def fake_policy(goal, tools, history):
        # The model ONLY ever reads source #1 and NEVER says done -- so the
        # reactive done-boundary gate never fires. Only a genuine PROACTIVE read
        # (before the policy's first decision) makes the named source come first.
        return ("direct_fetch_data", {})

    wiki = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    goal = (
        "Cross-reference two sources: python.org's version and Wikipedia's Python "
        "(programming language) article's first-release year."
    )
    mounted = {
        "session_id": "s-c6p",
        "browser_launched": False,
        "tools": [
            {"name": "direct_fetch_data", "description": "", "parameters": {},
             "meta": {"action": "static_data_query"}},
            {"name": "read_web_page", "description": "", "parameters": {},
             "meta": {"action": "web_read"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-c6p", mounted, goal, fake_policy, max_steps=6)

    # the FIRST executed tool is the proactive read of the named Wikipedia source
    assert executed, "nothing executed"
    assert executed[0][0] == "read_web_page"
    assert executed[0][1].get("url") == wiki
    assert executed[0][1].get("query")  # goal passed as the read query
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_proactive_multisource_read_fires_when_read_web_page_not_in_catalog():
    """C6 LIVE-observed regression: a ``static_data_query``-only direct-fetch mount
    surfaces ONLY ``direct_fetch_data`` -- ``read_web_page`` is NOT in the catalog
    (the domain-root scout resolved thin embedded app-data, not the universal read
    tool). ``call_tool`` still dispatches ``read_web_page`` via the ActionExecutor
    regardless of the catalog, so the proactive multi-source read MUST still fire;
    it previously gated on the tool being in the catalog and so silently skipped,
    answering the cross-reference from source #1 alone (Gemini-3.1-pro AND Kimi both
    stopped at 1 step, missing the second fact)."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executed: list[tuple[str, dict]] = []

    async def fake_call_tool(session_id, tool_name, arguments):
        executed.append((tool_name, dict(arguments or {})))
        return _step(
            tool=tool_name,
            action="web_read" if tool_name == "read_web_page" else "static_data_query",
            verified=True,
            output={"content": "fact"},
        )

    orchestrator.call_tool = fake_call_tool

    def fake_policy(goal, tools, history):
        return ("direct_fetch_data", {})  # model only ever re-reads source #1

    wiki = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    goal = (
        "Cross-reference two sources: (a) python.org's currently listed latest "
        "stable Python version, and (b) Wikipedia's Python (programming language) "
        "article's stated first-release year. State both facts and cite each."
    )
    mounted = {
        "session_id": "s-c6nocat",
        "browser_launched": False,
        # NOTE: read_web_page is intentionally ABSENT -- this is the C6 direct-fetch
        # mount shape that regressed live.
        "tools": [
            {"name": "direct_fetch_data", "description": "read python.org",
             "parameters": {}, "meta": {"action": "static_data_query"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-c6nocat", mounted, goal, fake_policy, max_steps=6)

    reads = [(t, a) for t, a in executed if t == "read_web_page"]
    assert reads, "proactive read did NOT fire though the goal names a 2nd source"
    assert reads[0][1].get("url") == wiki
    assert reads[0][1].get("query")
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_done_boundary_reads_unread_named_source_before_completing():
    """C6 multi-source completion gate: the policy reports ``done`` after reading
    only source #1, but the goal NAMES a second source (Wikipedia, in prose) that
    has not been read. The loop must redirect to read_web_page(the resolved URL)
    before finalizing, so a cross-reference answer is grounded in BOTH sources --
    and it must fire at most once per source (no loop) even when the history entry
    carries no echoed url arg."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executed: list[tuple[str, dict]] = []

    async def fake_call_tool(session_id, tool_name, arguments):
        executed.append((tool_name, dict(arguments or {})))
        # realistic: the top-level result does NOT echo the url arg
        return _step(
            tool=tool_name,
            action="web_read" if tool_name == "read_web_page" else "static_data_query",
            verified=True,
            output={"content": "fact"},
        )

    orchestrator.call_tool = fake_call_tool

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("direct_fetch_data", {})              # read source #1 (python.org)
        return ("done", {"answer": "Python 3.14.6 (python.org)"})  # tries to finish w/o Wikipedia

    wiki = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    goal = (
        "Cross-reference (a) python.org's currently listed latest stable Python "
        "version and (b) Wikipedia's Python (programming language) article's "
        "stated first-release year."
    )
    mounted = {
        "session_id": "s-c6",
        "browser_launched": False,
        "tools": [
            {"name": "direct_fetch_data", "description": "read python.org",
             "parameters": {}, "meta": {"action": "static_data_query"}},
            {"name": "read_web_page", "description": "read any URL",
             "parameters": {}, "meta": {"action": "web_read"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-c6", mounted, goal, fake_policy, max_steps=6)

    # the loop fetched the SECOND (Wikipedia) source before finishing, passing
    # the goal as the query so fact-relevant lines are surfaced ...
    reads = [(t, a) for t, a in executed if t == "read_web_page"]
    assert len(reads) == 1  # exactly once (the done-gate does not re-steer)
    assert reads[0][1].get("url") == wiki
    assert reads[0][1].get("query")  # goal passed through as the read query
    _assert_typed_terminal_shape(result)


def test_focus_text_on_goal_idf_retains_numeric_answer_line():
    """C6 truncation fix: a generic goal token that floods most lines (e.g.
    'python' on the python.org page / the Wikipedia Python article) must NOT
    crowd the one distinctive numeric answer line out of the top-N cut. IDF
    weighting + value-line retention keeps 'Download Python 3.13.1' even when it
    matches only the ubiquitous token, so a value-seeking read keeps its fact."""
    from hydra_aci.runtime.orchestrator import _focus_text_on_goal

    flood = "\n".join(f"Python community news and events item {i}" for i in range(60))
    answer_line = "Download the latest stable Python 3.13.1 release now"
    text = flood + "\n" + answer_line + "\n" + flood
    goal = "What is python.org's currently listed latest stable Python version?"
    focused = _focus_text_on_goal(text, goal, limit=1500)
    assert "3.13.1" in focused, "IDF+retention dropped the distinctive version line"


def test_derive_multisource_answer_combines_distinct_sources():
    """C6 synthesis: a cross-reference goal must yield an answer containing EVERY
    fetched fact (with attribution), not just the last single source that
    _derive_answer_from_evidence returns."""
    from hydra_aci.runtime.orchestrator import _derive_multisource_answer

    goal = (
        "Cross-reference two sources: (a) python.org's latest stable Python "
        "version, and (b) Wikipedia's Python (programming language) article's "
        "first-release year. State both facts and cite where each came from."
    )
    # Realistic history shapes: direct_fetch_data is wrapped under "result"
    # (call_tool's registry path), read_web_page carries content at the ENTRY
    # top level (the direct executor dispatch) -- the combiner must handle both.
    # The version fact sits DEEP in the python.org payload (past a head bound),
    # so the combiner must focus each source on the goal to surface it.
    python_payload = ("nav filler line\n" * 200) + "Download the latest: Python 3.14.6\n" + ("footer\n" * 50)
    history = [
        {"tool": "direct_fetch_data", "success": True,
         "result": {"data": python_payload}},
        {"tool": "read_web_page", "success": True,
         "args": {"url": "https://en.wikipedia.org/wiki/Python_(programming_language)"},
         "content": "Python first appeared in 1991; created by Guido van Rossum."},
    ]
    ans = _derive_multisource_answer(goal, history)
    assert ans is not None
    assert "3.14.6" in ans and "1991" in ans  # BOTH facts present
    assert "wikipedia.org" in ans.lower()  # the second source is cited


def test_derive_multisource_answer_none_for_single_source_goal():
    """A plain single-source read goal must NOT trigger the combiner (no change
    to the existing single-source derivation)."""
    from hydra_aci.runtime.orchestrator import _derive_multisource_answer

    goal = "What is the latest stable Python version per python.org?"
    history = [
        {"tool": "direct_fetch_data", "success": True, "output": {"data": "Python 3.14.6"}},
    ]
    assert _derive_multisource_answer(goal, history) is None


def test_derive_multisource_answer_none_when_only_one_source_read():
    """A multi-source goal where only ONE source was actually read yields None,
    so the caller falls back to the single-source derivation (no half-answer
    dressed up as a cross-reference)."""
    from hydra_aci.runtime.orchestrator import _derive_multisource_answer

    goal = (
        "Cross-reference two sources: python.org's version and Wikipedia's Python "
        "article's first-release year."
    )
    history = [
        {"tool": "direct_fetch_data", "success": True, "output": {"data": "Python 3.14.6"}},
    ]
    assert _derive_multisource_answer(goal, history) is None


def test_scout_worth_attempting_skips_every_dom_action_goal():
    """P1.4: the ~18s domain-root scout is skipped whenever the goal is an in-page
    DOM action -- a domain-root API/spec sweep can never satisfy one. Read and
    informational goals still always scout, on any URL.

    Was: skipped only for a deep URL AND an action goal, so a BARE-DOMAIN action
    mount paid the full tax. Measured on a live mount, the scout takes 18.1s of a
    22.7s browserless mount (79.7%) and hits its own ceiling every time
    ("Head 1: discovery exceeded the 18.0s wall-clock budget" appears against
    essentially every target in every board log). Live classes that paid it for
    nothing: C13 (news.ycombinator.com) and C24 (saucedemo.com). The deep-path
    condition was never load-bearing -- a DOM action is page-specific whether the
    URL is deep or bare."""
    worth = RuntimeOrchestrator._scout_worth_attempting
    # deep URL + DOM-action goal -> skip (the C15 Wikipedia ?action=edit case)
    assert worth("https://en.wikipedia.org/wiki/Wikipedia:Sandbox?action=edit",
                 "edit the sandbox page and add a reference, then click Show preview") is False
    # deep URL + READ goal -> NOW ALSO SKIPS. This assertion used to require True,
    # deliberately, to keep that earlier change's blast radius small ("the C16 OSM
    # directions case stays neutral"). That conservatism has been measured and is not
    # free: the scout fetches the DOMAIN ROOT and probes /.well-known/..., so on a deep
    # target every output describes a different page. Three timed sdk._scout calls --
    # api.github.com/repos/python/cpython 19.0s and linkedin.com/jobs/search 18.7s both
    # returned NOTHING (api_found/api_type/api_schema/sitemaps/link_header_specs/
    # html_spec_refs/llms_txt_refs/app_data_sources/fallback_tools all empty), while
    # bare python.org/ 18.4s was the only one to produce a usable tool.
    # Live-verified on the very class this line named: C16 still passes with the scout
    # skipped -- genuine, 3 steps, 57.7s, answer 1.0 km against ground truth 1.0408.
    # Plus C1 16.3s, C3 12.9s, C23 57s -> 47.0s, all still genuine; C2 and C4 (bare
    # domains) still scout and still pass. Neutral was the claim; 18s was the price.
    assert worth("https://www.openstreetmap.org/directions?route=51.5,-0.1;51.5,-0.12",
                 "what is the driving distance for this route") is False
    # BARE domain + DOM-action goal -> now ALSO skips (C24 saucedemo, C13 HN)
    assert worth("https://www.saucedemo.com", "log in and add an item to the cart") is False
    assert worth("https://news.ycombinator.com",
                 "open the #1 story's comments and locate the reply control") is False
    # bare domain + read -> still scouts (structured-first discovery preserved)
    assert worth("https://news.ycombinator.com", "what is the top story") is True


def _make_orchestrator(sdk):
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    return orchestrator


def _step(*, tool, action="", success=True, verified=None, side_effect=None, output=None):
    """Build one deterministic call_tool() return value.

    ``action`` seeds ``trace[0]['action']`` so the orchestrator's
    nav-vs-structured recompile check can classify it exactly like a real
    call_tool result would.

    A successful step carries an ``output`` payload just as the real
    ``call_tool`` does (``output`` is always set to the executed action's
    result); this is the verifier-recognized evidence from which the loop
    deterministically derives a final answer. Callers may override it.
    """
    result: dict = {
        "status": "completed" if success else "failed",
        "success": success,
        "tool": tool,
        "tool_name": tool,
        "trace": [{"action": action, "tool": tool}] if action else [],
    }
    if success:
        result["output"] = (
            output if output is not None else {"content": f"{tool} result"}
        )
    if verified is not None:
        result["verification"] = {
            "status": "passed" if verified else "unverified",
            "passed": verified,
        }
    if side_effect is not None:
        result["side_effect"] = side_effect
    return result


def _assert_typed_terminal_shape(result: dict) -> None:
    """(c): the run stops on exactly one of the four allowed terminal shapes."""
    stop_reason = result.get("stop_reason")
    has_typed_blocker = any(
        isinstance(step, dict) and step.get("fallback_reason")
        for step in result.get("results", [])
    )
    allowed = (
        stop_reason == "verified_success"
        or result.get("status") == "pending_human"
        or stop_reason == "budget_exhausted"
        or stop_reason == "corrective_turn_budget_exhausted"
        or stop_reason == "driver_emitted_no_executable_tool_call"
        or has_typed_blocker
        # A policy that reports "done" right after its own verified/honest
        # step still terminates via the evaluator, not an unmodeled shape.
        or stop_reason
        in {"policy_reported_done_unverified", "no_matching_tool", "no_route"}
    )
    assert allowed, f"unexpected terminal shape: {result!r}"


async def _run(orchestrator, session_id, mounted, goal, fake_policy, max_steps=8):
    return await orchestrator._agent_loop(session_id, mounted, goal, max_steps, fake_policy)


@pytest.mark.asyncio
async def test_search_fixture_structured_only_no_browser():
    """(a): a search satisfied by a single structured (API) capability never
    needs a browser -- browser_launched stays False end to end."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value=_step(tool="search_products", action="api_call", verified=True)
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("search_products", {"query": "widgets"})
        return ("done", {})

    mounted = {
        "session_id": "s-search",
        "browser_launched": False,
        "tools": [{"name": "search_products", "description": "search products", "parameters": {}}],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-search", mounted, "search for widgets", fake_policy)

    assert result["browser_launched"] is False
    assert result["stop_reason"] == "verified_success"
    orchestrator.sdk.refresh_schemas.assert_not_awaited()
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_extraction_fixture_read_only_no_recompile():
    """(b): a read-only structured extraction never triggers refresh_schemas."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value=_step(tool="extract_content", action="extract_content", verified=True)
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("extract_content", {})
        return ("done", {})

    mounted = {
        "session_id": "s-extract",
        "browser_launched": True,
        "tools": [{"name": "extract_content", "description": "extract page content", "parameters": {}}],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-extract", mounted, "extract the article text", fake_policy)

    orchestrator.sdk.refresh_schemas.assert_not_awaited()
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_premature_done_drives_unused_readonly_primary():
    """A policy that reports ``done`` on turn 1 with an EMPTY history, while the
    router's goal-matched READ-ONLY primary route sits unused, must NOT end as
    ``no_tools_executed``: the loop drives that primary deterministically so the
    answer is grounded in retrieved evidence rather than an ungrounded guess.

    This is the C4 read-goal fabrication fix -- the router ranked the tier-D
    ``direct_fetch_data`` read primary correctly and rejected the versionless
    JSON-LD, yet the model said done on turn 1 and executed nothing, so the only
    possible answer was a parametric guess the grounding guard then had to null.
    Scoped to a read-only capability -> no side effects."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    # Deterministic argument binding for the forced route (no live registry).
    orchestrator._bind_arguments = lambda *a, **k: {}
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executed: list[str] = []

    async def fake_call_tool(session_id, tool_name, arguments):
        executed.append(tool_name)
        return _step(
            tool=tool_name,
            action="static_data_query",
            verified=True,
            output={"content": "Latest: Python 3.14.6"},
        )

    orchestrator.call_tool = fake_call_tool

    # The model always claims done from parametric knowledge, never selecting a
    # tool -- the exact fabrication pattern the forced-execution guard defeats.
    def fake_policy(goal, tools, history):
        return ("done", {"answer": "Python 3.13"})

    mounted = {
        "session_id": "s-read",
        "browser_launched": False,
        "tools": [
            {"name": "direct_fetch_data", "description": "read the page", "parameters": {}}
        ],
        "capabilities": [
            {
                "capability_id": "cap_read1",
                "name": "direct_fetch_data",
                "side_effect": "read",
            }
        ],
        "route_plan": {
            "primary": {
                "capability_id": "cap_read1",
                "capability_name": "direct_fetch_data",
            }
        },
    }
    result = await _run(
        orchestrator, "s-read", mounted, "what is the latest version of python", fake_policy
    )

    # The read-only primary was force-executed exactly once (not addressed by a
    # policy-returned name, so the prompt-isolation allowlist must not block it).
    assert executed == ["cap_read1"], f"expected the primary to run once, got {executed!r}"
    assert result["steps"] == 1
    assert result["status"] == "completed"
    assert result["stop_reason"] == "verified_success"
    assert result["browser_launched"] is False
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_value_seeking_goal_with_empty_answer_is_not_verified_success():
    """Hollow-success integrity: a goal that asks for a specific value ('state
    the cheapest fare') whose run verified only a click (url changed) but
    extracted NO answer must NOT report verified_success -- that is a hollow
    success (the C10 kayak / C19 books 'navigated but never stated the value'
    stop). It degrades to policy_reported_done_unverified instead."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value={
            "status": "completed", "success": True, "tool": "click", "tool_name": "click",
            "trace": [{"action": "click", "tool": "click"}],
            "output": {"post_action_evidence": {"url_changed": True,
                       "before_url": "https://x/a", "after_url": "https://x/b"}},
            "verification": {"status": "passed", "passed": True,
                             "evidence": ["browser_action.url_changed"]},
        }
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("click", {"selector": "#sort"})
        return ("done", {})  # bare done, no value stated

    mounted = {
        "session_id": "s-hollow", "browser_launched": True,
        "tools": [{"name": "click", "description": "click", "parameters": {}}],
        "capabilities": [], "route_plan": {},
    }
    result = await _run(orchestrator, "s-hollow", mounted,
                        "Sort by price and state the cheapest fare found.", fake_policy)

    assert result["answer"] is None
    # A value-seeking goal that produced no answer is NOT verified_success.
    assert result["stop_reason"] == "policy_reported_done_unverified"
    assert result["status"] == "completed"
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_premature_done_does_not_drive_a_mutating_primary():
    """The forced-execution guard is scoped to READ-ONLY primaries: a policy
    that says done on turn 1 when the primary route is a MUTATING capability
    must be honored (no side-effecting call is ever forced). Guards negative-
    control / action goals where a bare done can be legitimate."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator._bind_arguments = lambda *a, **k: {}
    orchestrator.call_tool = AsyncMock(
        side_effect=AssertionError("a mutating primary must never be force-executed")
    )

    def fake_policy(goal, tools, history):
        return ("done", {})

    mounted = {
        "session_id": "s-mut",
        "browser_launched": False,
        "tools": [{"name": "place_order", "description": "place an order", "parameters": {}}],
        "capabilities": [
            {
                "capability_id": "cap_mut1",
                "name": "place_order",
                "side_effect": "financial",
            }
        ],
        "route_plan": {
            "primary": {"capability_id": "cap_mut1", "capability_name": "place_order"}
        },
    }
    result = await _run(orchestrator, "s-mut", mounted, "place the order", fake_policy)

    assert result["steps"] == 0
    assert result["stop_reason"] in {"no_matching_tool", "no_route"}
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_navigation_fixture_recompiles_after_navigate():
    """(b): a navigate-class action DOES trigger a recompile before the next
    step, since the page (and its tool catalog) changed."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="navigate", action="navigate", verified=False),
            _step(tool="extract_content", action="extract_content", verified=True),
        ]
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()
    sdk.kernel.sessions["s-nav"] = {"target": "https://example.com"}

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("navigate", {"url": "https://example.com/page2"})
        if calls["n"] == 2:
            return ("extract_content", {})
        return ("done", {})

    mounted = {
        "session_id": "s-nav",
        "browser_launched": True,
        "tools": [
            {"name": "navigate", "description": "navigate to a url", "parameters": {}},
            {"name": "extract_content", "description": "extract page content", "parameters": {}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-nav", mounted, "go to page2 and read it", fake_policy)

    assert "navigate" in _AGENT_LOOP_NAV_ACTIONS
    orchestrator.sdk.refresh_schemas.assert_awaited_once()
    # The post-nav recompile must request settle=True so the next step reads a
    # settled page (async fares/prices), not a stale loading shell (§2A.1a
    # data-plane/action-plane parity).
    _, kwargs = orchestrator.sdk.refresh_schemas.await_args
    assert kwargs.get("settle") is True
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_form_submission_fixture_recompiles_after_submit_form():
    """(b): submit_form is a nav-class action -- recompile after it, not
    before."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="submit_form", action="submit_form", verified=False),
            _step(tool="extract_content", action="extract_content", verified=True),
        ]
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()
    sdk.kernel.sessions["s-form"] = {"target": "https://example.com/contact"}

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("submit_form", {"name": "Jane"})
        if calls["n"] == 2:
            return ("extract_content", {})
        return ("done", {})

    mounted = {
        "session_id": "s-form",
        "browser_launched": True,
        "tools": [
            {"name": "submit_form", "description": "submit the contact form", "parameters": {}},
            {"name": "extract_content", "description": "extract confirmation text", "parameters": {}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-form", mounted, "submit the contact form", fake_policy)

    assert orchestrator.sdk.refresh_schemas.await_count == 1
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_spa_transition_fixture_recompiles_after_id_click():
    """(b): an id_click (SPA route change) is a nav-class action."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="id_click", action="id_click", verified=False),
            _step(tool="extract_content", action="extract_content", verified=True),
        ]
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()
    sdk.kernel.sessions["s-spa"] = {"target": "https://spa.example.com"}

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("id_click", {"element_id": "tab-2"})
        if calls["n"] == 2:
            return ("extract_content", {})
        return ("done", {})

    mounted = {
        "session_id": "s-spa",
        "browser_launched": True,
        "tools": [
            {"name": "id_click", "description": "click the SPA tab", "parameters": {}},
            {"name": "extract_content", "description": "extract tab content", "parameters": {}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-spa", mounted, "open tab 2 and read it", fake_policy)

    orchestrator.sdk.refresh_schemas.assert_awaited_once()
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_evaluate_js_recompiles_because_arbitrary_js_can_navigate():
    """(b): ``evaluate_js`` runs UNRESTRICTED JavaScript whose page-changing
    effect is unknowable statically -- e.g. ``document.querySelector('a').click()``
    follows a link and navigates. ``page.evaluate`` even returns BEFORE that
    navigation commits, so a synchronous URL check cannot see it; the loop must
    therefore recompile the AXTree after every evaluate_js so the recompile's
    ``settle=True`` absorbs the pending navigation and the NEXT step reasons over
    the new page's catalog -- not the prior page's stale one.

    Regression for the C19 long-horizon (books.toscrape) flail: the agent
    clicked into a book detail page via a JS ``.click()``, the catalog was never
    recompiled, and it spent the rest of its budget re-issuing list-page
    ``.product_pod`` queries against a detail page, never converging."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="evaluate_javascript", action="evaluate_js", verified=False),
            _step(tool="extract_content", action="extract_content", verified=True),
        ]
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()
    sdk.kernel.sessions["s-js"] = {"target": "https://books.toscrape.com"}

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("evaluate_javascript", {"expression": "document.querySelector('h3 a').click()"})
        if calls["n"] == 2:
            return ("extract_content", {})
        return ("done", {})

    mounted = {
        "session_id": "s-js",
        "browser_launched": True,
        "tools": [
            {"name": "evaluate_javascript", "description": "run arbitrary JS", "parameters": {}},
            {"name": "extract_content", "description": "extract page content", "parameters": {}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-js", mounted, "click into the book detail page and read it", fake_policy)

    assert "evaluate_js" in _AGENT_LOOP_NAV_ACTIONS
    orchestrator.sdk.refresh_schemas.assert_awaited_once()
    # settle=True so the recompile waits for the JS-triggered navigation to
    # commit before reading the new AXTree.
    _, kwargs = orchestrator.sdk.refresh_schemas.await_args
    assert kwargs.get("settle") is True
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_action_goal_scroll_recompiles_and_surfaces_new_control():
    """A successful scroll can expose a control that was absent from the
    pre-scroll AXTree.  Action goals get one bounded discovery recompile so the
    very next policy turn sees that control (the C26 upload -> scroll -> Compress
    regression)."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    session = {
        "target": "https://files.example.com/compress",
        "_registry_seed_tools": [
            {"name": "scroll", "description": "scroll", "parameters": {},
             "meta": {"action": "scroll"}},
        ],
    }
    sdk.kernel.sessions["s-scroll-action"] = session

    async def expose_compress_control(session_id, *, settle=False):
        assert session_id == "s-scroll-action"
        session["_registry_seed_tools"] = [
            {"name": "scroll", "description": "scroll", "parameters": {},
             "meta": {"action": "scroll"}},
            {"name": "compress_pdf", "description": "Compress the uploaded PDF",
             "parameters": {}, "meta": {"action": "click"}},
        ]

    orchestrator.sdk.refresh_schemas = AsyncMock(side_effect=expose_compress_control)
    orchestrator.call_tool = AsyncMock(
        return_value=_step(tool="scroll", action="scroll", verified=False)
    )

    seen_menus: list[set[str]] = []

    def fake_policy(goal, tools, history):
        seen_menus.append({str(tool.get("name")) for tool in tools})
        if not history:
            return ("scroll", {"y": 900})
        return ("done", {})

    mounted = {
        "session_id": "s-scroll-action",
        "browser_launched": True,
        "tools": list(session["_registry_seed_tools"]),
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(
        orchestrator,
        "s-scroll-action",
        mounted,
        "upload the PDF, compress it, and download the result",
        fake_policy,
        max_steps=2,
    )

    assert "compress_pdf" not in seen_menus[0]
    assert "compress_pdf" in seen_menus[1]
    orchestrator.sdk.refresh_schemas.assert_awaited_once_with(
        "s-scroll-action", settle=True
    )
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_action_goal_second_scroll_recompiles_and_surfaces_control():
    """Controls below two viewports remain discoverable without an actuator."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    session = {
        "target": "https://files.example.com/compress",
        "_registry_seed_tools": [
            {"name": "scroll", "description": "scroll", "parameters": {},
             "meta": {"action": "scroll"}},
        ],
    }
    sdk.kernel.sessions["s-scroll-bounded"] = session

    refreshes = {"n": 0}

    async def expose_control_on_second_refresh(session_id, *, settle=False):
        assert session_id == "s-scroll-bounded"
        refreshes["n"] += 1
        if refreshes["n"] == 2:
            session["_registry_seed_tools"] = [
                {"name": "scroll", "description": "scroll", "parameters": {},
                 "meta": {"action": "scroll"}},
                {"name": "compress_pdf", "description": "Compress the PDF",
                 "parameters": {}, "meta": {"action": "click"}},
            ]

    orchestrator.sdk.refresh_schemas = AsyncMock(
        side_effect=expose_control_on_second_refresh
    )
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="scroll", action="scroll", verified=False),
            _step(tool="scroll", action="scroll", verified=False),
        ]
    )

    calls = {"n": 0}
    seen_menus: list[set[str]] = []

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        seen_menus.append({str(tool.get("name")) for tool in tools})
        if calls["n"] <= 2:
            return ("scroll", {"y": 900})
        return ("done", {})

    mounted = {
        "session_id": "s-scroll-bounded",
        "browser_launched": True,
        "tools": [
            {"name": "scroll", "description": "scroll", "parameters": {},
             "meta": {"action": "scroll"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(
        orchestrator,
        "s-scroll-bounded",
        mounted,
        "scroll to the Compress control, click it, and download the result",
        fake_policy,
        max_steps=3,
    )

    assert orchestrator.call_tool.await_count == 2
    assert orchestrator.sdk.refresh_schemas.await_count == 2
    assert "compress_pdf" not in seen_menus[1]
    assert "compress_pdf" in seen_menus[2]
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_action_goal_scroll_discovery_refreshes_are_capped_at_three():
    """An infinite action-page scroll cannot trigger unbounded recompiles."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    sdk.kernel.sessions["s-scroll-cap"] = {
        "target": "https://files.example.com/compress",
        "_registry_seed_tools": [
            {"name": "scroll", "description": "scroll", "parameters": {},
             "meta": {"action": "scroll"}},
        ],
    }
    orchestrator.sdk.refresh_schemas = AsyncMock()
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="scroll", action="scroll", verified=False)
            for _ in range(4)
        ]
    )

    def fake_policy(goal, tools, history):
        return ("scroll", {"y": 900})

    mounted = {
        "session_id": "s-scroll-cap",
        "browser_launched": True,
        "tools": [
            {"name": "scroll", "description": "scroll", "parameters": {},
             "meta": {"action": "scroll"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(
        orchestrator,
        "s-scroll-cap",
        mounted,
        "scroll to the Compress control and click it",
        fake_policy,
        max_steps=4,
    )

    assert orchestrator.call_tool.await_count == 4
    assert orchestrator.sdk.refresh_schemas.await_count == 3
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_infinite_scroll_fixture_scroll_is_not_nav_class():
    """(b): scroll is explicitly excluded from the nav-class action set --
    an infinite-scroll step must never trigger a recompile."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="scroll", action="scroll", verified=False),
            _step(tool="extract_content", action="extract_content", verified=True),
        ]
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()
    sdk.kernel.sessions["s-scroll"] = {"target": "https://feed.example.com"}

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("scroll", {"amount": 1000})
        if calls["n"] == 2:
            return ("extract_content", {})
        return ("done", {})

    mounted = {
        "session_id": "s-scroll",
        "browser_launched": True,
        "tools": [
            {"name": "scroll", "description": "scroll the feed", "parameters": {}},
            {"name": "extract_content", "description": "extract newly-loaded items", "parameters": {}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-scroll", mounted, "scroll the feed and read new items", fake_policy)

    assert "scroll" not in _AGENT_LOOP_NAV_ACTIONS
    orchestrator.sdk.refresh_schemas.assert_not_awaited()
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_download_fixture_read_only_verified_completion():
    """A download is a bounded read-style action -- no browser navigation
    needed once the file capability is compiled; the run reports verified
    completion honestly."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value=_step(tool="download_file", action="download", verified=True)
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("download_file", {"path": "/report.csv"})
        return ("done", {})

    mounted = {
        "session_id": "s-download",
        "browser_launched": False,
        "tools": [{"name": "download_file", "description": "download the report", "parameters": {}}],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-download", mounted, "download the report", fake_policy)

    orchestrator.sdk.refresh_schemas.assert_not_awaited()
    assert result["stop_reason"] == "verified_success"
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_authenticated_read_fixture_structured_no_browser():
    """(a): an authenticated read satisfied by a structured/API capability
    (credentials injected JIT by H6, never by the orchestrator) still never
    needs a browser."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value=_step(tool="get_account_balance", action="api_call", verified=True)
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("get_account_balance", {})
        return ("done", {})

    mounted = {
        "session_id": "s-auth-read",
        "browser_launched": False,
        "tools": [{"name": "get_account_balance", "description": "read the account balance", "parameters": {}}],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-auth-read", mounted, "what is my account balance?", fake_policy)

    assert result["browser_launched"] is False
    orchestrator.sdk.refresh_schemas.assert_not_awaited()
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_confirmed_mutation_fixture_executes_exactly_once():
    """(d): the mutation fixture is executed exactly once even when the fake
    policy tries to re-select the identical mutating tool+args on a later
    turn -- the mutation-replay guard fires and records a typed fallback
    reason instead of re-calling call_tool."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value=_step(tool="delete_item", action="click", verified=True)
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] >= 3:
            return ("done", {})
        # Same mutating tool + identical arguments proposed again next turn.
        return ("delete_item", {"item_id": 42})

    mounted = {
        "session_id": "s-mutation",
        "browser_launched": True,
        "tools": [
            {
                "name": "delete_item",
                "description": "delete an item",
                "parameters": {},
                "meta": {"side_effect": "mutating", "legacy_capability_id": "delete_item"},
            }
        ],
        "capabilities": [
            {"capability_id": "delete_item", "name": "delete_item", "side_effect": "mutating"}
        ],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-mutation", mounted, "delete item 42", fake_policy)

    orchestrator.call_tool.assert_awaited_once()
    fallback_reasons = [
        step.get("fallback_reason")
        for step in result["results"]
        if isinstance(step, dict) and step.get("fallback_reason")
    ]
    assert "mutation_already_attempted" in fallback_reasons
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_repeated_identical_read_is_guarded_not_looped_forever():
    """The LLM policy re-issuing an IDENTICAL read (same tool + args) must be
    refused after 2 tries -- an identical read of a fixed payload returns the
    same result, so re-running makes no progress. Regression for the model-
    agnostic direct_fetch_data{query:...} loop (Kimi + gemini-2.5-pro +
    gemini-3.6-flash all looped 8-12x)."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executions = {"n": 0}

    async def fake_call_tool(session_id, tool_name, arguments):
        executions["n"] += 1
        # A read: static_data_query action (NOT a nav action -> no reset), success.
        return _step(tool=tool_name, action="static_data_query", verified=False,
                     output={"content": "same data every time"})

    orchestrator.call_tool = fake_call_tool

    def fake_policy(goal, tools, history):
        # Always the SAME read call -- the loop pattern the guard must break.
        return ("direct_fetch_data", {"query": "latest stable version"})

    mounted = {
        "session_id": "s-loop",
        "browser_launched": False,
        "tools": [{
            "name": "direct_fetch_data", "description": "read", "parameters": {},
            # The real direct_fetch_data carries meta.action=static_data_query;
            # the repeated-read guard is scoped to declared read/query actions
            # (_REPEATED_READ_GUARD_ACTIONS), so the mock must declare it too.
            "meta": {"action": "static_data_query"},
        }],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-loop", mounted, "find the latest version", fake_policy, max_steps=8)

    # Executed at most twice; the 3rd+ identical request is refused, not run.
    assert executions["n"] == 2, f"identical read executed {executions['n']} times (guard failed)"
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_static_query_variation_read_is_guarded_not_looped_forever():
    """A static_data_query (direct_fetch_data / tier-D page grep) re-issued with
    a DIFFERENT ``query`` each turn against the SAME fixed page must still be
    refused after 2 tries. ``query`` is only a FILTER over the same already-
    fetched payload, so nudging the query string turn-to-turn retrieves the same
    bytes and makes no new progress -- yet the exact-(tool,args) guard let the
    model dodge it and loop 8x (observed live: Kimi on C4/C7/C8 walked
    "latest stable version" -> "...download" -> "...release" -> "...3." ...).
    The guard must collapse query-only variations of a static_data_query read to
    one signature."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executions = {"n": 0}

    async def fake_call_tool(session_id, tool_name, arguments):
        executions["n"] += 1
        return _step(tool=tool_name, action="static_data_query", verified=False,
                     output={"content": "same page every time"})

    orchestrator.call_tool = fake_call_tool

    _queries = iter([
        "latest stable version Python",
        "latest stable version download",
        "latest stable version release",
        "latest stable version Python 3.",
        "latest stable version Python 3.1",
    ])

    def fake_policy(goal, tools, history):
        # A DIFFERENT query filter every turn -- the same fixed page each time.
        return ("direct_fetch_data", {"query": next(_queries, "latest version")})

    mounted = {
        "session_id": "s-qvar",
        "browser_launched": False,
        "tools": [{
            "name": "direct_fetch_data",
            "description": "read the fetched page",
            "parameters": {},
            "meta": {"action": "static_data_query", "app_data": "same page every time"},
        }],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-qvar", mounted, "find the latest version", fake_policy, max_steps=8)

    # Two query variations are allowed (to scan different parts of the page);
    # the 3rd+ is refused because it re-reads the same fixed payload.
    assert executions["n"] == 2, (
        f"static_data_query executed {executions['n']} times with query variations "
        "(guard failed to collapse query-only variations)"
    )
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_repeated_js_inspection_is_guarded_not_looped_forever():
    """A pure-READ evaluate_javascript re-issued with a slightly REWORDED
    expression against the same unchanged page must be refused after 2 tries.

    Live regression (board C19, books.toscrape 11-part traversal): the driver
    burned 8 of its 20 steps on eight consecutive evaluate_javascript calls that
    were the same read -- `.product_pod` -> {title, rating, href} -- reworded
    only in how it plucked the star-rating class. The exact-(tool,args) guard
    never fired because each expression differed textually, and the soft
    read-loop nudge in llm_policy was ignored (the model believed it was fixing
    a broken selector). Collapsing pure-read JS inspection of an unchanged page
    to ONE signature is the same fix already applied to static_data_query's
    ``query`` filter."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executions = {"n": 0}

    async def fake_call_tool(session_id, tool_name, arguments):
        executions["n"] += 1
        return _step(tool=tool_name, action="evaluate_js", verified=False,
                     output={"content": "[]"})

    orchestrator.call_tool = fake_call_tool

    # The real C19 expressions: the same read, reworded each turn.
    _exprs = iter([
        # A probe that READS location.href must still count as an inspection --
        # matching a bare "location.href" token classified this as mutating on a
        # live C19 run and let it dodge the guard.
        "location.href + ' @@ ' + document.title + ' @@ pods:' + document.querySelectorAll('.product_pod').length",
        "Array.from(document.querySelectorAll('.product_pod')).map(p => ({t: p.querySelector('h3 a').title, r: Array.from(p.querySelector('.star-rating').classList)[1]}))",
        "Array.from(document.querySelectorAll('.product_pod')).map(p => ({t: p.querySelector('h3 a').title, r: p.querySelector('.star-rating').className.split(' ').filter(c => c !== 'star-rating')[0]}))",
        "Array.from(document.querySelectorAll('.product_pod')).map(p => ({t: p.querySelector('h3 a').title, r: p.querySelector('.star-rating').classList[1]}))",
        "Array.from(document.querySelectorAll('.product_pod')).map(p => p.querySelector('h3 a').title)",
    ])

    def fake_policy(goal, tools, history):
        return ("evaluate_javascript", {"expression": next(_exprs, "1")})

    mounted = {
        "session_id": "s-jsloop",
        "browser_launched": True,
        "tools": [{
            "name": "evaluate_javascript",
            "description": "run JS in the page",
            "parameters": {},
            "meta": {"action": "evaluate_js"},
        }],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-jsloop", mounted, "record the 5-star book's UPC",
                        fake_policy, max_steps=8)

    assert executions["n"] == 2, (
        f"pure-read evaluate_js executed {executions['n']} times with reworded "
        "expressions (JS-inspection guard failed to collapse them)"
    )
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_post_nav_recompile_is_bounded_and_does_not_stall_the_loop():
    """P1: the post-nav recompile must not burn unbounded wall-clock.

    refresh_schemas(settle=True) runs AFTER the per-step watchdog's call_tool
    await, so its cost was counted against nothing: internally it can spend ~34s
    settling plus compile_tree's own 60s deadline -- ~94s per nav step that no
    budget saw, making a worst-case step ~215s against a 120s bound. Measured on
    the live board: C10 did 4 steps in 349.6s (87s/step), C12 1 step in 102.9s,
    against a 36.8s/step median; the heavy tail (C19/C25/C11) is time-bound.

    A recompile that overruns is a best-effort loss (keep the existing tool menu),
    exactly like the pre-existing exception path -- never a stalled run."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    object.__setattr__(sdk.config, "post_nav_recompile_timeout_seconds", 0.2)
    # The nav block is guarded by `session is not None`, so the session must
    # actually be registered on the kernel for the recompile path to be reached.
    sdk.kernel.sessions["s-recompile-bound"] = {"capabilities": []}

    hung = {"entered": 0}

    async def never_settles(session_id, *a, **kw):
        hung["entered"] += 1
        await asyncio.sleep(30)  # far beyond the bound

    orchestrator.sdk.refresh_schemas = never_settles

    async def fake_call_tool(session_id, tool_name, arguments):
        # A nav-class action -> triggers the post-nav recompile path.
        return _step(tool=tool_name, action="click", verified=False,
                     output={"content": "clicked"})

    orchestrator.call_tool = fake_call_tool

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("click_thing", {})
        return ("done", {"answer": "clicked"})

    mounted = {
        "session_id": "s-recompile-bound",
        "browser_launched": True,
        "tools": [{"name": "click_thing", "description": "click",
                   "parameters": {}, "meta": {"action": "click"}}],
        "capabilities": [],
        "route_plan": {},
    }

    result = await asyncio.wait_for(
        _run(orchestrator, "s-recompile-bound", mounted, "click the thing",
             fake_policy, max_steps=3),
        timeout=20,  # would hang for 30s+ per nav step without the bound
    )
    assert hung["entered"] >= 1, "the post-nav recompile path never ran"
    _assert_typed_terminal_shape(result)


@pytest.mark.asyncio
async def test_mutating_js_is_not_collapsed_by_the_inspection_guard():
    """A MUTATING evaluate_javascript (`<el>.click()`, `.value = ...`) must never
    be collapsed by the inspection guard -- each such call is a real ACTION that
    changes the page, so re-issuing it makes genuine progress. Only pure-read
    inspection collapses. Protects the C24-style JS click-through path (the
    orchestrator itself already treats `evaluate_js` running `.click()` as a
    navigation trigger)."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executions = {"n": 0}

    async def fake_call_tool(session_id, tool_name, arguments):
        executions["n"] += 1
        return _step(tool=tool_name, action="evaluate_js", verified=False,
                     output={"content": "clicked"})

    orchestrator.call_tool = fake_call_tool

    _exprs = iter([
        "document.querySelectorAll('.product_pod h3 a')[0].click()",
        "document.querySelectorAll('.product_pod h3 a')[1].click()",
        "document.querySelectorAll('.product_pod h3 a')[2].click()",
        "document.querySelector('#search').value = 'poetry'",
        "document.querySelectorAll('.product_pod h3 a')[3].click()",
    ])

    def fake_policy(goal, tools, history):
        return ("evaluate_javascript", {"expression": next(_exprs, "document.body.click()")})

    mounted = {
        "session_id": "s-jsact",
        "browser_launched": True,
        "tools": [{
            "name": "evaluate_javascript",
            "description": "run JS in the page",
            "parameters": {},
            "meta": {"action": "evaluate_js"},
        }],
        "capabilities": [],
        "route_plan": {},
    }
    await _run(orchestrator, "s-jsact", mounted, "open each book", fake_policy, max_steps=5)

    assert executions["n"] > 2, (
        f"mutating evaluate_js executed only {executions['n']} times -- the "
        "inspection guard must NOT collapse page-changing JS actions"
    )


@pytest.mark.asyncio
async def test_driver_naming_nonexistent_tools_is_aborted_not_left_to_burn_the_wall():
    """P4 watchdog: a driver that never produces an executable tool call must be
    abandoned with a typed reason, not allowed to consume the whole wall budget.

    The "tool not present in the tools list offered this turn" rejection appended
    a failed step and continued with NO bound of its own. Observed live on the
    Kimi board: C17d spent 26,467 prompt / 21,847 completion tokens across 12
    turns and emitted ZERO tool calls before the 300s cut -- which the harness
    then reported as "browser=None, steps=0", indistinguishable from a mount that
    never happened. Model-agnostic: nothing here is specific to a driver."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executions = {"n": 0}

    async def fake_call_tool(session_id, tool_name, arguments):
        executions["n"] += 1
        return _step(tool=tool_name, action="static_data_query", verified=False)

    orchestrator.call_tool = fake_call_tool

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        # A tool that was never offered -> rejected before call_tool, every turn.
        return (f"tool_that_does_not_exist_{calls['n']}", {"q": "x"})

    mounted = {
        "session_id": "s-noexec",
        "browser_launched": False,
        "tools": [{"name": "direct_fetch_data", "description": "read",
                   "parameters": {}, "meta": {"action": "static_data_query"}}],
        "capabilities": [],
        "route_plan": {},
    }
    # max_steps is high on purpose: without the watchdog the loop would spend all
    # 40 turns (and, live, the entire wall budget) never executing anything.
    result = await _run(orchestrator, "s-noexec", mounted, "find the price",
                        fake_policy, max_steps=40)

    assert executions["n"] == 0, "no tool should have executed in this scenario"
    assert calls["n"] <= orchestrator._MAX_CONSECUTIVE_NO_EXECUTION + 1, (
        f"driver was polled {calls['n']}x with no executable tool call -- the "
        "no-progress watchdog did not abort the run"
    )
    assert result.get("status") == "driver_made_no_progress", result.get("status")
    assert result.get("stop_reason") == "driver_emitted_no_executable_tool_call"


@pytest.mark.asyncio
async def test_corrective_driver_turns_do_not_consume_executed_tool_budget():
    """Two actuator redirects still leave all three requested tool steps."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()
    sdk.kernel.sessions["s-corrective-budget"] = {
        "target": "https://shop.example.com/checkout"
    }
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="click_next", action="click", verified=False)
            for _ in range(3)
        ]
    )

    policy_calls = {"n": 0}

    def fake_policy(goal, tools, history):
        policy_calls["n"] += 1
        if policy_calls["n"] <= 2:
            return (
                "evaluate_javascript",
                {"expression": "document.querySelector('button').click()"},
            )
        return ("click_next", {"selector": f"#step-{policy_calls['n']}"})

    mounted = {
        "session_id": "s-corrective-budget",
        "browser_launched": True,
        "tools": [
            {"name": "evaluate_javascript", "description": "run JavaScript",
             "parameters": {}, "meta": {"action": "evaluate_js"}},
            {"name": "click_next", "description": "click the next control",
             "parameters": {}, "meta": {"action": "click"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(
        orchestrator,
        "s-corrective-budget",
        mounted,
        "click the three checkout controls",
        fake_policy,
        max_steps=3,
    )

    assert policy_calls["n"] == 5
    assert orchestrator.call_tool.await_count == 3
    assert result["steps"] == 3
    assert result["status"] == "max_steps_reached"


@pytest.mark.asyncio
async def test_verified_file_transfer_completes_on_the_final_step_budget(tmp_path):
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()
    source = tmp_path / "report.pdf"
    output = tmp_path / "compressed-report.pdf"
    source.write_bytes(b"%PDF-1.4\n" + b"x" * 200 + b"\n%%EOF")
    output.write_bytes(b"%PDF-1.4\nsmall\n%%EOF")

    upload = _step(tool="upload_file_upload", action="set_input_files",
                   verified=True, output={"path": str(source)})
    compress = _step(tool="click_compress_pdf", action="click", verified=True,
                     output={"details": "Clicked Compress PDF"})
    download = _step(
        tool="click_download_compressed_pdf", action="click", verified=True,
        output={
            "details": "Clicked Download compressed PDF",
            "browser_downloads": [{
                "browser_download": True,
                "completed": True,
                "path": str(output),
                "suggested_filename": output.name,
                "trigger_trace_index": 2,
            }],
        },
    )
    download["trace_index"] = 2
    orchestrator.call_tool = AsyncMock(side_effect=[upload, compress, download])
    decisions = iter([
        ("upload_file_upload", {"path": str(source)}),
        ("click_compress_pdf", {}),
        ("click_download_compressed_pdf", {}),
    ])

    mounted = {
        "session_id": "s-file-terminal",
        "browser_launched": True,
        "tools": [
            {"name": "upload_file_upload", "parameters": {"properties": {
                "path": {"type": "string"}}}, "meta": {"action": "set_input_files"}},
            {"name": "click_compress_pdf", "parameters": {"properties": {}},
             "meta": {"action": "click"}},
            {"name": "click_download_compressed_pdf",
             "parameters": {"properties": {}}, "meta": {"action": "click"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(
        orchestrator, "s-file-terminal", mounted,
        "Upload report.pdf, click Compress PDF, and download the result.",
        lambda goal, tools, history: next(decisions), max_steps=3,
    )

    assert orchestrator.call_tool.await_count == 3
    assert result["status"] == "completed"
    assert result["stop_reason"] == "verified_success"


@pytest.mark.asyncio
async def test_resumed_history_counts_real_tools_not_synthetic_notes():
    """Resume accounting must not report corrective notes as executed tools."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()
    orchestrator.call_tool = AsyncMock(
        side_effect=AssertionError("a done policy must not execute another tool")
    )
    initial_history = [
        _step(tool="click_continue", action="click", verified=False),
        {
            "step": 2,
            "tool": "actuator_preferred",
            "status": "failed",
            "success": False,
            "error": "Use the typed click control.",
        },
        {
            "step": 3,
            "tool": "done",
            "status": "failed",
            "success": False,
            "error": "Continue before reporting completion.",
        },
    ]

    def fake_policy(goal, tools, history):
        return ("done", {})

    mounted = {
        "session_id": "s-resume-step-count",
        "browser_launched": True,
        "tools": [
            {"name": "click_continue", "description": "continue",
             "parameters": {}, "meta": {"action": "click"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await orchestrator._agent_loop(
        "s-resume-step-count",
        mounted,
        "continue the checkout flow",
        2,
        fake_policy,
        initial_history=initial_history,
    )

    orchestrator.call_tool.assert_not_awaited()
    assert result["steps"] == 1


@pytest.mark.asyncio
async def test_correction_ceiling_after_progress_is_a_bounded_budget_terminal():
    """Real progress before the correction ceiling must not be labeled none."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()
    orchestrator.call_tool = AsyncMock(
        side_effect=[
            _step(tool="direct_fetch_data", action="static_data_query", verified=False),
            _step(tool="direct_fetch_data", action="static_data_query", verified=False),
        ]
    )

    policy_calls = {"n": 0}

    def fake_policy(goal, tools, history):
        policy_calls["n"] += 1
        return ("direct_fetch_data", {"query": f"attempt {policy_calls['n']}"})

    mounted = {
        "session_id": "s-correction-cap",
        "browser_launched": False,
        "tools": [
            {"name": "direct_fetch_data", "description": "read data",
             "parameters": {}, "meta": {"action": "static_data_query"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(
        orchestrator,
        "s-correction-cap",
        mounted,
        "read the requested value",
        fake_policy,
        max_steps=3,
    )

    assert orchestrator.call_tool.await_count == 2
    # This driver rewords `query` every turn, and a static_data_query signature
    # deliberately STRIPS `query` -- so by Hydra's own definition it is proposing
    # one identical read over and over. It is therefore bounded by the
    # identical-correction limit, which is tighter than the outer corrective
    # ceiling: restating the same correction eight times cost five extra paid
    # round-trips and bought nothing. The outer ceiling still governs a driver
    # that fumbles in VARIED ways, and every terminal below is unchanged.
    assert policy_calls["n"] == 2 + orchestrator._MAX_IDENTICAL_CORRECTIONS
    assert policy_calls["n"] < 2 + orchestrator._MAX_CORRECTIVE_DRIVER_TURNS
    assert result["steps"] == 2
    assert result["status"] == "budget_exhausted"
    assert result["stop_reason"] == "corrective_turn_budget_exhausted"


@pytest.mark.asyncio
async def test_wall_deadline_returns_partial_progress_instead_of_losing_it():
    """P0.1: a run that exhausts its wall budget must return its PARTIAL progress
    with a typed terminal -- not be killed from outside and report nothing.

    RunRequest declares `timeout_seconds` but nothing ever enforced it, so the only
    way to bound a run was for the caller to wrap it in asyncio.wait_for(...). On
    timeout that leaves the caller's `run_result` unassigned, so the live board
    reported `steps=0, browser_launched=None` for EVERY timeout -- identical to a
    mount that never happened. That artifact is why the heavy tail was misread as
    contention, and why P1's latency work could not be measured at all.

    The deadline is caller-supplied and opt-in: enforcing RunRequest's 300s default
    would silently cut short the classes that legitimately run longer (C10 600s,
    C17a 560s, C15 700s)."""
    import time as _time

    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    executed = {"n": 0}

    async def slow_call_tool(session_id, tool_name, arguments):
        executed["n"] += 1
        await asyncio.sleep(0.15)
        return _step(tool=tool_name, action="static_data_query", verified=False,
                     output={"content": f"row {executed['n']}"})

    orchestrator.call_tool = slow_call_tool

    def fake_policy(goal, tools, history):
        # Never says done -- only the wall budget can stop this run.
        return ("direct_fetch_data", {"query": f"q{len(history)}"})

    mounted = {
        "session_id": "s-wall",
        "browser_launched": True,
        "tools": [{"name": "direct_fetch_data", "description": "read",
                   "parameters": {}, "meta": {"action": "static_data_query"}}],
        "capabilities": [],
        "route_plan": {},
    }

    result = await orchestrator._agent_loop(
        "s-wall", mounted, "read many rows", 500, fake_policy,
        # Must trip BEFORE the shared fallback budget (3 unverified attempts
        # x 0.15s) would end the loop on its own, or that terminal wins instead.
        wall_deadline=_time.monotonic() + 0.25,
    )

    assert result.get("status") == "wall_budget_exhausted", result.get("status")
    assert result.get("stop_reason") == "wall_clock_exhausted"
    # The whole point: progress SURVIVES the deadline.
    assert executed["n"] >= 1, "no step executed before the deadline"
    assert (result.get("steps") or 0) >= 1, (
        f"partial progress was lost: steps={result.get('steps')} after "
        f"{executed['n']} executed tools"
    )
    assert result.get("results"), "history was discarded on wall exhaustion"


@pytest.mark.asyncio
async def test_failed_proactive_multisource_read_leaves_a_visible_trace():
    """P0.2: when the proactive multi-source read THROWS, that must be visible in
    the run's own history -- not swallowed into an INFO log.

    C6 has failed on every 28-class board to date, and both boards' raw_trace
    contain ZERO read_web_page/web_read calls, i.e. Wikipedia is never fetched. The
    gate's decision logic is provably correct in isolation (_goal_is_multisource ->
    True, _named_source_urls -> the exact wiki URL, _web_read_available -> True even
    on a direct_fetch_data-only mount), so the failure is in runtime reachability.
    But the handler logged at INFO (filtered out of the board logs) and appended
    NOTHING, so from results data "the gate never fired" and "the gate fired and
    threw" are indistinguishable -- which is precisely why this has stayed
    undiagnosed across multiple boards.

    Recording the attempt also tells the DRIVER the source could not be read, so it
    can react instead of silently answering from source #1 alone."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    async def call_tool(session_id, tool_name, arguments):
        if tool_name == "read_web_page":
            raise RuntimeError("egress blocked by policy")
        return _step(tool=tool_name, action="static_data_query", verified=False,
                     output={"content": "Python 3.14.6"})

    orchestrator.call_tool = call_tool

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("direct_fetch_data", {"query": "latest version"})
        return ("done", {"answer": "Python 3.14.6"})

    goal = (
        "Cross-reference two sources: (a) python.org's currently listed latest "
        "stable Python version, and (b) Wikipedia's Python (programming language) "
        "article's stated first-release year."
    )
    mounted = {
        "session_id": "s-c6trace",
        "browser_launched": False,
        "tools": [
            {"name": "direct_fetch_data", "description": "read", "parameters": {},
             "meta": {"action": "static_data_query"}},
            {"name": "read_web_page", "description": "read a url", "parameters": {},
             "meta": {"action": "web_read"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-c6trace", mounted, goal, fake_policy, max_steps=6)

    blob = json.dumps(result, default=str)
    assert "read_web_page" in blob, (
        "a proactive multi-source read that THREW left no trace at all -- "
        "'never fired' and 'fired and threw' remain indistinguishable"
    )
    assert "egress blocked by policy" in blob or "RuntimeError" in blob, (
        "the failure reason was swallowed; the trace must carry why the named "
        f"source could not be read. got: {blob[:400]}"
    )


@pytest.mark.asyncio
async def test_proactive_multisource_read_appears_in_the_run_trace():
    """The proactive multi-source read must be visible in the run's `trace`, not
    only in `history`.

    It appended to `history` and set `last_result`, but never did
    `trace.extend(last_result["trace"])` the way the main loop does. Consequence: on
    a live C6 the Wikipedia read RAN (history shows read_web_page against the exact
    wiki URL, and Hydra's own answer carries "First appeared 20 February 1991"), yet
    `raw_trace` showed only `direct_fetch_data`. Every reader of the board artifacts
    -- me included, across several cycles -- therefore concluded "Wikipedia is never
    fetched at all" and went looking for a gate that was working the whole time.
    `steps` is computed from `trace` too, so the work was also uncounted."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.sdk.refresh_schemas = AsyncMock()

    async def call_tool(session_id, tool_name, arguments):
        action = "web_read" if tool_name == "read_web_page" else "static_data_query"
        return _step(tool=tool_name, action=action, verified=True,
                     output={"content": "First appeared 20 February 1991"})

    orchestrator.call_tool = call_tool

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        return ("done", {"answer": "3.14.6 and 1991"}) if calls["n"] > 1 else \
               ("direct_fetch_data", {"query": "latest version"})

    goal = (
        "Cross-reference two sources: (a) python.org's currently listed latest "
        "stable Python version, and (b) Wikipedia's Python (programming language) "
        "article's stated first-release year."
    )
    mounted = {
        "session_id": "s-c6vis",
        "browser_launched": False,
        "tools": [
            {"name": "direct_fetch_data", "description": "read", "parameters": {},
             "meta": {"action": "static_data_query"}},
            {"name": "read_web_page", "description": "read a url", "parameters": {},
             "meta": {"action": "web_read"}},
        ],
        "capabilities": [],
        "route_plan": {},
    }
    result = await _run(orchestrator, "s-c6vis", mounted, goal, fake_policy, max_steps=6)

    trace_blob = json.dumps(result.get("trace") or [], default=str)
    assert "web_read" in trace_blob or "read_web_page" in trace_blob, (
        "the proactive multi-source read is absent from `trace` -- board artifacts "
        f"cannot show that the named source was fetched. trace={trace_blob[:300]}"
    )
