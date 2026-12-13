"""WS5 throughput fix: the persistent keyless claude-code session.

_ClaudeCodeSession holds ONE `claude` process alive per run and streams each
decision into it (stream-json), so the ~10s cold-start is paid once instead of
per step. These tests use a FAKE process (no real CLI): assert the session
reuses one process across turns, parses the stream-json result, raises on an
error turn / death (so the caller falls back), and that LLMPolicy routes
claude-code through the session with a one-shot fallback.
"""
from __future__ import annotations

import json
import queue

import pytest

import hydra_aci.llm_policy as policy

_STOP = object()


class _FakeClaudeProc:
    """Fake persistent `claude -p --input-format stream-json` process: on each
    stdin.write of a user message it emits one stream-json `result` event on
    stdout (consumed by the session's reader thread)."""

    def __init__(self, responder, *, is_error=False, model="claude-fake"):
        self._responder = responder
        self._is_error = is_error
        self._model = model
        self._out: "queue.Queue" = queue.Queue()
        self.returncode = None
        self.writes: list[str] = []
        self.stdin = self  # write()/flush()/close() live on self

    # -- stdin side --
    def write(self, s: str) -> None:
        self.writes.append(s)
        try:
            text = json.loads(s.strip())["message"]["content"][0]["text"]
        except Exception:
            text = ""
        ev = {
            "type": "result",
            "subtype": "error_during_execution" if self._is_error else "success",
            "is_error": self._is_error,
            "result": self._responder(text),
            "model": self._model,
            "usage": {"input_tokens": 5, "output_tokens": 3},
        }
        # emit an unrelated event first, then the result (tests the read-loop)
        self._out.put(json.dumps({"type": "assistant"}) + "\n")
        self._out.put(json.dumps(ev) + "\n")

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    # -- stdout side (reader thread iterates this) --
    @property
    def stdout(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        line = self._out.get()
        if line is _STOP:
            raise StopIteration
        return line

    # -- lifecycle --
    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0
        self._out.put(_STOP)

    def kill(self):
        self.returncode = -9
        self._out.put(_STOP)

    def wait(self, timeout=None):
        return self.returncode


def _install_fake(monkeypatch, procs):
    """Make subprocess.Popen hand out the given fake procs in order; claude on PATH."""
    calls = {"n": 0, "cmds": []}

    def _popen(cmd, **kw):
        calls["cmds"].append(list(cmd))
        p = procs[calls["n"]]
        calls["n"] += 1
        return p

    monkeypatch.setattr("shutil.which", lambda name: "claude")
    monkeypatch.setattr("subprocess.Popen", _popen)
    monkeypatch.setenv("HYDRA_CLAUDE_TIMEOUT", "10")
    return calls


def test_session_returns_result_and_reuses_one_process(monkeypatch):
    p = _FakeClaudeProc(lambda text: '{"tool": "read_web_page", "args": {}}')
    calls = _install_fake(monkeypatch, [p])
    sess = policy._ClaudeCodeSession()
    try:
        r1 = sess.ask("decide 1")
        r2 = sess.ask("decide 2")
        r3 = sess.ask("decide 3")
    finally:
        sess.close()
    assert r1 == r2 == r3 == '{"tool": "read_web_page", "args": {}}'
    assert calls["n"] == 1, "persistent session must reuse ONE process across turns"
    assert len(p.writes) == 3  # three decisions streamed to the same process
    cmd = calls["cmds"][0]
    assert cmd[cmd.index("--tools") + 1] == ""
    assert cmd[cmd.index("--setting-sources") + 1] == ""
    assert cmd[cmd.index("--system-prompt") + 1] == policy._CLAUDE_DRIVER_SYSTEM_PROMPT


def test_session_raises_on_error_turn(monkeypatch):
    p = _FakeClaudeProc(lambda text: "boom", is_error=True)
    _install_fake(monkeypatch, [p])
    sess = policy._ClaudeCodeSession()
    try:
        with pytest.raises(RuntimeError, match="error turn"):
            sess.ask("decide")
    finally:
        sess.close()


def test_session_restarts_after_process_death(monkeypatch):
    p1 = _FakeClaudeProc(lambda text: '{"done": true, "answer": "a"}')
    p2 = _FakeClaudeProc(lambda text: '{"done": true, "answer": "b"}')
    calls = _install_fake(monkeypatch, [p1, p2])
    sess = policy._ClaudeCodeSession()
    try:
        assert sess.ask("x") == '{"done": true, "answer": "a"}'
        p1.returncode = 1  # process died
        assert sess.ask("y") == '{"done": true, "answer": "b"}'  # restarts
    finally:
        sess.close()
    assert calls["n"] == 2, "a dead process must be restarted on the next ask"


@pytest.mark.asyncio
async def test_llmpolicy_routes_claude_code_through_session(monkeypatch):
    from hydra_aci.heads.head6_vault import SecurityVault  # noqa: F401 (import parity)

    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    pol = policy.LLMPolicy()
    assert pol._use_claude_session is True

    used = {"session": 0, "oneshot": 0}

    class _FakeSession:
        def ask(self, prompt):
            used["session"] += 1
            return '{"done": true, "answer": "via-session"}'

        def close(self):
            pass

    pol._claude_session = _FakeSession()
    raw = await pol._invoke_decision("P")
    assert raw == '{"done": true, "answer": "via-session"}'
    assert used["session"] == 1


@pytest.mark.asyncio
async def test_llmpolicy_falls_back_to_oneshot_on_session_failure(monkeypatch):
    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    pol = policy.LLMPolicy()

    class _BrokenSession:
        def ask(self, prompt):
            raise RuntimeError("session died")

        def close(self):
            pass

    pol._claude_session = _BrokenSession()
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: '{"done": true, "answer": "one-shot"}')
    raw = await pol._invoke_decision("P")
    assert raw == '{"done": true, "answer": "one-shot"}'
    assert pol._claude_session is None  # broken session dropped


@pytest.mark.asyncio
async def test_one_transient_session_failure_does_not_disable_the_session(monkeypatch):
    """A SINGLE bad turn must not degrade the whole run to one-shot calls.

    ``ask()`` restarts a dead process on the next call (proved by
    test_session_restarts_after_process_death), so one timeout / one error turn
    is transient, not "genuinely unusable". Latching the persistent session off
    after one failure sends every remaining decision through a cold per-decision
    ``claude`` CLI spawn, which is what exhausted process creation (0xC0000142)
    and voided a live board."""
    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    pol = policy.LLMPolicy()

    calls = {"n": 0}

    class _FlakySession:
        def ask(self, prompt):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("claude session turn timed out")
            return '{"done": true, "answer": "recovered"}'

        def close(self):
            pass

    monkeypatch.setattr(policy, "_ClaudeCodeSession", lambda *a, **k: _FlakySession())
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: '{"done": true, "answer": "one-shot"}')

    first = await pol._invoke_decision("P1")
    assert first == '{"done": true, "answer": "one-shot"}'  # this decision falls back
    assert pol._use_claude_session is True, "one hiccup must not disable the session"

    second = await pol._invoke_decision("P2")
    assert second == '{"done": true, "answer": "recovered"}', "must retry the session"


@pytest.mark.asyncio
async def test_repeated_session_failures_do_latch_off(monkeypatch):
    """A genuinely unusable session still stops being retried (no thrash)."""
    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    pol = policy.LLMPolicy()

    attempts = {"n": 0}

    class _DeadSession:
        def ask(self, prompt):
            attempts["n"] += 1
            raise RuntimeError("claude CLI not on PATH")

        def close(self):
            pass

    monkeypatch.setattr(policy, "_ClaudeCodeSession", lambda *a, **k: _DeadSession())
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: '{"done": true, "answer": "one-shot"}')

    for _ in range(policy._MAX_CONSECUTIVE_SESSION_FAILURES):
        assert await pol._invoke_decision("P") == '{"done": true, "answer": "one-shot"}'
    assert pol._use_claude_session is False
    tried = attempts["n"]
    await pol._invoke_decision("P")
    assert attempts["n"] == tried, "must stop re-creating a persistently dead session"


@pytest.mark.asyncio
async def test_session_failure_counter_resets_on_success(monkeypatch):
    """Sporadic failures spread across a long run must never accumulate into a latch."""
    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    pol = policy.LLMPolicy()

    turns = {"n": 0}

    class _SporadicSession:
        def ask(self, prompt):
            turns["n"] += 1
            if turns["n"] % 2 == 1:  # every other turn fails
                raise RuntimeError("transient")
            return '{"done": true, "answer": "ok"}'

        def close(self):
            pass

    monkeypatch.setattr(policy, "_ClaudeCodeSession", lambda *a, **k: _SporadicSession())
    monkeypatch.setattr(policy, "_call_llm", lambda prompt: '{"done": true, "answer": "one-shot"}')

    for _ in range(8):
        await pol._invoke_decision("P")
    assert pol._use_claude_session is True
