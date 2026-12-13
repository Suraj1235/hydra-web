"""Regression tests for F-01: a goal-question run produced no answer.

Models the LIVE failure where a goal like "the latest stable Python version
per python.org" completed but ``run()`` returned ``answer=null`` /
``answered=false`` -- and, worse, did so flakily (a non-null answer sometimes
appeared, null other times) because nothing DETERMINISTICALLY derived the
answer from the verified evidence and success was gated on the policy's bare
"done" self-report rather than on a produced, evidence-backed answer.

These hermetic tests drive ``HydraOrchestrator._agent_loop`` with a
deterministic fake policy (never a real LLM), plus a direct ``LLMPolicy``
parse test with ``async_call_llm`` stubbed. They are the regression net; the
real fix is proved LIVE separately.
"""
from __future__ import annotations

import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci import llm_policy as llm_policy_module
from hydra_aci.runtime.run_contract import RunStatus
from hydra_aci.sdk import HydraSDK


def _make_orchestrator(sdk):
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    orchestrator.close = AsyncMock(return_value={"status": "closed"})
    orchestrator._persist_session = AsyncMock()
    return orchestrator


def _extract_step(*, output, verified=True):
    """A call_tool()-shaped read-only extraction result carrying the exact
    ``output`` payload the real ``call_tool`` stores (verifier-recognized
    evidence)."""
    return {
        "status": "completed",
        "success": True,
        "tool": "extract_content",
        "tool_name": "extract_content",
        "trace": [{"action": "extract_content", "tool": "extract_content"}],
        "output": output,
        "verification": {
            "status": "passed" if verified else "unverified",
            "passed": True if verified else None,
        },
    }


def _mounted(session_id):
    return {
        "session_id": session_id,
        "browser_launched": False,
        "tools": [
            {"name": "extract_content", "description": "extract page content", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }


@pytest.mark.asyncio
async def test_bare_done_derives_evidence_backed_answer_deterministically():
    """F-01 core: on a goal-question run, a bare ``("done", {})`` after a
    verified extraction must still yield a NON-NULL answer, DETERMINISTICALLY
    derived from the collected evidence -- the same evidence yields the same
    answer on every run (no LLM-non-determinism flakiness), with no browser."""
    content = "Python 3.13.1 is the latest stable release."

    async def _run_once():
        sdk = HydraSDK()
        orchestrator = _make_orchestrator(sdk)
        orchestrator.call_tool = AsyncMock(
            return_value=_extract_step(output={"content": content}, verified=True)
        )
        orchestrator.sdk.refresh_schemas = AsyncMock()

        calls = {"n": 0}

        def fake_policy(goal, tools, history):
            calls["n"] += 1
            if calls["n"] == 1:
                return ("extract_content", {})
            return ("done", {})  # bare done -- NO answer carried by the policy

        try:
            return await orchestrator._agent_loop(
                "s-derive",
                _mounted("s-derive"),
                "What is the latest stable Python version per python.org?",
                5,
                fake_policy,
            )
        finally:
            await sdk.stop()

    first = await _run_once()
    second = await _run_once()

    # A non-null answer, derived from the evidence, on BOTH the merged
    # top-level key and the raw results tail run_contract reads.
    assert first["answer"] == content
    assert first["results"][-1]["answer"] == content
    assert first["browser_launched"] is False
    assert first["stop_reason"] == "verified_success"
    assert first["run_status"] == RunStatus.VERIFIED.value
    # Deterministic: same goal + same evidence => same answer every run.
    assert second["answer"] == first["answer"]


@pytest.mark.asyncio
async def test_policy_supplied_answer_is_preferred():
    """When the policy carries an explicit answer with its done signal
    (``("done", {"answer": ...})``), that answer is stamped onto the run."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value=_extract_step(
            output={"content": "raw page text with the number 3.13.1 buried in it"},
            verified=True,
        )
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("extract_content", {})
        return ("done", {"answer": "Python 3.13.1"})

    try:
        result = await orchestrator._agent_loop(
            "s-policy-answer",
            _mounted("s-policy-answer"),
            "What is the latest stable Python version?",
            5,
            fake_policy,
        )
    finally:
        await sdk.stop()

    assert result["answer"] == "Python 3.13.1"
    assert result["stop_reason"] == "verified_success"


@pytest.mark.asyncio
async def test_bare_done_with_no_evidence_stays_answerless_and_unverified():
    """Preserved regression: a bare done with NO deterministic evidence
    (an extraction that matched nothing) yields answer=None and the honest
    ``policy_reported_done_unverified`` -- never a fabricated answer or
    verified_success."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value={
            "status": "completed",
            "success": True,
            "tool": "static_app_data_query",
            "tool_name": "static_app_data_query",
            "trace": [{"action": "static_data_query", "tool": "static_app_data_query"}],
            "output": {"success": True, "details": "query completed", "matches": []},
            "verification": {"status": "unverified", "passed": None},
        }
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("static_app_data_query", {"query": "version"})
        return ("done", {})

    mounted = {
        "session_id": "s-no-evidence",
        "browser_launched": False,
        "tools": [
            {"name": "static_app_data_query", "description": "query static app data", "parameters": {}}
        ],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            "s-no-evidence", mounted, "What is the version?", 5, fake_policy
        )
    finally:
        await sdk.stop()

    assert result["answer"] is None
    assert result["results"][-1].get("answer") is None
    assert result["stop_reason"] == "policy_reported_done_unverified"
    assert result["stop_reason"] != "verified_success"
    assert result["run_status"] == RunStatus.PARTIAL.value


@pytest.mark.asyncio
async def test_verified_nontextual_browser_action_still_reports_verified_success():
    """Regression: TraceVerifier._evidence_for_entry recognizes deterministic
    evidence beyond extractable text -- a browser action's
    ``post_action_evidence`` (url_changed), a screenshot/pdf's saved path, a
    visual_mark's element_map, a static_data_query's path, and an api_call
    verified by status code alone. None of those are textual, so
    ``_derive_answer_from_evidence`` correctly leaves ``answer`` as ``None``
    for them -- but that must NOT demote a genuinely-verified action goal
    (e.g. "click submit") from ``verified_success`` to
    ``policy_reported_done_unverified``. Only the last executed step's own
    verification (mirroring what the real TraceVerifier would compute for
    this exact ``result`` shape) must gate success."""
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value={
            "status": "completed",
            "success": True,
            "tool": "click",
            "tool_name": "click",
            "trace": [{"action": "click", "tool": "click"}],
            "output": {
                "post_action_evidence": {
                    "url_changed": True,
                    "before_url": "https://example.com/cart",
                    "after_url": "https://example.com/checkout",
                }
            },
            "verification": {
                "status": "passed",
                "passed": True,
                "reason": "deterministic evidence found",
                "evidence": ["browser_action.url_changed"],
            },
        }
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("click", {"selector": "#checkout"})
        return ("done", {})  # bare done -- no textual answer to carry

    mounted = {
        "session_id": "s-nontextual",
        "browser_launched": True,
        "tools": [{"name": "click", "description": "click an element", "parameters": {}}],
        "capabilities": [],
        "route_plan": {},
    }

    try:
        result = await orchestrator._agent_loop(
            "s-nontextual", mounted, "proceed to checkout", 5, fake_policy
        )
    finally:
        await sdk.stop()

    # No textual evidence exists, so the derived answer is honestly None --
    # but the action's own verified evidence must still earn verified_success.
    assert result["answer"] is None
    assert result["stop_reason"] == "verified_success"


@pytest.mark.asyncio
async def test_llm_policy_parses_done_answer_and_preserves_bare_done(monkeypatch):
    """EDIT 1/2: the policy returns ``("done", {"answer": ...})`` when the LLM
    emits an answer with its done signal, and still returns ``None`` for a
    bare ``{"done": true}`` (and for a whitespace-only answer)."""
    monkeypatch.setattr(llm_policy_module, "has_llm_key", lambda *a, **k: True)

    policy = llm_policy_module.LLMPolicy(vault=None)
    tools = [{"name": "extract_content", "description": "extract", "parameters": {}}]

    async def _reply(text):
        async def _fake_call_llm(prompt, *, vault=None):
            return text

        monkeypatch.setattr(llm_policy_module, "async_call_llm", _fake_call_llm)
        # Empty history => the _looks_done heuristic never fires, so the parse
        # path under test is exercised.
        return await policy("What is the latest stable Python version?", tools, [])

    assert await _reply('{"done": true, "answer": "3.13.1"}') == ("done", {"answer": "3.13.1"})
    assert await _reply('{"done": true}') is None
    assert await _reply('{"done": true, "answer": "   "}') is None


@pytest.mark.asyncio
async def test_ungrounded_numeric_policy_answer_is_rejected():
    """Anti-fabrication: a policy done+answer that asserts a number ABSENT from
    the retrieved evidence (the live 'Python 3.13' synthesized while the page
    actually said 3.14.6) must NOT be stamped -- it falls back to the
    evidence-derived answer, so the run never emits an ungrounded number."""
    content = "This page describes Python but lists no version number at all."
    sdk = HydraSDK()
    orchestrator = _make_orchestrator(sdk)
    orchestrator.call_tool = AsyncMock(
        return_value=_extract_step(output={"content": content}, verified=True)
    )
    orchestrator.sdk.refresh_schemas = AsyncMock()

    calls = {"n": 0}

    def fake_policy(goal, tools, history):
        calls["n"] += 1
        if calls["n"] == 1:
            return ("extract_content", {})
        return ("done", {"answer": "The latest stable version is Python 3.13"})

    try:
        result = await orchestrator._agent_loop(
            "s-ungrounded", _mounted("s-ungrounded"),
            "What is the latest stable Python version?", 5, fake_policy,
        )
    finally:
        await sdk.stop()

    # The fabricated "3.13" must NOT be the stamped answer; the grounded
    # evidence-derived answer (the retrieved content) is used instead.
    assert "3.13" not in (result.get("answer") or "")
    assert result.get("answer") == content


def test_evaluate_js_result_is_recognized_evidence():
    """P1.2: a computed value from evaluate_js (returned under result['result'])
    must be recognized as evidence by BOTH TraceVerifier._evidence_for_entry and
    the orchestrator's _evidence_payload_text -- so a genuinely-retrieved count
    (C20) can verify and its answer can be derived. JS undefined/null must NOT
    count."""
    from hydra_aci.verifier import TraceVerifier
    from hydra_aci.runtime import orchestrator as orch

    # a real computed value (count) -> evidence
    entry_ok = {"action": "evaluate_js", "result": {"success": True, "result": 30}}
    assert TraceVerifier._evidence_for_entry(entry_ok) == "evaluate_js.result"
    assert orch._evidence_payload_text({"success": True, "result": 30}) == "30"

    # a scraped string value -> evidence
    entry_str = {"action": "evaluate_js", "result": {"result": "Quote #1 by Einstein"}}
    assert TraceVerifier._evidence_for_entry(entry_str) == "evaluate_js.result"

    # JS undefined / null (a navigation/side-effect eval) -> NOT evidence
    for junk in ("undefined", "null", None, ""):
        entry_junk = {"action": "evaluate_js", "result": {"result": junk}}
        assert TraceVerifier._evidence_for_entry(entry_junk) is None, junk
        assert orch._evidence_payload_text({"result": junk}) is None, junk


def test_non_numeric_answer_requires_evidence_overlap():
    """D5 (integrity): a non-numeric answer is no longer trusted
    unconditionally. A hallucinated fact with zero overlap in retrieved evidence
    is rejected; a grounded/paraphrased answer and a short (yes/no) answer pass;
    a substantive answer over zero evidence is rejected. Closes the audit hole
    where _answer_grounded_in_evidence returned True for any non-numeric answer."""
    from hydra_aci.runtime.orchestrator import _answer_grounded_in_evidence
    hist = [{
        "status": "completed", "success": True,
        "output": {"content": "Acme Corp is based in Portland; its CEO is Maria Chen."},
    }]
    assert _answer_grounded_in_evidence("The CEO is Jane Doe.", hist) is False   # fabricated
    assert _answer_grounded_in_evidence("The CEO is Maria Chen.", hist) is True  # grounded
    assert _answer_grounded_in_evidence("Yes.", hist) is True                    # not checkable
    assert _answer_grounded_in_evidence("The CEO is Maria Chen.", []) is False   # no evidence
