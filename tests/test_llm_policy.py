from __future__ import annotations

import json
import os
from datetime import date
from typing import Any
import pytest

import hydra_aci.llm_policy as policy
from hydra_aci.heads.head6_vault import SecurityVault


KEYS = ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY")


def _clear_keys(monkeypatch) -> None:
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)


class Response:
    def __init__(self, payload: Any, *, text: str = "") -> None:
        self.payload = payload
        self.text = text
        self.raised = False

    def raise_for_status(self) -> None:
        self.raised = True

    def json(self) -> Any:
        return self.payload


def test_key_detection_and_backend_precedence(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    assert policy.has_llm_key() is False

    monkeypatch.setenv("HYDRA_LLM_API_KEY", "generic")
    assert policy._anthropic_key() == "generic"
    assert policy.has_llm_key() is True
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "openai")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini")

    calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(policy, "_call_gemini", lambda key, prompt: calls.append(("g", key, prompt)) or "g")
    monkeypatch.setattr(policy, "_call_openai", lambda key, prompt: calls.append(("o", key, prompt)) or "o")
    monkeypatch.setattr(policy, "_call_anthropic", lambda key, prompt: calls.append(("a", key, prompt)) or "a")
    assert policy._call_llm("prompt") == "g"
    assert calls == [("g", "gemini", "prompt")]

    monkeypatch.delenv("GEMINI_API_KEY")
    assert policy._call_llm("prompt") == "o"
    monkeypatch.delenv("OPENAI_API_KEY")
    assert policy._call_llm("prompt") == "a"
    _clear_keys(monkeypatch)
    with pytest.raises(RuntimeError, match="No LLM"):
        policy._call_llm("prompt")


def test_prompt_builder_bounds_tools_and_history() -> None:
    tools = [
        {
            "name": f"tool_{index}",
            "description": "desc",
            "parameters": {"properties": {"value": {"type": "string"}}},
        }
        for index in range(25)
    ]
    history = [{"step": index, "tool": "tool", "status": "success"} for index in range(15)]

    prompt = policy._build_prompt("finish", tools, history)

    assert "tool_0" in prompt and "tool_19" in prompt and "tool_20" not in prompt
    assert "step 5" in prompt and "step 14" in prompt and "step 4" not in prompt
    assert "params: value" in prompt
    empty = policy._build_prompt("finish", [], [])
    assert empty.count("(none)") == 1
    assert "(none yet)" in empty


def test_prompt_builder_temporally_grounds_current_and_upcoming_goals() -> None:
    prompt = policy._build_prompt("Find an upcoming concert", [], [])

    assert f"Current date: {date.today().isoformat()}" in prompt
    assert "earlier dates are not upcoming" in prompt


def test_prompt_builder_preserves_appended_read_web_page_tool() -> None:
    """P1.1: filter_tools_by_relevance appends read_web_page as an out-of-band
    21st element so the universal read primitive always reaches the policy; but
    _build_prompt's own tools[:20] slice used to silently re-drop it. The tool
    NAME must appear in the RENDERED prompt string (not merely survive the
    filtered list) on a >=21-tool mount -- closing the gap the planner-level
    test cannot see."""
    tools = [
        {
            "name": f"tool_{i}",
            "description": "desc",
            "parameters": {"properties": {"value": {"type": "string"}}},
        }
        for i in range(20)
    ]
    # The REAL descriptor filter_tools_by_relevance now reserves and appends after
    # the ranked site slice. Production stamps `meta.always_available` in
    # `_helper_tools()`, and the render step reserves on that flag rather than on
    # the bespoke `web_read` action check it used to carry -- the special case was
    # generalised to the rule it was one instance of, after live C11 showed every
    # OTHER helper (notably `extract_page_content`, the only tool that reads the
    # CURRENT page) being cut here on a tool-rich page. Asserting the production
    # object keeps this test honest about the real mechanism.
    from hydra_aci.heads.head4_schema import _helper_tools

    tools.append(next(t for t in _helper_tools() if t["name"] == "read_web_page"))

    prompt = policy._build_prompt("read another source", tools, [])

    assert "read_web_page" in prompt, "appended read_web_page was re-dropped by _build_prompt's tools[:20]"
    # The doctrine block (WS1) legitimately NAMES read_web_page, so the bare-name
    # check above could pass even if the tool line were re-dropped. Assert the
    # RENDERED tool descriptor (its param signature) appears -- the doctrine can
    # never satisfy this, so the tools[:20]-survival guard stays real.
    assert "params: url" in prompt, "read_web_page's rendered tool line is missing (doctrine name is not enough)"
    # the generic 20-tool cut still holds for non-web_read tools:
    assert "tool_0" in prompt and "tool_19" in prompt


def test_read_loop_nudge_fires_for_direct_fetch_data_streak() -> None:
    """P1.3: the read-loop 'act or answer' nudge must fire after 3 consecutive
    static_data_query/direct_fetch_data reads -- the exact tools of the C6 loop
    -- not only for extract/semantic. Before the fix _READ_TOOLS matched none of
    this codebase's own read-tool names, so the nudge never activated."""
    hist = [
        {"step": 1, "tool": "direct_fetch_data", "status": "success"},
        {"step": 2, "tool": "direct_fetch_data", "status": "success"},
        {"step": 3, "tool": "direct_fetch_data", "status": "success"},
    ]
    prompt = policy._build_prompt("what is the latest version", [], hist)
    assert "your last steps only READ" in prompt, "read-loop nudge did not fire for a direct_fetch_data streak"

    # A single read (or a mixed streak) must NOT trip it -- no false nudge on a
    # normal one-shot read goal.
    prompt2 = policy._build_prompt("what is the latest version", [], hist[:1])
    assert "your last steps only READ" not in prompt2


def test_read_loop_nudge_fires_for_evaluate_js_inspection_streak() -> None:
    """A JS-inspection loop -- repeated evaluate_js/evaluate_javascript probing
    the page instead of acting -- must trip the 'act or answer' nudge too. This
    is the C24 checkout failure: after add-to-cart the agent ran
    evaluate_javascript x9 and never clicked through to checkout, so it was never
    told to stop inspecting and take an action."""
    hist = [
        {"step": 1, "tool": "evaluate_javascript", "status": "success"},
        {"step": 2, "tool": "evaluate_javascript", "status": "success"},
        {"step": 3, "tool": "evaluate_javascript", "status": "success"},
    ]
    prompt = policy._build_prompt("add the cheapest item and check out", [], hist)
    assert "your last steps only READ" in prompt


def test_build_prompt_includes_doctrine_block(monkeypatch) -> None:
    """WS1: the operator doctrine is spliced into the driver prompt, positioned
    BEFORE the 'Available tools' section (the model reads how to operate Hydra
    before it sees the menu). The driver was previously uninstructed."""
    monkeypatch.delenv("HYDRA_DOCTRINE_FILE", raising=False)
    prompt = policy._build_prompt("do the thing", [], [])
    assert "Hydra operator doctrine" in prompt
    assert prompt.index("Hydra operator doctrine") < prompt.index("Available tools")
    # The doctrine must NOT crowd out the goal line -- goal still comes first.
    assert prompt.index("Your goal:") < prompt.index("Hydra operator doctrine")


def test_doctrine_block_stays_within_size_budget(monkeypatch) -> None:
    """C21 tripwire: a prompt-size regression previously broke C21 (revert
    00d6cb5). Keep the packaged doctrine bounded.

    Budget raised 60 -> 75 lines and 4000 -> 4600 chars, deliberately and once,
    to carry the sub-run contract. A goal needing several sources is now split
    into one isolated sub-run per destination, and a driver that does not know
    it is scoped to ONE site does the two things that waste the whole benefit:
    it chases the other sources (duplicating a sibling sub-run's work at its own
    budget), or it replies UNKNOWN because one part of a multi-part goal is
    absent from its page -- discarding the part it DID answer. Both were
    observed before the contract existed. The tripwire stays; it is the ceiling
    that moved, not the rule.
    """
    monkeypatch.delenv("HYDRA_DOCTRINE_FILE", raising=False)
    from hydra_aci.config import load_doctrine_text

    text = load_doctrine_text()
    assert text.strip(), "packaged doctrine must be non-empty"
    assert len(text) <= 4600, f"doctrine too long: {len(text)} chars"
    assert text.count("\n") <= 75, f"doctrine too many lines: {text.count(chr(10))}"


def test_doctrine_env_override(tmp_path, monkeypatch) -> None:
    """HYDRA_DOCTRINE_FILE overrides the packaged doctrine, and the override text
    reaches the built prompt -- read fresh (the packaged-text lru_cache must not
    defeat the override)."""
    from hydra_aci.config import load_doctrine_text

    sentinel = "ZZZ_OPERATOR_DOCTRINE_OVERRIDE_SENTINEL_42"
    custom = tmp_path / "custom_doctrine.md"
    custom.write_text(f"# custom doctrine\n{sentinel}\n", encoding="utf-8")
    monkeypatch.setenv("HYDRA_DOCTRINE_FILE", str(custom))

    assert sentinel in load_doctrine_text()
    prompt = policy._build_prompt("goal", [], [])
    assert sentinel in prompt


# ---------------------------------------------------------------------------
# WS5a: claude-code driver backend (drive Hydra's loop with the local `claude`
# CLI, no API key). The conftest autouse fixture neutralizes _claude_code_available
# + HYDRA_LLM_PROVIDER by default, so these tests opt IN explicitly.
# ---------------------------------------------------------------------------

def test_call_claude_code_passes_prompt_via_stdin_and_parses_envelope(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class _Proc:
        returncode = 0
        stdout = json.dumps({
            "result": '{"tool": "read_web_page", "args": {"url": "https://x"}}',
            "model": "claude-opus-4-8",
            "usage": {"input_tokens": 12, "output_tokens": 7},
        })
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return _Proc()

    monkeypatch.setattr("shutil.which", lambda name: "C:\\tools\\claude.cmd")
    monkeypatch.setattr("subprocess.run", fake_run)

    out = policy._call_claude_code("PROMPT-BODY-123")

    # prompt travels via STDIN, never as an argv arg (Windows ~32k arg limit)
    assert captured["input"] == "PROMPT-BODY-123"
    assert "PROMPT-BODY-123" not in captured["cmd"]
    # headless print-mode, JSON envelope
    assert "-p" in captured["cmd"] and "json" in captured["cmd"]
    # returns the envelope's `result` (the model's JSON-only reply)
    assert out == '{"tool": "read_web_page", "args": {"url": "https://x"}}'
    assert policy.last_model_used() == "claude-opus-4-8"


def test_call_llm_claude_code_explicit_outranks_gemini(monkeypatch) -> None:
    """HYDRA_LLM_PROVIDER=claude-code must OUTRANK an ambient GEMINI_API_KEY
    (which on a vision box is only the vision credential)."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-vision")
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    called: dict[str, str] = {}

    def _cc(prompt):
        called["cc"] = prompt
        return "CC"

    def _gem(key, prompt):
        called["g"] = prompt
        return "G"

    monkeypatch.setattr(policy, "_call_claude_code", _cc)
    monkeypatch.setattr(policy, "_call_gemini", _gem)

    assert policy._call_llm("P") == "CC"
    assert "cc" in called and "g" not in called


def test_no_silent_claude_code_fallback(monkeypatch) -> None:
    """No API key + no explicit HYDRA_LLM_PROVIDER => NO driver, even though the
    `claude` CLI is on PATH on this box. Selection is EXPLICIT-ONLY: silent
    CLI-presence activation would break the structured-only / no-LLM guarantee
    (a subprocess `hydra run` can't be monkeypatched -- see
    tests/cli/test_first_run.py)."""
    _clear_keys(monkeypatch)
    monkeypatch.delenv("HYDRA_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("HYDRA_LLM_BASE_URL", raising=False)
    # `claude` is very likely on PATH here (running inside Claude Code), yet:
    assert policy.has_llm_key() is False
    assert policy._configured_provider() is None
    with pytest.raises(RuntimeError, match="No LLM"):
        policy._call_llm("P")


def test_has_llm_key_true_with_explicit_claude_code(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    assert policy.has_llm_key() is True
    assert policy._configured_provider() == "claude-code"


def test_call_llm_no_driver_errors(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.delenv("HYDRA_LLM_PROVIDER", raising=False)
    assert policy.has_llm_key() is False
    with pytest.raises(RuntimeError, match="No LLM"):
        policy._call_llm("P")


def test_call_claude_code_timeout_is_clean_error(monkeypatch) -> None:
    import subprocess as _sp

    monkeypatch.setattr("shutil.which", lambda name: "claude")

    def fake_run(cmd, **kwargs):
        raise _sp.TimeoutExpired(cmd, kwargs.get("timeout", 1))

    monkeypatch.setattr("subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="timed out"):
        policy._call_claude_code("P")


def test_call_claude_code_missing_cli_is_clean_error(monkeypatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(RuntimeError, match="claude"):
        policy._call_claude_code("P")


def _mock_claude_proc(monkeypatch, stdout: str, returncode: int = 0):
    class _Proc:
        pass

    proc = _Proc()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = ""
    monkeypatch.setattr("shutil.which", lambda name: "claude")
    monkeypatch.setattr("subprocess.run", lambda cmd, **kw: proc)


def test_call_claude_code_raises_on_envelope_without_usable_result(monkeypatch) -> None:
    """A JSON envelope with a missing/non-string `result` must RAISE (so the
    bounded-retry loop catches + re-prompts), NOT return the raw envelope --
    returning it silently poisons the decision loop (_extract_json parses the
    envelope as a valid toolless dict, the retry breaks, the step is wasted)."""
    _mock_claude_proc(monkeypatch, json.dumps({"model": "claude-x", "usage": {}}))  # no `result`
    with pytest.raises(RuntimeError, match="no usable result"):
        policy._call_claude_code("P")


def test_call_claude_code_raises_on_error_envelope(monkeypatch) -> None:
    """is_error=True (e.g. subtype error_during_execution) must raise even if a
    `result` string is present -- a CLI-flagged failed turn is not a decision."""
    _mock_claude_proc(monkeypatch, json.dumps(
        {"is_error": True, "subtype": "error_during_execution", "result": "boom"}
    ))
    with pytest.raises(RuntimeError, match="error turn|error_during_execution"):
        policy._call_claude_code("P")


def test_call_claude_code_returns_usable_result(monkeypatch) -> None:
    _mock_claude_proc(monkeypatch, json.dumps(
        {"result": '{"done": true, "answer": "4"}', "model": "claude-x",
         "usage": {"input_tokens": 3, "output_tokens": 2}}
    ))
    assert policy._call_claude_code("P") == '{"done": true, "answer": "4"}'


def test_call_claude_code_nonzero_surfaces_stdout_error(monkeypatch) -> None:
    _mock_claude_proc(
        monkeypatch,
        json.dumps({"type": "result", "result": "monthly spend limit reached"}),
        returncode=1,
    )
    with pytest.raises(RuntimeError, match="monthly spend limit"):
        policy._call_claude_code("P")


def test_call_codex_cli_parses_agent_message_and_usage(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    class _Proc:
        returncode = 0
        stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "t1"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": '{"tool":"select_age","args":{"value":"40"}}',
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 12, "output_tokens": 7},
                    }
                ),
            ]
        )
        stderr = ""

    def fake_which(name):
        return "C:\\tools\\npx.cmd" if name in {"npx", "npx.cmd"} else None

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        captured["cwd"] = kwargs.get("cwd")
        return _Proc()

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr("subprocess.run", fake_run)

    result = policy._call_codex_cli("PROMPT-BODY-123")

    assert result == '{"tool":"select_age","args":{"value":"40"}}'
    assert captured["input"].endswith("PROMPT-BODY-123")
    assert "PROMPT-BODY-123" not in captured["cmd"]
    assert "exec" in captured["cmd"] and "--json" in captured["cmd"]
    assert "--ephemeral" in captured["cmd"]
    assert captured["cwd"]


def test_codex_provider_is_explicit_and_outranks_ambient_key(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "vision-only")
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "codex")
    monkeypatch.setattr(policy, "_call_codex_cli", lambda prompt: "CODEX:" + prompt)
    monkeypatch.setattr(
        policy,
        "_call_gemini",
        lambda *_args: (_ for _ in ()).throw(AssertionError("Gemini must not drive")),
    )

    assert policy.has_llm_key() is True
    assert policy._configured_provider() == "codex"
    assert policy._call_llm("P") == "CODEX:P"


def test_call_claude_code_cmd_is_hardened(monkeypatch) -> None:
    """Launch hygiene: the invocation is headless JSON, single-turn, and does
    not persist a session record per decision call."""
    captured = {}

    class _Proc:
        returncode = 0
        stdout = json.dumps({"result": '{"done": true}'})
        stderr = ""

    def _run(cmd, **kw):
        captured["cmd"] = cmd
        return _Proc()

    monkeypatch.setattr("shutil.which", lambda name: "claude")
    monkeypatch.setattr("subprocess.run", _run)
    policy._call_claude_code("P")
    cmd = captured["cmd"]
    assert "-p" in cmd and "json" in cmd
    assert cmd[cmd.index("--max-turns") + 1] == "1"
    assert "--no-session-persistence" in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    assert cmd[cmd.index("--system-prompt") + 1] == policy._CLAUDE_DRIVER_SYSTEM_PROMPT


@pytest.mark.skipif(
    not os.environ.get("HYDRA_LIVE_CLAUDE_SMOKE"),
    reason="opt-in live claude-code smoke; set HYDRA_LIVE_CLAUDE_SMOKE=1",
)
def test_call_claude_code_live_smoke() -> None:
    """LAUNCH GATE (opt-in): shell out to the REAL claude CLI and assert the
    adapter returns a parseable JSON decision end-to-end -- the only non-mocked
    check that the actual invocation (flags, stdin, envelope shape) still works
    against the installed CLI. Enable with HYDRA_LIVE_CLAUDE_SMOKE=1."""
    import shutil as _sh

    if _sh.which("claude") is None:
        pytest.skip("claude CLI not on PATH")
    prompt = policy._build_prompt(
        "What is 2+2? Answer directly with done.",
        [{"name": "noop", "description": "no-op", "parameters": {"properties": {}}}],
        [],
    )
    raw = policy._call_claude_code(prompt)
    decision = policy._extract_json(raw)
    assert isinstance(decision, dict), f"no JSON decision parsed from: {raw[:200]!r}"
    assert decision.get("done") is True or "tool" in decision


def test_value_seeking_markers_catch_common_phrasings() -> None:
    """D5 (integrity): the hollow-success value-seeking detector must catch the
    common phrasings the original marker list missed (else an empty-answer
    hollow success slips past demotion), WITHOUT flagging a pure action goal."""
    for g in ("give me the current price", "provide the release date",
              "list the ingredients", "determine whether 2FA is enabled",
              "return the total count", "check if the item is in stock",
              "get the phone number", "who is the CEO"):
        assert policy._goal_seeks_a_value(g) is True, g
    # pure action goals stay non-value-seeking -> no false hollow-success demotion
    for g in ("click the login button", "add the item to the cart",
              "log in to the site"):
        assert policy._goal_seeks_a_value(g) is False, g


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"done": true}', {"done": True}),
        ('```json\n{"tool":"search","args":{}}\n```', {"tool": "search", "args": {}}),
        ('prefix {bad} then {"tool":"go","args":{"text":"a}b"}} suffix', {"tool": "go", "args": {"text": "a}b"}}),
        ('[1, 2, 3]', None),
        ('no object here', None),
        ('', None),
    ],
)
def test_extract_json_handles_clean_fenced_noisy_and_invalid_responses(raw, expected) -> None:
    assert policy._extract_json(raw) == expected


@pytest.mark.parametrize(
    ("backend", "payload", "expected"),
    [
        ("gemini", {"candidates": [{"content": {"parts": [{"text": "gemini"}]}}]}, "gemini"),
        ("openai", {"choices": [{"message": {"content": "openai"}}]}, "openai"),
        ("anthropic", {"content": [{"text": "anthropic"}]}, "anthropic"),
    ],
)
def test_provider_calls_build_requests_and_extract_text(monkeypatch, backend, payload, expected) -> None:
    import httpx

    captured: dict[str, Any] = {}
    response = Response(payload)

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return response

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("HYDRA_GEMINI_MODEL", "gemini-test")

    result = getattr(policy, f"_call_{backend}")("secret", "prompt")

    assert result == expected
    assert response.raised is True
    assert "prompt" in str(captured)
    assert "secret" in str(captured)
    if backend == "gemini":
        assert "gemini-test" in captured["url"]
        assert captured["json"]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    else:
        assert captured["headers"]


@pytest.mark.asyncio
async def test_value_seeking_done_with_no_answer_reprompts_to_gather(monkeypatch) -> None:
    """A value-seeking goal ('how many...?') answered with a bare done and NO
    answer must be re-prompted to act: the policy returns the tool the re-prompt
    chooses, so the agent keeps gathering instead of stopping empty (C13/C20)."""
    calls = {"n": 0}

    async def replies(prompt, *, vault=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"done": true}'  # premature empty done
        return '{"tool": "extract_page_content", "args": {}}'  # re-prompt -> act

    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setattr(policy, "async_call_llm", replies)

    p = policy.LLMPolicy()
    decision = await p("How many quotes are shown and name one author?",
                       [{"name": "extract_page_content", "description": "", "parameters": {}}], [])
    assert decision == ("extract_page_content", {})
    assert calls["n"] == 2  # re-prompted once


@pytest.mark.asyncio
async def test_value_seeking_reprompt_accepts_supplied_answer(monkeypatch) -> None:
    """If the re-prompt makes the model actually state the value, use it."""
    calls = {"n": 0}

    async def replies(prompt, *, vault=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"done": true}'
        return '{"done": true, "answer": "10 quotes; Albert Einstein"}'

    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setattr(policy, "async_call_llm", replies)

    p = policy.LLMPolicy()
    decision = await p("How many quotes are shown?",
                       [{"name": "extract_page_content", "description": "", "parameters": {}}], [])
    assert decision == ("done", {"answer": "10 quotes; Albert Einstein"})


@pytest.mark.asyncio
async def test_action_goal_bare_done_is_not_nagged(monkeypatch) -> None:
    """A pure SINGLE-action goal (no value requested) answered with a bare done
    is honored immediately -- the value-seeking guard must not fire on it.
    (A MULTI-action goal with un-executed named actions is now legitimately
    steered once by the goal-action coverage gate -- see
    test_bare_done_on_multiaction_goal_is_steered -- so this test uses a
    single-action goal, which neither guard touches.)"""
    calls = {"n": 0}

    async def replies(prompt, *, vault=None):
        calls["n"] += 1
        return '{"done": true}'

    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setattr(policy, "async_call_llm", replies)

    p = policy.LLMPolicy()
    decision = await p("Add the backpack to the cart",
                       [{"name": "click_add", "description": "", "parameters": {}}], [])
    assert decision is None
    assert calls["n"] == 1  # no re-prompt


@pytest.mark.asyncio
async def test_value_seeking_persist_stops_nagging_after_cap(monkeypatch) -> None:
    """Past the early-step cap, an answerless done on a value-seeking goal is
    accepted (no thrash) rather than re-prompted forever."""
    calls = {"n": 0}

    async def replies(prompt, *, vault=None):
        calls["n"] += 1
        return '{"done": true}'

    monkeypatch.setenv("OPENAI_API_KEY", "key")
    monkeypatch.setattr(policy, "async_call_llm", replies)

    long_history = [{"success": True, "tool": f"t{i}"} for i in range(policy._VALUE_SEEKING_PERSIST_MAX_HISTORY)]
    p = policy.LLMPolicy()
    decision = await p("How many books are listed?",
                       [{"name": "extract_page_content", "description": "", "parameters": {}}], long_history)
    assert decision is None
    assert calls["n"] == 1  # capped: no re-prompt


def test_explicit_driver_endpoint_outranks_ambient_gemini_vision_key(monkeypatch) -> None:
    """When the operator explicitly configures a generic driver endpoint
    (HYDRA_LLM_BASE_URL + key, e.g. Azure/Kimi), it must drive -- OUTRANKING an
    ambient GEMINI_API_KEY that is only present as the VISION credential. Guards
    against silently driving with Gemini when a Kimi endpoint was selected."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "vision-only")
    monkeypatch.setenv(
        "HYDRA_LLM_BASE_URL",
        "https://x-resource.services.ai.azure.com/models/chat/completions?api-version=2024-05-01-preview",
    )
    monkeypatch.setenv("HYDRA_LLM_API_KEY", "azure-kimi-key")

    assert policy._configured_provider() == "openai"

    # But with NO explicit endpoint, an ambient Gemini key still drives (unchanged).
    monkeypatch.delenv("HYDRA_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("HYDRA_LLM_API_KEY", raising=False)
    assert policy._configured_provider() == "gemini"


def test_gemini_default_model_is_working_not_the_broken_flash_latest(monkeypatch) -> None:
    """Regression: the default driving model must NOT be gemini-flash-latest,
    which now returns HTTP 400 ("invalid argument") -- a broken default silently
    collapsed every LLM-driven run to a no-op "done". With no override the call
    must target gemini-2.5-flash (works with thinkingBudget=0)."""
    import httpx

    captured: dict[str, Any] = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return Response({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.delenv("HYDRA_GEMINI_MODEL", raising=False)
    monkeypatch.delenv("HYDRA_GEMINI_THINKING_BUDGET", raising=False)

    assert policy._call_gemini("secret", "prompt") == "ok"
    assert "gemini-2.5-flash" in captured["url"]
    assert "gemini-flash-latest" not in captured["url"]
    # flash works with thinking OFF.
    assert captured["json"]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


def test_gemini_pro_model_auto_enables_thinking_when_budget_unset(monkeypatch) -> None:
    """gemini-2.5-pro 400s on thinkingBudget=0 ("only works in thinking mode").
    Selecting a pro model without an explicit positive budget must auto-use -1
    (dynamic) so the call succeeds instead of hard-failing the run."""
    import httpx

    captured: dict[str, Any] = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return Response({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("HYDRA_GEMINI_MODEL", "gemini-2.5-pro")
    monkeypatch.delenv("HYDRA_GEMINI_THINKING_BUDGET", raising=False)

    assert policy._call_gemini("secret", "prompt") == "ok"
    assert captured["json"]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": -1}


@pytest.mark.asyncio
async def test_policy_retries_transient_llm_error_instead_of_false_done(monkeypatch) -> None:
    """A SINGLE transient LLM failure must not collapse the run to a silent
    "done": the policy retries and returns the real decision. Regression for the
    saucedemo login that executed nothing because the driver 400'd once on turn
    1 and the loop read the resulting None as completion."""
    calls = {"n": 0}

    async def flaky(prompt, *, vault=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("HTTP 400 transient")
        return '{"tool": "input_username", "args": {"value": "alice"}}'

    monkeypatch.setattr(policy, "async_call_llm", flaky)
    monkeypatch.setattr(policy, "_LLM_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setenv("OPENAI_API_KEY", "key")

    p = policy.LLMPolicy()
    decision = await p("log in as alice", [{"name": "input_username", "description": "", "parameters": {}}], [])

    assert decision == ("input_username", {"value": "alice"})
    assert calls["n"] == 2  # retried once, then succeeded


@pytest.mark.asyncio
async def test_policy_retries_unparseable_reply_then_succeeds(monkeypatch) -> None:
    """One unparseable reply must be re-prompted (JSON-only nudge), not treated
    as done."""
    calls = {"n": 0}

    async def noisy(prompt, *, vault=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return "Sure! I'll click the button now."  # no JSON -> parse miss
        return '{"tool": "click_login", "args": {}}'

    monkeypatch.setattr(policy, "async_call_llm", noisy)
    monkeypatch.setattr(policy, "_LLM_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setenv("OPENAI_API_KEY", "key")

    p = policy.LLMPolicy()
    decision = await p("click login", [{"name": "click_login", "description": "", "parameters": {}}], [])

    assert decision == ("click_login", {})
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_policy_gives_up_to_none_only_after_exhausting_attempts(monkeypatch) -> None:
    """A genuinely persistent outage still degrades to None (accept the
    deterministic/forced-primary fallback) -- but only after the full attempt
    budget, never on the first failure."""
    calls = {"n": 0}

    async def always_fail(prompt, *, vault=None):
        calls["n"] += 1
        raise RuntimeError("persistent outage")

    monkeypatch.setattr(policy, "async_call_llm", always_fail)
    monkeypatch.setattr(policy, "_LLM_RETRY_BACKOFF_S", 0.0)
    monkeypatch.setenv("OPENAI_API_KEY", "key")

    p = policy.LLMPolicy()
    decision = await p("do a thing", [{"name": "t", "description": "", "parameters": {}}], [])

    assert decision is None
    assert calls["n"] == policy._LLM_DECISION_ATTEMPTS


def test_azure_foundry_endpoint_uses_api_key_header(monkeypatch) -> None:
    import httpx

    captured: dict[str, Any] = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return Response({"model": "deployment", "choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv(
        "HYDRA_LLM_BASE_URL",
        "https://resource.services.ai.azure.com/models/chat/completions?api-version=test",
    )

    assert policy._call_openai("AZURE_KEY_CANARY", "prompt") == "ok"
    assert captured["headers"]["api-key"] == "AZURE_KEY_CANARY"
    assert "Authorization" not in captured["headers"]


def _openai_env(monkeypatch, *, base: str = "2048", ceiling: str = "8192") -> None:
    """Configure the OpenAI-compatible (Azure) path with an explicit budget."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv(
        "HYDRA_LLM_BASE_URL",
        "https://r.services.ai.azure.com/models/chat/completions?api-version=t",
    )
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS", base)
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS_CEILING", ceiling)


def test_call_openai_escalates_budget_on_reasoning_truncation(monkeypatch) -> None:
    """A reasoning model can consume the whole completion budget on internal
    thinking and return EMPTY content with finish_reason=='length' (the reasoning
    was truncated before it could emit the final JSON action). _call_openai must
    self-heal: retry with a bigger budget so the model has room to finish.

    The retry now jumps STRAIGHT TO THE CEILING rather than doubling. A model that
    exhausted this budget on thinking will almost always exhaust 2x too, so doubling
    bought an extra full send of the whole prompt for nothing: measured live on a
    12,579-char board prompt, Kimi walked 2048 -> 4096 -> 8192 (three sends, 86.7s for
    ONE decision) where the keyless path answers in ~8s. After the change the same
    prompt costs 41.5s. The FIRST call is unchanged -- raising the initial budget
    regressed C21 live (pass @2048, fail @4096)."""
    import httpx

    _openai_env(monkeypatch, base="2048", ceiling="8192")
    budgets: list[int] = []

    def fake_post(url, **kwargs):
        budgets.append(kwargs["json"]["max_tokens"])
        if len(budgets) == 1:
            return Response(
                {
                    "choices": [
                        {
                            "message": {"content": "", "reasoning_content": "We need to think…"},
                            "finish_reason": "length",
                        }
                    ]
                }
            )
        return Response(
            {
                "choices": [
                    {
                        "message": {"content": '{"tool": "click_login", "args": {}}'},
                        "finish_reason": "stop",
                    }
                ]
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = policy._call_openai("K", "prompt")
    assert out == '{"tool": "click_login", "args": {}}'
    assert budgets == [2048, 8192]  # straight to the ceiling; one retry, not two


def test_call_openai_bounds_escalation_at_ceiling_then_falls_back(monkeypatch) -> None:
    """When the model keeps truncating, escalation stops at the ceiling (no
    unbounded retry loop) and the reasoning fallback is returned so the caller
    still sees something to parse."""
    import httpx

    _openai_env(monkeypatch, base="2048", ceiling="4096")
    budgets: list[int] = []

    def fake_post(url, **kwargs):
        budgets.append(kwargs["json"]["max_tokens"])
        return Response(
            {
                "choices": [
                    {
                        "message": {"content": "", "reasoning_content": "still thinking, no JSON"},
                        "finish_reason": "length",
                    }
                ]
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = policy._call_openai("K", "prompt")
    assert budgets == [2048, 4096]  # 2048 → 4096 (ceiling) then stop
    assert out == "still thinking, no JSON"  # reasoning fallback preserved


def test_call_openai_no_escalation_on_clean_stop(monkeypatch) -> None:
    """A normal, terse reply (finish_reason=='stop') returns on the first call —
    the budget is a ceiling, not a target, so an easy turn costs one call."""
    import httpx

    _openai_env(monkeypatch, base="2048", ceiling="8192")
    budgets: list[int] = []

    def fake_post(url, **kwargs):
        budgets.append(kwargs["json"]["max_tokens"])
        return Response(
            {"choices": [{"message": {"content": '{"done": true}'}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = policy._call_openai("K", "prompt")
    assert out == '{"done": true}'
    assert budgets == [2048]  # no escalation on a clean reply


def test_call_openai_large_prompt_still_starts_at_configured_budget(monkeypatch) -> None:
    """The initial-budget bump for large prompts (88788d4) was REVERTED: it made
    the reasoning model over-produce and end a turn with 0 tool calls (regressed
    C21 live). A large prompt now starts at the CONFIGURED budget, same as a small
    one -- b7c6ad4's escalation-on-truncation still handles a genuinely truncated
    turn."""
    import httpx

    _openai_env(monkeypatch, base="2048", ceiling="8192")
    budgets: list[int] = []

    def fake_post(url, **kwargs):
        budgets.append(kwargs["json"]["max_tokens"])
        return Response(
            {"choices": [{"message": {"content": '{"done": true}'}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    out = policy._call_openai("K", "x" * 7000)
    assert out == '{"done": true}'
    assert budgets == [2048]  # no large-prompt bump; starts at configured budget


def test_call_openai_small_prompt_keeps_configured_budget(monkeypatch) -> None:
    """A normal-size prompt is unchanged -- the higher-start heuristic is scoped
    to large prompts only."""
    import httpx

    _openai_env(monkeypatch, base="2048", ceiling="8192")
    budgets: list[int] = []

    def fake_post(url, **kwargs):
        budgets.append(kwargs["json"]["max_tokens"])
        return Response(
            {"choices": [{"message": {"content": '{"done": true}'}, "finish_reason": "stop"}]}
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    policy._call_openai("K", "a short decision prompt")
    assert budgets == [2048]  # unchanged for a normal prompt


def test_vision_call_sends_inline_data_and_respects_model_override(monkeypatch) -> None:
    import base64 as _b64
    import httpx

    _clear_keys(monkeypatch)
    captured: dict[str, Any] = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return Response(
            {
                "candidates": [{"content": {"parts": [{"text": "VISION_ANSWER"}]}}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("GEMINI_VISION_MODEL", "gemini-vision-test")

    result = policy._call_gemini_vision(
        "VKEY_CANARY", "what value is shown?", b"\x89PNGraw", "image/png"
    )

    assert result == "VISION_ANSWER"
    # (b) GEMINI_VISION_MODEL overrides the default in the request URL.
    assert "gemini-vision-test" in captured["url"]
    assert "VKEY_CANARY" in captured["url"]
    # (a) the request carries an inline_data image part alongside the text.
    parts = captured["json"]["contents"][0]["parts"]
    assert {"text": "what value is shown?"} in parts
    inline = next(p["inline_data"] for p in parts if "inline_data" in p)
    assert inline["mime_type"] == "image/png"
    assert _b64.b64decode(inline["data"]) == b"\x89PNGraw"
    # (d) last_model_used() reports the vision model actually used.
    assert policy.last_model_used() == "gemini-vision-test"
    # real per-call usage was recorded from usageMetadata.
    assert policy.last_usage() == {"prompt_tokens": 5, "completion_tokens": 3}


def test_vision_call_defaults_to_gemini_2_5_flash(monkeypatch) -> None:
    import httpx

    monkeypatch.delenv("GEMINI_VISION_MODEL", raising=False)
    captured: dict[str, Any] = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return Response({"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    assert policy._call_gemini_vision("K", "p", b"img") == "ok"
    assert "gemini-2.5-flash" in captured["url"]


def test_has_vision_key_gated_strictly_on_gemini_key(monkeypatch) -> None:
    # (c) has_vision_key() is False with no GEMINI_API_KEY -- and a configured
    # OpenAI/Anthropic key must NEVER imply vision.
    _clear_keys(monkeypatch)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert policy.has_vision_key() is False
    monkeypatch.setenv("OPENAI_API_KEY", "openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic")
    assert policy.has_vision_key() is False
    monkeypatch.setenv("GEMINI_API_KEY", "gemini")
    assert policy.has_vision_key() is True


def test_vision_call_rejects_unexpected_response_shape(monkeypatch) -> None:
    import httpx

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: Response({}))
    with pytest.raises(ValueError, match="Unexpected Gemini vision"):
        policy._call_gemini_vision("K", "p", b"img")


def test_text_gemini_path_body_unchanged_no_image_part(monkeypatch) -> None:
    # (e) the text path (_call_gemini) request body is unchanged: exactly one
    # text part, no inline_data anywhere.
    import httpx

    captured: dict[str, Any] = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return Response({"candidates": [{"content": {"parts": [{"text": "t"}]}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.delenv("HYDRA_GEMINI_MODEL", raising=False)
    policy._call_gemini("K", "prompt")
    parts = captured["json"]["contents"][0]["parts"]
    assert parts == [{"text": "prompt"}]
    assert "inline_data" not in json.dumps(captured["json"])


@pytest.mark.asyncio
async def test_async_vision_call_consumes_key_through_h6(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    vault = SecurityVault(key=b"V" * 32)
    vault.set_secret(
        policy.llm_secret_name("gemini"),
        "GEMINI_VISION_CANARY",
        tool="llm:gemini",
    )
    calls: list[tuple[str, str, bytes, str]] = []
    monkeypatch.setattr(
        policy,
        "_call_gemini_vision",
        lambda key, prompt, image_bytes, mime_type="image/png": calls.append(
            (key, prompt, image_bytes, mime_type)
        )
        or "ANSWER",
    )

    result = await policy.async_call_llm_vision("q", b"imgbytes", vault=vault)

    assert result == "ANSWER"
    assert calls == [("GEMINI_VISION_CANARY", "q", b"imgbytes", "image/png")]


@pytest.mark.asyncio
async def test_async_vision_call_requires_gemini_key(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    with pytest.raises(RuntimeError, match="requires a gemini credential"):
        await policy.async_call_llm_vision("q", b"img")


@pytest.mark.asyncio
async def test_async_llm_call_consumes_key_through_h6(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    vault = SecurityVault(key=b"L" * 32)
    vault.set_secret(
        policy.llm_secret_name("openai"),
        "LLM_KEY_CANARY",
        tool="llm:openai",
    )
    calls = []
    monkeypatch.setattr(
        policy,
        "_call_openai",
        lambda key, prompt: calls.append((key, prompt)) or '{"done":true}',
    )

    result = await policy.async_call_llm("prompt", vault=vault)

    assert result == '{"done":true}'
    assert calls == [("LLM_KEY_CANARY", "prompt")]


@pytest.mark.parametrize(
    ("backend", "payload"),
    [("gemini", {}), ("openai", {"choices": []}), ("anthropic", {"content": []})],
)
def test_provider_calls_reject_unexpected_response_shapes(monkeypatch, backend, payload) -> None:
    import httpx

    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: Response(payload))
    with pytest.raises(ValueError, match="Unexpected"):
        getattr(policy, f"_call_{backend}")("secret", "prompt")


def test_completion_heuristic_requires_three_recent_failures() -> None:
    # Real orchestrator/call_tool result vocabulary: a failure carries
    # success=False (or status="failed"); a completed step carries
    # success=True / status="completed" and must NEVER count as a failure. The
    # prior test used a synthetic "failure"/"success" vocabulary that never
    # occurs in production, which is exactly what made the old heuristic
    # (`status not in ("success",)`) count every SUCCESSFUL step as a failure
    # and halt a healthy multi-step run (e.g. a 4-step form fill) after 3 steps.
    assert policy._looks_done("goal", []) is False
    assert policy._looks_done("goal", [{"success": False}] * 2) is False
    assert policy._looks_done(
        "goal",
        [
            {"success": True, "status": "completed"},
            *([{"success": False, "status": "failed"}] * 3),
        ],
    ) is True
    # Any number of genuinely-successful steps must NOT trip the stall halt.
    assert policy._looks_done(
        "goal", [{"success": True, "status": "completed"}] * 5
    ) is False


def test_completion_heuristic_ignores_synthetic_correction_failures() -> None:
    history = [
        {"tool": "upload_file_upload", "success": True, "status": "completed"},
        {"tool": "done", "success": False, "status": "failed"},
        {"tool": "actuator_preferred", "success": False, "status": "failed"},
        {"tool": "read_substitution_guard", "success": False, "status": "failed"},
    ]

    assert policy._looks_done("Upload, compress, and download the PDF.", history) is False


def test_completion_heuristic_still_counts_executed_tool_failures() -> None:
    history = [
        {"tool": "navigate_checkout", "success": False, "status": "failed"},
        {"tool": "click_checkout", "success": False, "status": "failed"},
        {"tool": "submit_checkout", "success": False, "status": "failed"},
    ]

    assert policy._looks_done("Complete checkout.", history) is True


def test_completion_heuristic_requires_consecutive_executed_failures() -> None:
    history = [
        {"tool": "navigate_cart", "success": False, "status": "failed"},
        {"tool": "read_cart", "success": True, "status": "completed"},
        {"tool": "click_checkout", "success": False, "status": "failed"},
        {"tool": "submit_checkout", "success": False, "status": "failed"},
    ]

    assert policy._looks_done("Complete checkout.", history) is False


def test_completion_heuristic_uses_explicit_execution_provenance() -> None:
    history = [
        {"tool": "navigate_cart", "success": False, "status": "failed"},
        {"tool": "click_checkout", "success": False, "status": "failed"},
        {
            "tool": "invented_tool_name",
            "success": False,
            "status": "failed",
            "executed": False,
            "synthetic": True,
        },
    ]

    assert policy._looks_done("Complete checkout.", history) is False


@pytest.mark.asyncio
async def test_llm_policy_decision_and_stop_paths(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    with pytest.raises(RuntimeError, match="no LLM API key"):
        policy.LLMPolicy()

    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "search", "parameters": {"properties": {}}}]

    assert await instance("goal", [], []) is None
    assert await instance("goal", tools, [{"success": False, "status": "failed"}] * 3) is None

    decisions = iter(
        [
            RuntimeError("offline"),
            "not json",
            '{"done":true}',
            '{"args":{}}',
            '{"tool":"search","args":"bad"}',
            '{"tool":"search","args":{"q":"hydra"}}',
        ]
    )

    def fake_call(prompt: str) -> str:
        value = next(decisions)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(policy, "_call_llm", fake_call)
    monkeypatch.setattr(policy, "_LLM_RETRY_BACKOFF_S", 0.0)
    # New retry contract: a transient error and an unparseable reply are RETRIED
    # within a single __call__ (not collapsed to None on first hiccup). So the
    # first invocation consumes offline->"not json"->'{"done":true}' and returns
    # None (a genuine done). Subsequent invocations each consume one item:
    assert await instance("goal", tools, []) is None  # offline, not-json, then done
    assert await instance("goal", tools, []) is None  # {"args":{}} -> missing tool (not retried)
    assert await instance("goal", tools, []) == ("search", {})  # bad args -> {}
    assert await instance("goal", tools, []) == ("search", {"q": "hydra"})


@pytest.mark.asyncio
async def test_premature_done_reprompts_and_continues(monkeypatch) -> None:
    """A done whose answer admits remaining steps, on a multi-action goal, is
    rejected: the policy re-prompts once and continues with the next action."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "add_to_cart", "parameters": {"properties": {}}}]
    goal = "Log in, then add the cheapest item to the cart, and check out."
    responses = iter([
        '{"done": true, "answer": "Successfully logged in. The next steps are '
        'to add the item to the cart and check out."}',
        '{"tool": "add_to_cart", "args": {}}',
    ])
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: next(responses))
    history = [{"tool": "submit_form_login", "status": "success", "success": True}]
    assert await instance(goal, tools, history) == ("add_to_cart", {})


@pytest.mark.asyncio
async def test_premature_done_accepted_when_model_insists(monkeypatch) -> None:
    """If the re-prompt still says done, accept it -- never loop on the guard."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "add_to_cart", "parameters": {"properties": {}}}]
    goal = "Log in, then add the cheapest item to the cart, and check out."
    ans = "Logged in. The next steps are to add to cart."
    responses = iter([
        '{"done": true, "answer": "%s"}' % ans,
        '{"done": true, "answer": "%s"}' % ans,
    ])
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: next(responses))
    history = [{"status": "success", "success": True}]
    assert await instance(goal, tools, history) == ("done", {"answer": ans})


@pytest.mark.asyncio
async def test_genuine_done_not_rejected(monkeypatch) -> None:
    """A normal final answer (no incompletion phrases) is accepted unchanged --
    the guard must not fire on a legitimately-complete multi-action goal."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "search", "parameters": {"properties": {}}}]
    goal = "Log in and add an item to the cart."
    monkeypatch.setattr(
        policy, "_call_llm",
        lambda prompt: '{"done": true, "answer": "The item was added to the cart."}',
    )
    history = [{"status": "success", "success": True}]
    assert await instance(goal, tools, history) == (
        "done", {"answer": "The item was added to the cart."}
    )


@pytest.mark.asyncio
async def test_premature_done_guard_catches_did_not_execute(monkeypatch) -> None:
    """The widened incompletion phrases catch a done-answer that admits an
    UNFINISHED action (the C10 kayak 'did not ... execute the search')."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "click_search", "parameters": {"properties": {}}}]
    goal = "Search a flight from JFK to LAX, sort by price, and state the cheapest fare."
    responses = iter([
        '{"done": true, "answer": "Selected New York and Los Angeles but did not '
        'specify the airports, select a date, or execute the search."}',
        '{"tool": "click_search", "args": {}}',
    ])
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: next(responses))
    history = [{"tool": "click_one_way", "status": "success", "success": True}]
    assert await instance(goal, tools, history) == ("click_search", {})


# ---------------------------------------------------------------------------
# Goal-action coverage gate (premature-done gate #2 -- the C24 checkout stop).
# The answer-text guard above only fires when the done-ANSWER admits remaining
# work; a confident/bland (or absent) answer sailed through even though the
# goal still named un-executed actions (open cart -> Checkout -> Finish).
# ---------------------------------------------------------------------------

C24_GOAL = (
    "Log in to saucedemo.com with username 'standard_user' and password "
    "'secret_sauce', add the cheapest item to the cart, open the cart, click "
    "Checkout, fill in the checkout information with any test values, and "
    "click Finish to place the order."
)


def _c24_history_through_add_to_cart() -> list[dict[str, Any]]:
    """The exact live C24 trace at the premature done (board_012cd97)."""
    return [
        {"tool": "extract_page_content", "step": 1, "status": "success",
         "success": True, "details": "Content extracted"},
        {"tool": "input_username", "step": 2, "status": "success",
         "success": True, "details": "Entered value into 'Username'"},
        {"tool": "input_password", "step": 3, "status": "success",
         "success": True, "details": "Entered value into 'Password'"},
        {"tool": "click_login", "step": 4, "status": "success",
         "success": True, "details": "Clicked 'Login'"},
        {"tool": "click_add_to_cart_sauce_labs_onesie", "step": 5,
         "status": "success", "success": True,
         "details": "Clicked 'Add to cart'"},
    ]


def _c24_history_through_finish() -> list[dict[str, Any]]:
    return _c24_history_through_add_to_cart() + [
        {"tool": "click_shopping_cart_link", "status": "success",
         "success": True, "details": "Clicked 'Shopping cart'"},
        {"tool": "click_checkout", "status": "success", "success": True,
         "details": "Clicked 'Checkout'"},
        {"tool": "input_first_name", "status": "success", "success": True,
         "details": "Entered value into 'First Name'"},
        {"tool": "click_continue", "status": "success", "success": True,
         "details": "Clicked 'Continue'"},
        {"tool": "click_finish", "status": "success", "success": True,
         "details": "Clicked 'Finish'"},
    ]


def test_uncovered_goal_actions_c24_after_add_to_cart() -> None:
    uncovered = policy._uncovered_goal_actions(
        C24_GOAL, _c24_history_through_add_to_cart()
    )
    assert uncovered, "cart -> checkout -> fill -> finish are still pending"
    joined = " | ".join(uncovered)
    assert "open the cart" in joined
    assert "checkout" in joined
    assert "finish" in joined
    # login and add-to-cart WERE executed -- they must not be steered again
    assert "log in" not in joined
    assert not any(u.startswith("add ") for u in uncovered)


def test_uncovered_goal_actions_empty_when_checkout_completed() -> None:
    # Goal-order aware: covering the FINAL named action ("click Finish") moots
    # noisy middle clauses ("fill in the checkout information") whose keyword
    # match against typed-field steps is unreliable.
    assert policy._uncovered_goal_actions(C24_GOAL, _c24_history_through_finish()) == []


def _c24_bridge_history(element_map: dict[str, Any]) -> list[dict[str, Any]]:
    return _c24_history_through_add_to_cart() + [
        {"tool": "click_shopping_cart_link", "status": "completed",
         "success": True, "result": {"action": "click"}},
        {"tool": "click_checkout", "status": "completed",
         "success": True, "result": {"action": "click"}},
        {"tool": "input_first_name", "status": "completed",
         "success": True, "result": {"action": "type"}},
        {"tool": "input_last_name", "status": "completed",
         "success": True, "result": {"action": "type"}},
        {"tool": "input_zippostal_code", "status": "completed",
         "success": True, "result": {"action": "type"}},
        {"tool": "mark_visual_elements", "status": "completed",
         "success": True, "result": {"action": "visual_mark"},
         "element_map": element_map},
    ]


def test_checkout_bridge_selects_unique_continue_and_rejects_reverse_controls() -> None:
    tools = [{"name": "click_marked_element", "parameters": {"properties": {}}}]
    history = _c24_bridge_history({
        "5": {"label": "Continue", "tag": "input", "type": "submit"},
        "6": {"label": "Cancel", "tag": "button", "type": "button"},
    })
    assert policy._deterministic_marked_bridge(C24_GOAL, tools, history) == (
        "click_marked_element", {"id": 5}
    )

    reverse_only = _c24_bridge_history({
        "4": {"label": "Back", "tag": "button", "type": "button"},
        "6": {"label": "Cancel", "tag": "button", "type": "button"},
    })
    assert policy._deterministic_marked_bridge(C24_GOAL, tools, reverse_only) is None


def test_checkout_bridge_waits_for_visible_inputs() -> None:
    history = _c24_bridge_history({
        "5": {"label": "Continue", "tag": "input", "type": "submit"},
    })
    history = history[:7] + history[-1:]
    tools = [
        {"name": "click_marked_element", "parameters": {"properties": {}}},
        {"name": "input_last_name", "meta": {"action": "type"}},
        {"name": "input_zippostal_code", "meta": {"action": "type"}},
    ]
    assert policy._deterministic_marked_bridge(C24_GOAL, tools, history) is None


def test_kernel_completion_requires_named_semantic_prerequisites() -> None:
    goal = "Open the cart, verify the total, and click Checkout."
    history = [
        {"tool": "click_shopping_cart_link", "status": "completed",
         "success": True, "result": {"action": "click"}},
        {"tool": "click_checkout", "status": "completed", "success": True,
         "result": {"action": "click"},
         "verification": {"passed": True, "status": "passed"}},
    ]
    assert policy.interaction_goal_completion_proven(goal, history) is False


def test_uncovered_goal_actions_off_for_single_action_and_read_goals() -> None:
    assert policy._uncovered_goal_actions("Click the login button.", []) == []
    assert policy._uncovered_goal_actions(
        "Find the current population of Tokyo and state it.", []
    ) == []
    # the misleading hamburger click must NOT cover "open the cart"
    history = [
        {"tool": "submit_form_login", "status": "success", "success": True,
         "details": "Filled 2 field(s) and submitted the form."},
        {"tool": "click_add_to_cart_sauce_labs_onesie", "status": "success",
         "success": True, "details": "Clicked 'Add to cart'"},
        {"tool": "click_open_menu_all_items", "status": "success",
         "success": True, "details": "Clicked 'Open Menu'"},
    ]
    uncovered = policy._uncovered_goal_actions(C24_GOAL, history)
    assert any("open the cart" in u for u in uncovered)


def test_pdf_import_export_goal_keeps_download_as_a_required_action() -> None:
    goal = "Upload local report.pdf, click Compress PDF, and download the result."

    assert [
        clause["verb"] for clause in policy._goal_interaction_clauses(goal)
    ] == ["upload", "click", "download"]

    after_upload = [
        {
            "tool": "upload_file_upload",
            "status": "completed",
            "success": True,
            "args": {"path": "report.pdf"},
        }
    ]
    assert policy._uncovered_goal_actions(goal, after_upload) == [
        "click compress pdf",
        "download the result",
    ]

    after_compress = after_upload + [
        {
            "tool": "click_marked_element",
            "status": "completed",
            "success": True,
            "details": "Clicked 'Compress PDF'",
        }
    ]
    assert policy._uncovered_goal_actions(goal, after_compress) == [
        "download the result",
    ]

    after_download_click = after_compress + [
        {
            "tool": "download_file_download",
            "status": "completed",
            "success": True,
            "details": "Downloaded compressed PDF",
        }
    ]
    assert policy._uncovered_goal_actions(goal, after_download_click) == [
        "download the result",
    ]

    after_verified_download = after_compress + [
        {
            "tool": "click_download_pdf",
            "status": "completed",
            "success": True,
            "trace_index": 7,
            "result": {
                "action": "click",
                "browser_downloads": [
                    {
                        "path": "compressed-report.pdf",
                        "browser_download": True,
                        "completed": True,
                        "trigger_trace_index": 7,
                    }
                ],
            },
        }
    ]
    assert policy._uncovered_goal_actions(goal, after_verified_download) == []


def test_upload_coverage_requires_set_input_files() -> None:
    goal = "Upload report.pdf, click Compress PDF, and download the result."
    clicked_upload = [
        {
            "tool": "click_upload_pdf",
            "status": "completed",
            "success": True,
            "result": {"action": "click"},
            "details": "Clicked upload report.pdf",
        }
    ]

    assert policy._uncovered_goal_actions(goal, clicked_upload)[0] == "upload report.pdf"


@pytest.mark.parametrize(
    "upload_entry",
    [
        {
            "tool": "upload_file_upload",
            "status": "failed",
            "success": False,
            "result": {"action": "set_input_files"},
            "args": {"path": "report.pdf"},
        },
        {
            "tool": "upload_file_upload",
            "status": "completed",
            "success": True,
            "result": {"action": "set_input_files", "path": "other.pdf"},
            "args": {"path": "other.pdf"},
        },
        {
            "tool": "upload_file_upload",
            "status": "completed",
            "success": True,
            "executed": False,
            "synthetic": True,
            "result": {"action": "set_input_files", "path": "report.pdf"},
            "args": {"path": "report.pdf"},
        },
    ],
)
def test_upload_coverage_requires_successful_executed_matching_file(
    upload_entry: dict[str, object],
) -> None:
    goal = "Upload report.pdf, click Compress PDF, and download the result."

    assert policy._uncovered_goal_actions(goal, [upload_entry])[0] == "upload report.pdf"


def test_unrelated_download_cannot_complete_or_skip_an_ordered_workflow() -> None:
    goal = "Upload report.pdf, click Compress PDF, and download the result."
    unrelated_download = {
        "tool": "click_download_advertisement",
        "status": "completed",
        "success": True,
        "result": {
            "action": "click",
            "details": "Clicked Download advertisement",
            "browser_downloads": [
                {
                    "browser_download": True,
                    "completed": True,
                    "path": "ad.exe",
                    "suggested_filename": "ad.exe",
                }
            ],
        },
    }

    assert policy._uncovered_goal_actions(goal, [unrelated_download]) == [
        "upload report.pdf",
        "click compress pdf",
        "download the result",
    ]


def test_later_valid_download_does_not_erase_missing_prerequisite_actions() -> None:
    goal = "Upload report.pdf, click Compress PDF, and download the result."
    early_download = {
        "tool": "click_download_compressed_pdf",
        "status": "completed",
        "success": True,
        "result": {
            "action": "click",
            "details": "Clicked Download compressed PDF",
            "browser_downloads": [
                {
                    "browser_download": True,
                    "completed": True,
                    "path": "compressed-report.pdf",
                    "suggested_filename": "compressed-report.pdf",
                }
            ],
        },
    }

    assert policy._uncovered_goal_actions(goal, [early_download]) == [
        "upload report.pdf",
        "click compress pdf",
        "download the result",
    ]


def test_goal_hostname_is_not_treated_as_an_expected_download_suffix() -> None:
    goal = "Open https://example.com and download the result."
    history = [
        {
            "tool": "navigate_to_example",
            "status": "completed",
            "success": True,
            "result": {"action": "navigate"},
            "args": {"url": "https://example.com"},
            "details": "Opened https://example.com",
        },
        {
            "tool": "click_download_result",
            "status": "completed",
            "success": True,
            "trace_index": 2,
            "result": {
                "action": "click",
                "browser_downloads": [
                    {
                        "browser_download": True,
                        "completed": True,
                        "trigger_trace_index": 2,
                        "path": "result.zip",
                        "suggested_filename": "result.zip",
                    }
                ],
            },
        },
    ]

    assert policy._uncovered_goal_actions(goal, history) == []


def test_download_evidence_must_be_bound_to_its_triggering_trace() -> None:
    goal = "Upload report.pdf, click Compress PDF, and download the result."
    history = [
        {
            "tool": "upload_file_upload",
            "status": "completed",
            "success": True,
            "result": {"action": "set_input_files", "path": "report.pdf"},
            "args": {"path": "report.pdf"},
        },
        {
            "tool": "click_compress_pdf",
            "status": "completed",
            "success": True,
            "result": {"action": "click"},
            "details": "Clicked Compress PDF",
        },
        {
            "tool": "mark_visual_elements",
            "status": "completed",
            "success": True,
            "trace_index": 9,
            "result": {
                "action": "visual_mark",
                "browser_downloads": [
                    {
                        "browser_download": True,
                        "completed": True,
                        "path": "stale-report.pdf",
                        "suggested_filename": "stale-report.pdf",
                        "trigger_trace_index": 8,
                    }
                ],
            },
        },
    ]

    assert policy._uncovered_goal_actions(goal, history) == ["download the result"]


def test_download_output_format_excludes_the_uploaded_source_format() -> None:
    goal = "Upload source.docx, click Convert to PDF, and download the result."
    prefix = [
        {
            "tool": "upload_file_upload",
            "status": "completed",
            "success": True,
            "result": {"action": "set_input_files", "path": "source.docx"},
            "args": {"path": "source.docx"},
        },
        {
            "tool": "click_convert_to_pdf",
            "status": "completed",
            "success": True,
            "result": {"action": "click"},
            "details": "Clicked Convert to PDF",
        },
    ]
    wrong_output = {
        "tool": "click_download_result",
        "status": "completed",
        "success": True,
        "trace_index": 4,
        "result": {
            "action": "click",
            "browser_downloads": [
                {
                    "browser_download": True,
                    "completed": True,
                    "path": "source.docx",
                    "suggested_filename": "source.docx",
                    "trigger_trace_index": 4,
                }
            ],
        },
    }
    correct_output = {
        **wrong_output,
        "result": {
            "action": "click",
            "browser_downloads": [
                {
                    "browser_download": True,
                    "completed": True,
                    "path": "converted.pdf",
                    "suggested_filename": "converted.pdf",
                    "trigger_trace_index": 4,
                }
            ],
        },
    }

    assert policy._uncovered_goal_actions(goal, prefix + [wrong_output]) == [
        "download the result"
    ]
    assert policy._uncovered_goal_actions(goal, prefix + [correct_output]) == []


def test_successful_press_key_covers_press_clause() -> None:
    goal = "Fill the search field and press Enter."
    history = [
        {
            "tool": "input_search",
            "status": "completed",
            "success": True,
            "result": {"action": "type"},
            "details": "Entered value into Search",
        },
        {
            "tool": "press_enter",
            "status": "completed",
            "success": True,
            "result": {"action": "press_key"},
            "args": {"key": "Enter"},
            "details": "Pressed key 'Enter'",
        },
    ]

    assert policy._uncovered_goal_actions(goal, history) == []


def test_pdf_capture_does_not_cover_compression_action() -> None:
    goal = "Click Compress PDF and download the resulting PDF."
    history = [
        {
            "tool": "save_pdf",
            "status": "completed",
            "success": True,
            "result": {"action": "pdf", "path": "compressed.pdf"},
            "details": "Saved compressed PDF",
        }
    ]

    assert policy._uncovered_goal_actions(goal, history) == [
        "click compress pdf",
        "download the resulting pdf",
    ]


def test_control_inspection_does_not_cover_the_named_click_action() -> None:
    history = _c24_history_through_add_to_cart() + [
        {
            "tool": "evaluate_javascript",
            "status": "completed",
            "success": True,
            "args": {
                "expression": "document.getElementById('checkout').outerHTML",
            },
            "result": {
                "action": "evaluate_js",
                "result": {
                    "text": "Checkout",
                    "id": "checkout",
                    "outerHTML": '<button id="checkout">Checkout</button>',
                },
            },
        }
    ]

    assert "click checkout" in policy._uncovered_goal_actions(C24_GOAL, history)


def test_synthetic_unexecuted_click_does_not_cover_goal_action() -> None:
    goal = "Open the cart and click Checkout."
    history = [
        {
            "tool": "click_shopping_cart_link",
            "status": "completed",
            "success": True,
            "executed": True,
            "result": {"action": "click"},
            "details": "Opened the cart",
        },
        {
            "tool": "click_checkout",
            "status": "completed",
            "success": True,
            "executed": False,
            "synthetic": True,
            "result": {"action": "click"},
            "details": "Clicked Checkout",
        },
    ]

    assert policy._uncovered_goal_actions(goal, history) == ["click checkout"]


@pytest.mark.asyncio
async def test_bland_done_on_multiaction_goal_is_steered(monkeypatch) -> None:
    """THE C24 stop: a confident done after add-to-cart whose answer admits
    nothing must be rejected (the goal still names un-executed actions) and
    the model steered to the next required action."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [
        {"name": "click_shopping_cart_link", "parameters": {"properties": {}}},
        {"name": "extract_page_content", "parameters": {"properties": {}}},
    ]
    prompts: list[str] = []
    responses = iter([
        '{"done": true, "answer": "Added the cheapest item (Sauce Labs Onesie) to the cart."}',
        '{"tool": "click_shopping_cart_link", "args": {}}',
    ])

    def fake(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    monkeypatch.setattr(policy, "_call_llm", fake)
    result = await instance(C24_GOAL, tools, _c24_history_through_add_to_cart())
    assert result == ("click_shopping_cart_link", {})
    # the steer names the remaining goal actions explicitly
    assert "open the cart" in prompts[-1]


@pytest.mark.asyncio
async def test_bare_done_on_multiaction_goal_is_steered(monkeypatch) -> None:
    """A bare done with no answer at all gets the same coverage gate."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "click_shopping_cart_link", "parameters": {"properties": {}}}]
    responses = iter([
        '{"done": true}',
        '{"tool": "click_shopping_cart_link", "args": {}}',
    ])
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: next(responses))
    result = await instance(C24_GOAL, tools, _c24_history_through_add_to_cart())
    assert result == ("click_shopping_cart_link", {})


@pytest.mark.asyncio
async def test_done_accepted_once_final_named_action_covered(monkeypatch) -> None:
    """No false positive: once the goal's final named action was executed, a
    done is accepted on the FIRST call (no steer round-trip)."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "extract_page_content", "parameters": {"properties": {}}}]
    calls: list[str] = []

    def fake(prompt: str) -> str:
        calls.append(prompt)
        return '{"done": true, "answer": "Order placed: Thank you for your order."}'

    monkeypatch.setattr(policy, "_call_llm", fake)
    result = await instance(C24_GOAL, tools, _c24_history_through_finish())
    assert result == ("done", {"answer": "Order placed: Thank you for your order."})
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_coverage_steer_never_loops_on_same_remainder(monkeypatch) -> None:
    """A failed new step is not progress and cannot restart the steer loop."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "click_shopping_cart_link", "parameters": {"properties": {}}}]
    calls: list[str] = []

    def fake(prompt: str) -> str:
        calls.append(prompt)
        return '{"done": true, "answer": "All done."}'

    monkeypatch.setattr(policy, "_call_llm", fake)
    history = _c24_history_through_add_to_cart()
    r1 = await instance(C24_GOAL, tools, history)
    assert r1 == ("done", {"answer": "All done."})
    assert len(calls) == 2  # initial + one steer attempt
    history_with_failure = history + [
        {
            "tool": "mark_visual_elements",
            "status": "failed",
            "success": False,
            "details": "Browser marker failed",
        }
    ]
    r2 = await instance(C24_GOAL, tools, history_with_failure)
    assert r2 == ("done", {"answer": "All done."})
    assert len(calls) == 3  # accepted immediately; no second steer


@pytest.mark.asyncio
async def test_successful_same_page_read_does_not_rearm_coverage_steer(
    monkeypatch,
) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [{"name": "click_shopping_cart_link", "parameters": {"properties": {}}}]
    calls: list[str] = []

    def fake(prompt: str) -> str:
        calls.append(prompt)
        return '{"done": true, "answer": "All done."}'

    monkeypatch.setattr(policy, "_call_llm", fake)
    history = _c24_history_through_add_to_cart()
    assert await instance(C24_GOAL, tools, history) == (
        "done",
        {"answer": "All done."},
    )
    assert len(calls) == 2

    repeated_read = history + [
        {
            "tool": "extract_page_content",
            "status": "success",
            "success": True,
            "details": "Content extracted",
            "output": {"content": "The same product page"},
        }
    ]
    assert await instance(C24_GOAL, tools, repeated_read) == (
        "done",
        {"answer": "All done."},
    )
    assert len(calls) == 3  # one normal decision; no renewed steer call


def test_coverage_progress_signature_tracks_only_changed_progress() -> None:
    base = _c24_history_through_add_to_cart()
    baseline = policy._coverage_progress_signature(base)

    repeated_read = base + [
        {
            "tool": "extract_page_content",
            "status": "success",
            "success": True,
            "output": {"content": "same page"},
        }
    ]
    assert policy._coverage_progress_signature(repeated_read) == baseline

    marked = base + [
        {
            "tool": "mark_visual_elements",
            "status": "success",
            "success": True,
            "element_map": {"6": "Checkout"},
        }
    ]
    marked_signature = policy._coverage_progress_signature(marked)
    assert marked_signature != baseline
    assert policy._coverage_progress_signature(marked + [marked[-1]]) == marked_signature

    changed_mark = marked + [
        {
            "tool": "mark_visual_elements",
            "status": "success",
            "success": True,
            "element_map": {"7": "Finish"},
        }
    ]
    assert policy._coverage_progress_signature(changed_mark) != marked_signature

    opened_menu = base + [
        {
            "tool": "click_open_menu",
            "status": "success",
            "success": True,
            "args": {"target": "Menu"},
        }
    ]
    menu_signature = policy._coverage_progress_signature(opened_menu)
    assert menu_signature != baseline
    assert policy._coverage_progress_signature(opened_menu + [opened_menu[-1]]) == menu_signature

    opened_cart = base + [
        {
            "tool": "click_open_menu",
            "status": "success",
            "success": True,
            "args": {"target": "Cart"},
        }
    ]
    assert policy._coverage_progress_signature(opened_cart) != menu_signature


@pytest.mark.asyncio
async def test_coverage_steer_refires_after_changed_visual_map(
    monkeypatch,
) -> None:
    """A successful discovery step can expose the next control without
    changing semantic goal coverage, so it earns one fresh steer."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [
        {"name": "click_shopping_cart_link", "parameters": {"properties": {}}},
    ]
    responses = iter([
        '{"done": true, "answer": "Added to cart."}',
        '{"tool": "click_shopping_cart_link", "args": {}}',
        '{"done": true, "answer": "Visual controls marked."}',
        '{"tool": "click_shopping_cart_link", "args": {}}',
    ])
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: next(responses))

    history = _c24_history_through_add_to_cart()
    assert await instance(C24_GOAL, tools, history) == (
        "click_shopping_cart_link",
        {},
    )

    history_after_discovery = history + [
        {
            "tool": "mark_visual_elements",
            "status": "success",
            "success": True,
            "details": "Marked 8 visual controls",
            "element_map": {"8": "Open menu"},
        }
    ]
    assert policy._uncovered_goal_actions(
        C24_GOAL, history_after_discovery
    ) == policy._uncovered_goal_actions(C24_GOAL, history)
    assert await instance(C24_GOAL, tools, history_after_discovery) == (
        "click_shopping_cart_link",
        {},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("goal", "executed_history", "element_map", "expected_id"),
    [
        (
            C24_GOAL,
            _c24_history_through_add_to_cart() + [
                {
                    "tool": "click_shopping_cart_link",
                    "status": "completed",
                    "success": True,
                    "result": {"action": "click"},
                    "details": "Opened the cart",
                }
            ],
            {"6": "Checkout"},
            6,
        ),
        (
            "Upload report.pdf, click Compress PDF, and download the result.",
            [
                {
                    "tool": "upload_file_upload",
                    "status": "completed",
                    "success": True,
                    "result": {"action": "set_input_files", "path": "report.pdf"},
                    "args": {"path": "report.pdf"},
                }
            ],
            {3: {"label": "Compress PDF"}},
            3,
        ),
    ],
)
async def test_goal_named_visual_control_is_clicked_before_llm_call(
    monkeypatch,
    goal: str,
    executed_history: list[dict[str, object]],
    element_map: dict[Any, Any],
    expected_id: int,
) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []

    def fake(prompt: str) -> str:
        calls.append(prompt)
        return '{"done": true, "answer": "Stopped."}'

    monkeypatch.setattr(policy, "_call_llm", fake)
    history = executed_history + [
        {
            "tool": "mark_visual_elements",
            "status": "success",
            "success": True,
            "element_map": element_map,
        }
    ]
    tools = [
        {
            "name": "click_marked_element",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
            },
        }
    ]

    assert await instance(goal, tools, history) == (
        "click_marked_element",
        {"id": expected_id},
    )
    assert calls == []


@pytest.mark.asyncio
async def test_duplicate_visual_labels_prefer_the_goal_appropriate_control(
    monkeypatch,
) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []
    monkeypatch.setattr(
        policy,
        "_call_llm",
        lambda prompt: calls.append(prompt) or '{"done": true}',
    )
    history = [
        {
            "tool": "upload_file_upload",
            "status": "completed",
            "success": True,
            "result": {"action": "set_input_files"},
            "args": {"path": "report.pdf"},
        },
        {
            "tool": "mark_visual_elements",
            "status": "completed",
            "success": True,
            "result": {"action": "visual_mark"},
            "element_map": {
                "4": {"label": "COMPRESS PDF", "tag": "a", "has_href": True},
                "11": {"label": "Compress PDF", "tag": "button", "type": "button"},
            },
        },
    ]
    tools = [{"name": "click_marked_element", "parameters": {"properties": {}}}]
    goal = "Upload report.pdf, click Compress PDF, and download the result."

    assert await instance(goal, tools, history) == (
        "click_marked_element",
        {"id": 11},
    )
    assert calls == []


def test_duplicate_download_labels_prefer_direct_link_over_button() -> None:
    goal = "Download the resulting PDF."
    tools = [{"name": "click_marked_element", "parameters": {"properties": {}}}]
    history = [
        {
            "tool": "mark_visual_elements",
            "status": "completed",
            "success": True,
            "result": {"action": "visual_mark"},
            "element_map": {
                "3": {"label": "Download PDF", "tag": "a", "has_href": True},
                "4": {"label": "Download PDF", "tag": "button", "type": "button"},
            },
        }
    ]

    assert policy._deterministic_marked_click(goal, tools, history) == (
        "click_marked_element",
        {"id": 3},
    )


def test_deterministic_download_rejects_a_different_named_object() -> None:
    goal = "Download invoice.pdf."
    mark_tools = [
        {"name": "click_marked_element", "parameters": {"properties": {}}}
    ]
    mark_history = [
        {
            "tool": "mark_visual_elements",
            "status": "completed",
            "success": True,
            "result": {"action": "visual_mark"},
            "element_map": {
                "3": {"label": "Download advertisement", "tag": "a", "has_href": True}
            },
        }
    ]
    compiled_tools = [
        {
            "name": "click_download_advertisement",
            "description": "Download advertisement",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "click", "target_name": "Download advertisement"},
        }
    ]

    assert policy._deterministic_marked_click(goal, mark_tools, mark_history) is None
    assert policy._deterministic_compiled_action(goal, compiled_tools, []) is None


def test_failed_mutation_invalidates_an_older_visual_mark() -> None:
    goal = "Click Compress PDF."
    tools = [{"name": "click_marked_element", "parameters": {"properties": {}}}]
    history = [
        {
            "tool": "mark_visual_elements",
            "status": "completed",
            "success": True,
            "executed": True,
            "result": {"action": "visual_mark"},
            "element_map": {"11": {"label": "Compress PDF", "tag": "button"}},
        },
        {
            "tool": "click_marked_element",
            "status": "failed",
            "success": False,
            "executed": True,
            "result": {"action": "id_click"},
            "error": "postcondition failed",
        },
    ]

    assert policy._deterministic_marked_click(goal, tools, history) is None


@pytest.mark.asyncio
async def test_download_goal_can_click_a_unique_download_control(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []
    monkeypatch.setattr(
        policy,
        "_call_llm",
        lambda prompt: calls.append(prompt) or '{"done": true}',
    )
    history = [
        {
            "tool": "click_compress_pdf",
            "status": "completed",
            "success": True,
            "result": {"action": "click"},
            "details": "Clicked Compress PDF",
        },
        {
            "tool": "mark_visual_elements",
            "status": "completed",
            "success": True,
            "result": {"action": "visual_mark"},
            "element_map": {
                "3": {"label": "Download PDF", "tag": "button", "type": "button"},
            },
        },
    ]
    tools = [{"name": "click_marked_element", "parameters": {"properties": {}}}]

    assert await instance(
        "Click Compress PDF and download the resulting PDF.", tools, history
    ) == ("click_marked_element", {"id": 3})
    assert calls == []


@pytest.mark.asyncio
async def test_first_uncovered_action_uses_a_unique_compiled_control(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []
    monkeypatch.setattr(
        policy,
        "_call_llm",
        lambda prompt: calls.append(prompt) or '{"done": true}',
    )
    history = [
        {
            "tool": "click_marked_element",
            "status": "completed",
            "success": True,
            "result": {"action": "id_click"},
            "details": "Clicked 'Compress PDF' via visual element ID 11",
        }
    ]
    tools = [
        {
            "name": "click_download_compressed_pdf",
            "description": "Click Download compressed PDF",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "click",
                "target_name": "Download compressed PDF",
            },
        },
        {
            "name": "extract_page_content",
            "description": "Read page content",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "extract_content"},
        },
    ]

    assert await instance(
        "Click Compress PDF and download the resulting PDF.", tools, history
    ) == ("click_download_compressed_pdf", {})
    assert calls == []


def test_compiled_control_handoff_never_skips_the_first_uncovered_action() -> None:
    tools = [
        {
            "name": "click_checkout",
            "description": "Click Checkout",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "click", "target_name": "Checkout"},
        }
    ]

    assert policy._deterministic_compiled_action(
        "Open the cart and click Checkout.", tools, []
    ) is None
    assert policy._deterministic_compiled_action(
        "Open the cart, verify the total, and click Checkout.", tools, []
    ) is None


def test_single_action_compiled_control_is_not_replayed_after_success() -> None:
    tools = [
        {
            "name": "click_checkout",
            "description": "Click Checkout",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "click", "target_name": "Checkout"},
        }
    ]
    history = [
        {
            "tool": "click_checkout",
            "status": "completed",
            "success": True,
            "executed": True,
            "result": {"action": "click"},
            "details": "Clicked Checkout",
        }
    ]

    assert policy._deterministic_compiled_action("Click Checkout.", tools, history) is None


def test_single_action_marked_control_is_not_replayed_after_success() -> None:
    goal = "Click Checkout."
    tools = [{"name": "click_marked_element", "parameters": {"properties": {}}}]
    history = [
        {
            "tool": "click_checkout",
            "status": "completed",
            "success": True,
            "executed": True,
            "result": {"action": "click"},
            "details": "Clicked Checkout",
        },
        {
            "tool": "mark_visual_elements",
            "status": "completed",
            "success": True,
            "executed": True,
            "result": {"action": "visual_mark"},
            "element_map": {"6": {"label": "Checkout", "tag": "button"}},
        },
    ]

    assert policy._deterministic_marked_click(goal, tools, history) is None


def test_semantic_prerequisite_unblocks_after_verified_read() -> None:
    goal = "Open the cart, verify the total, and click Checkout."
    tools = [
        {
            "name": "click_checkout",
            "description": "Click Checkout",
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "click", "target_name": "Checkout"},
        }
    ]
    history = [
        {
            "tool": "click_shopping_cart_link",
            "status": "completed",
            "success": True,
            "executed": True,
            "result": {"action": "click"},
            "details": "Opened the cart",
        },
        {
            "tool": "read_cart_total",
            "status": "completed",
            "success": True,
            "executed": True,
            "result": {"action": "semantic_extract", "total": "$32.39"},
            "details": "Verified the total is $32.39",
        },
    ]

    assert policy._deterministic_compiled_action(goal, tools, history) == (
        "click_checkout",
        {},
    )


@pytest.mark.asyncio
async def test_structured_control_inspection_requests_fresh_visual_map(
    monkeypatch,
) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []
    monkeypatch.setattr(
        policy,
        "_call_llm",
        lambda prompt: calls.append(prompt) or '{"done": true}',
    )
    history = _c24_history_through_add_to_cart() + [
        {
            "tool": "click_shopping_cart_link",
            "status": "completed",
            "success": True,
            "result": {"action": "click"},
            "details": "Opened the cart",
        },
        {
            "tool": "evaluate_javascript",
            "status": "completed",
            "success": True,
            "args": {"expression": "document.getElementById('checkout').outerHTML"},
            "result": {
                "action": "evaluate_js",
                "result": {
                    "text": "Checkout",
                    "id": "checkout",
                    "outerHTML": '<button id="checkout">Checkout</button>',
                },
            },
        }
    ]
    tools = [
        {"name": "mark_visual_elements", "parameters": {"properties": {}}},
        {"name": "click_marked_element", "parameters": {"properties": {}}},
    ]

    assert await instance(C24_GOAL, tools, history) == ("mark_visual_elements", {})
    assert calls == []


def test_visual_handoff_does_not_skip_an_explicit_semantic_prerequisite() -> None:
    goal = "Open the cart, verify the total, and click Checkout."
    history = [
        {
            "tool": "click_shopping_cart_link",
            "status": "completed",
            "success": True,
            "result": {"action": "click"},
            "details": "Opened the cart",
        },
        {
            "tool": "evaluate_javascript",
            "status": "completed",
            "success": True,
            "result": {
                "action": "evaluate_js",
                "result": {
                    "text": "Checkout",
                    "id": "checkout",
                    "outerHTML": '<button id="checkout">Checkout</button>',
                },
            },
        },
    ]
    tools = [{"name": "mark_visual_elements", "parameters": {"properties": {}}}]

    assert policy._deterministic_visual_mark(goal, tools, history) is None


@pytest.mark.asyncio
async def test_visual_map_request_is_bounded_after_a_failed_mark(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []
    monkeypatch.setattr(
        policy,
        "_call_llm",
        lambda prompt: calls.append(prompt) or '{"done": true, "answer": "Stopped."}',
    )
    history = _c24_history_through_add_to_cart() + [
        {
            "tool": "evaluate_javascript",
            "status": "completed",
            "success": True,
            "result": {
                "action": "evaluate_js",
                "result": {
                    "text": "Checkout",
                    "id": "checkout",
                    "outerHTML": '<button id="checkout">Checkout</button>',
                },
            },
        },
        {
            "tool": "mark_visual_elements",
            "status": "failed",
            "success": False,
            "error": "Marker unavailable",
        },
    ]
    tools = [
        {"name": "mark_visual_elements", "parameters": {"properties": {}}},
        {"name": "click_marked_element", "parameters": {"properties": {}}},
    ]

    assert await instance(C24_GOAL, tools, history) == (
        "done",
        {"answer": "Stopped."},
    )
    # The existing goal-coverage guard makes one bounded continuation prompt,
    # but the deterministic visual preflight must not request a second mark.
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("goal", "inspection"),
    [
        (
            "Inspect the Checkout control, but do not click Checkout.",
            {
                "text": "Checkout",
                "id": "checkout",
                "outerHTML": '<button id="checkout">Checkout</button>',
            },
        ),
        (
            "Click Checkout.",
            {"content": "Checkout is available when your cart is ready."},
        ),
    ],
)
async def test_visual_map_request_rejects_negative_or_unstructured_evidence(
    monkeypatch,
    goal: str,
    inspection: dict[str, Any],
) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []
    monkeypatch.setattr(
        policy,
        "_call_llm",
        lambda prompt: calls.append(prompt) or '{"done": true, "answer": "Stopped."}',
    )
    history = [
        {
            "tool": "evaluate_javascript",
            "status": "completed",
            "success": True,
            "result": {"action": "evaluate_js", "result": inspection},
        }
    ]
    tools = [
        {"name": "mark_visual_elements", "parameters": {"properties": {}}},
        {"name": "click_marked_element", "parameters": {"properties": {}}},
    ]

    assert await instance(goal, tools, history) == (
        "done",
        {"answer": "Stopped."},
    )
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_successful_step_after_visual_mark_invalidates_handoff(
    monkeypatch,
) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []

    def fake(prompt: str) -> str:
        calls.append(prompt)
        return '{"done": true, "answer": "Checkout was already clicked."}'

    monkeypatch.setattr(policy, "_call_llm", fake)
    tools = [{"name": "click_marked_element", "parameters": {"properties": {}}}]
    history = [
        {
            "tool": "mark_visual_elements",
            "status": "success",
            "success": True,
            "element_map": {"6": "Checkout"},
        },
        {
            "tool": "click_marked_element",
            "status": "success",
            "success": True,
            "args": {"id": 6},
        },
        {
            "tool": "read_substitution_guard",
            "status": "failed",
            "success": False,
            "error": "Synthetic retry note",
        },
    ]

    assert await instance("Click Checkout.", tools, history) == (
        "done",
        {"answer": "Checkout was already clicked."},
    )
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "goal",
    [
        "Inspect Checkout, but do not click Checkout.",
        "Never click Compress PDF; only report whether it is visible.",
        "Press Checkout when ready, but do not press Checkout.",
        "Open Checkout when ready, but never open Checkout.",
        "Submit Checkout when ready, but do not submit Checkout.",
        "Proceed to Checkout when ready, but never proceed to Checkout.",
        "Check out using Checkout, but do not check out.",
        "Download the PDF, but do not download it until the total is verified.",
    ],
)
async def test_negative_click_like_instruction_disables_visual_handoff(
    monkeypatch,
    goal: str,
) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []

    def fake(prompt: str) -> str:
        calls.append(prompt)
        return '{"done": true, "answer": "The control is visible and untouched."}'

    monkeypatch.setattr(policy, "_call_llm", fake)
    tools = [{"name": "click_marked_element", "parameters": {"properties": {}}}]
    history = [
        {
            "tool": "mark_visual_elements",
            "status": "success",
            "success": True,
            "element_map": {"6": "Checkout", "7": "Compress PDF"},
        }
    ]

    assert await instance(goal, tools, history) == (
        "done",
        {"answer": "The control is visible and untouched."},
    )
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_visual_handoff_requires_label_explicitly_named_in_goal(monkeypatch) -> None:
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    calls: list[str] = []

    def fake(prompt: str) -> str:
        calls.append(prompt)
        return '{"tool": "click_continue", "args": {}}'

    monkeypatch.setattr(policy, "_call_llm", fake)
    tools = [
        {"name": "click_marked_element", "parameters": {"properties": {}}},
        {"name": "click_continue", "parameters": {"properties": {}}},
    ]
    history = [
        {
            "tool": "mark_visual_elements",
            "status": "success",
            "success": True,
            "element_map": {"6": "Checkout"},
        }
    ]

    assert await instance("Click Continue.", tools, history) == ("click_continue", {})
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_coverage_steer_refires_after_progress(monkeypatch) -> None:
    """After real progress (cart opened) shrinks the remainder, a NEW premature
    done IS steered again -- the gate walks the goal stage by stage."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    instance = policy.LLMPolicy()
    tools = [
        {"name": "click_shopping_cart_link", "parameters": {"properties": {}}},
        {"name": "click_checkout", "parameters": {"properties": {}}},
    ]
    responses = iter([
        '{"done": true, "answer": "Added to cart."}',
        '{"tool": "click_shopping_cart_link", "args": {}}',
        '{"done": true, "answer": "Cart is open."}',
        '{"tool": "click_checkout", "args": {}}',
    ])
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: next(responses))
    h1 = _c24_history_through_add_to_cart()
    assert await instance(C24_GOAL, tools, h1) == ("click_shopping_cart_link", {})
    h2 = h1 + [{"tool": "click_shopping_cart_link", "status": "success",
                "success": True, "details": "Clicked 'Shopping cart'"}]
    assert await instance(C24_GOAL, tools, h2) == ("click_checkout", {})
