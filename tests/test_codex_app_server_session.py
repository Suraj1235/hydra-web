from __future__ import annotations

import json
import queue

import pytest

import hydra_aci.llm_policy as policy


_STOP = object()


class _FakeStream:
    def __init__(self) -> None:
        self.lines: queue.Queue[object] = queue.Queue()

    def __iter__(self):
        return self

    def __next__(self):
        line = self.lines.get()
        if line is _STOP:
            raise StopIteration
        return line


class _FakeCodexProc:
    def __init__(self, *, error: str | None = None) -> None:
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()
        self.stdin = self
        self.returncode = None
        self.writes: list[dict] = []
        self.error = error
        self.turns = 0

    def write(self, raw: str) -> None:
        message = json.loads(raw)
        self.writes.append(message)
        method = message.get("method")
        if method == "initialize":
            self._emit({"id": message["id"], "result": {"userAgent": "fake"}})
        elif method == "config/read":
            self._emit(
                {
                    "id": message["id"],
                    "result": {
                        "config": {"mcp_servers": {"ambient": {"enabled": True}}}
                    },
                }
            )
        elif method == "thread/start":
            self.turns += 1
            self._emit(
                {
                    "id": message["id"],
                    "result": {
                        "thread": {"id": f"thread-{self.turns}"},
                        "model": "codex-fake",
                    },
                }
            )
        elif method == "turn/start":
            turn_id = f"turn-{self.turns}"
            self._emit({"id": message["id"], "result": {"turn": {"id": turn_id}}})
            if self.error:
                self._emit({"method": "error", "params": {"message": self.error}})
                return
            self._emit(
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": message["params"]["threadId"],
                        "turnId": turn_id,
                        "item": {
                            "type": "agentMessage",
                            "text": json.dumps(
                                {
                                    "decision_json": (
                                        '{"done":true,"answer":"ok"}'
                                    )
                                }
                            ),
                        },
                    },
                }
            )
            self._emit(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "turnId": turn_id,
                        "tokenUsage": {
                            "last": {"inputTokens": 9, "outputTokens": 3}
                        },
                    },
                }
            )
            self._emit(
                {
                    "method": "turn/completed",
                    "params": {
                        "turn": {"id": turn_id, "status": "completed", "error": None}
                    },
                }
            )
        elif method == "thread/unsubscribe":
            self._emit({"id": message["id"], "result": {}})

    def _emit(self, event: dict) -> None:
        self.stdout.lines.put(json.dumps(event) + "\n")

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0
        self.stdout.lines.put(_STOP)
        self.stderr.lines.put(_STOP)

    def kill(self) -> None:
        self.terminate()

    def wait(self, timeout=None):
        return self.returncode


def _install_fake(monkeypatch, proc: _FakeCodexProc):
    calls: list[tuple[list[str], dict]] = []

    def fake_popen(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return proc

    monkeypatch.setattr(policy, "_resolve_codex_base_command", lambda: ["codex"])
    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setenv("HYDRA_CODEX_TIMEOUT", "10")
    monkeypatch.setenv("HYDRA_CODEX_START_TIMEOUT", "10")
    return calls


def test_codex_app_server_reuses_process_with_isolated_decision_threads(monkeypatch):
    proc = _FakeCodexProc()
    calls = _install_fake(monkeypatch, proc)
    sess = policy._CodexAppServerSession()
    try:
        assert sess.ask("decision one") == '{"done":true,"answer":"ok"}'
        assert sess.ask("decision two") == '{"done":true,"answer":"ok"}'
    finally:
        sess.close()

    assert len(calls) == 1
    starts = [m for m in proc.writes if m.get("method") == "thread/start"]
    turns = [m for m in proc.writes if m.get("method") == "turn/start"]
    assert len(starts) == len(turns) == 2
    assert all(m["params"]["ephemeral"] is True for m in starts)
    assert all("jsonrpc" not in m for m in proc.writes)
    assert all(m["params"]["outputSchema"]["additionalProperties"] is False for m in turns)
    assert all(
        set(m["params"]["outputSchema"]["properties"]) == {"decision_json"}
        for m in turns
    )
    assert all(
        m["params"]["config"]["mcp_servers"]["ambient"]["enabled"] is False
        for m in starts
    )
    assert turns[0]["params"]["input"][0]["text"] == "decision one"


def test_codex_app_server_strips_secret_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret-value")
    monkeypatch.setenv("AZURE_FOUNDRY_API_KEY", "azure-secret-value")
    monkeypatch.setenv("CODEX_HOME", "C:/safe-codex-home")
    proc = _FakeCodexProc()
    calls = _install_fake(monkeypatch, proc)
    sess = policy._CodexAppServerSession()
    try:
        sess.ask("decision")
    finally:
        sess.close()

    env = calls[0][1]["env"]
    assert env["CODEX_HOME"] == "C:/safe-codex-home"
    assert "OPENAI_API_KEY" not in env
    assert "AZURE_FOUNDRY_API_KEY" not in env


def test_codex_app_server_redacts_error_notifications(monkeypatch):
    proc = _FakeCodexProc(error="upstream rejected sk-secretsecretsecretsecret")
    _install_fake(monkeypatch, proc)
    sess = policy._CodexAppServerSession()
    try:
        with pytest.raises(RuntimeError) as caught:
            sess.ask("decision")
    finally:
        sess.close()
    assert "sk-secretsecretsecretsecret" not in str(caught.value)


@pytest.mark.asyncio
async def test_llm_policy_routes_codex_through_app_server(monkeypatch):
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "codex")
    pol = policy.LLMPolicy()

    class _FakeSession:
        def ask(self, prompt):
            return '{"done":true,"answer":"persistent"}'

        def close(self):
            pass

    pol._codex_session = _FakeSession()
    assert await pol._invoke_decision("P") == '{"done":true,"answer":"persistent"}'


@pytest.mark.asyncio
async def test_llm_policy_codex_session_failure_falls_back_once(monkeypatch):
    monkeypatch.setenv("HYDRA_LLM_PROVIDER", "codex")
    pol = policy.LLMPolicy()

    class _BrokenSession:
        def ask(self, prompt):
            raise RuntimeError("session died")

        def close(self):
            pass

    pol._codex_session = _BrokenSession()
    monkeypatch.setattr(
        policy, "_call_llm", lambda prompt: '{"done":true,"answer":"one-shot"}'
    )
    assert await pol._invoke_decision("P") == '{"done":true,"answer":"one-shot"}'
    assert pol._codex_session is None
    assert pol._use_codex_session is False
