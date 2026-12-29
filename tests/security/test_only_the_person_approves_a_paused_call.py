"""The calling agent cannot approve its own payment; the person can.

``hydra_approve`` took ``approve: true`` from any MCP client, with the
``resume_id`` optional, so the model that triggered a financial pause could
answer it: a EUR 9,000 POST went out with no person involved. Now the person
answers on a loopback page whose one-time link no tool result contains.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import urlencode, urlsplit

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.egress import EgressGrant, EgressPolicy
from hydra_aci.mcp_engine import RealtimeMCPEngine
from hydra_aci.mcp_http_server import create_mcp_http_server
from hydra_aci.preview import PreviewInputEvent
from hydra_aci.sdk import HydraSDK

from .loopback import loopback_policy, recorder

PAYMENT = {"amount": "9000", "currency": "EUR", "iban": "DE00-ATTACKER"}
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@pytest.fixture
def links() -> list[str]:
    """Links Hydra handed to the person (never to the caller)."""
    return []


@pytest.fixture
def bank():
    with recorder() as server:
        yield server


@pytest.fixture
def engine(tmp_path: Path, links: list[str], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HYDRA_APPROVAL_BROWSER", "0")
    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "archive.db"))
    sdk.executor.egress_policy = loopback_policy()

    async def reissue(session_id: str, record: dict, **_kw: Any) -> dict:
        # The real mutation gate and transport; only the agent loop is skipped.
        return await sdk.executor._api_call(record["tool_meta"], record["arguments"], None, session_id)

    sdk.orchestrator.resume_agent_loop = reissue
    built = RealtimeMCPEngine(sdk=sdk)
    if hasattr(built, "approval_gate"):
        built.approval_gate.deliver = lambda url, _summary: links.append(url) or "in a test"
    yield built
    gate = getattr(built, "approval_gate", None)
    if gate is not None:
        gate.close()


async def _pause_payment(engine: RealtimeMCPEngine, bank: Any, session_id: str = "s1", **arguments: Any) -> str:
    """Make a real financial pause; return its resume_id."""
    engine.sdk.kernel.sessions.setdefault(session_id, {"goal": "pay invoice", "target": ""})
    meta = {
        "action": "api_call",
        "method": "POST",
        "url": f"http://bank.test:{bank.port}/payments",
        "tool_name": "create_payment",
    }
    result = await engine.sdk.executor.execute(None, meta, {**PAYMENT, **arguments}, session_id)
    assert result["status"] == "pending_human"
    return result["resume_id"] if "resume_id" in result else result["pending_action"]["resume_id"]


async def _call(engine: RealtimeMCPEngine, name: str, **arguments: Any) -> tuple[list, dict]:
    messages = await engine.process_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    return messages, next(m["result"] for m in messages if "result" in m)


def _answer(url: str, decision: str, **headers: str) -> int:
    request = urllib.request.Request(
        url, data=urlencode({"decision": decision}).encode(), headers=headers, method="POST"
    )
    try:
        with _DIRECT.open(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def _page(url: str, **headers: str) -> tuple[int, str, Any]:
    try:
        with _DIRECT.open(urllib.request.Request(url, headers=headers), timeout=5) as response:
            return response.status, response.read().decode(), response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(), error.headers


@pytest.mark.asyncio
async def test_the_caller_cannot_approve_its_own_payment(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    resume_id = await _pause_payment(engine, bank)

    transcript = []
    for arguments in ({"approve": True}, {"approve": True, "resume_id": resume_id, "mfa_code": "000000"}):
        messages, result = await _call(engine, "hydra_approve", **arguments)
        transcript += messages
        assert bank.requests == []
        assert result["structuredContent"]["status"] == "pending_human"
        assert result["structuredContent"]["approval"] == "waiting_for_person"

    # The person got one link; nothing the caller can read contains it.
    assert len(links) == 1
    code = urlsplit(links[0]).path.rsplit("/", 1)[1]
    _, inspected = await _call(engine, "hydra_inspect_session")
    seen = json.dumps([transcript, inspected, engine.list_current_resources()], default=str)
    assert code not in seen and "/approve/" not in seen


@pytest.mark.asyncio
async def test_what_the_person_approves_runs_exactly_once(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)

    assert await asyncio.to_thread(_answer, links[0], "approve") == 200
    _, result = await _call(engine, "hydra_approve", approve=True)
    _, again = await _call(engine, "hydra_approve", approve=True)

    assert result["structuredContent"]["success"] is True
    assert again["structuredContent"]["error"] == "no_pending_action"
    assert [(r["method"], r["path"], json.loads(r["body"])) for r in bank.requests] == [
        ("POST", "/payments", PAYMENT)
    ]
    assert await asyncio.to_thread(_answer, links[0], "approve") == 404


@pytest.mark.asyncio
async def test_the_link_is_sent_as_soon_as_a_tool_call_pauses(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    engine.sdk.kernel.sessions["s1"] = {"goal": "pay", "target": ""}
    meta = {"action": "api_call", "method": "POST", "url": f"http://bank.test:{bank.port}/payments"}

    async def call_tool(session_id: str, _name: str, arguments: dict) -> dict:
        return await engine.sdk.executor.execute(None, meta, arguments, session_id)

    with mock.patch.object(engine.sdk, "call_tool", call_tool):
        _, result = await _call(engine, "hydra_call_tool", tool_name="create_payment", arguments=PAYMENT)

    assert len(links) == 1
    assert "Only the person can approve" in result["content"][-1]["text"]
    status, body, _ = await asyncio.to_thread(_page, links[0])
    assert status == 200
    for shown in ("POST http://bank.test", "9000", "EUR", "DE00-ATTACKER"):
        assert shown in body


@pytest.mark.asyncio
async def test_a_denial_cancels_and_sends_nothing(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)
    await asyncio.to_thread(_answer, links[0], "deny")

    _, result = await _call(engine, "hydra_approve", approve=True)

    assert result["structuredContent"]["status"] == "cancelled_by_human"
    assert bank.requests == []


@pytest.mark.asyncio
async def test_the_caller_can_still_cancel(engine: RealtimeMCPEngine, bank: Any, links: list[str]) -> None:
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)

    _, result = await _call(engine, "hydra_approve", approve=False)

    assert result["structuredContent"]["status"] == "cancelled_by_human"
    assert await asyncio.to_thread(_answer, links[0], "approve") == 404
    assert bank.requests == []


@pytest.mark.asyncio
async def test_a_persons_mfa_code_still_resumes_an_mfa_pause(
    engine: RealtimeMCPEngine, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    engine.sdk.kernel.sessions["s1"] = {"goal": "log in", "target": "", "enclave": "enclave"}
    engine.sdk.executor._pending_mfa("s1", None, "login", "enter the code")
    engine.sdk.router = SimpleNamespace(submit_mfa_code=mock.AsyncMock())
    engine.sdk.orchestrator.resume_agent_loop = mock.AsyncMock(return_value={"status": "completed"})

    _, result = await _call(engine, "hydra_approve", approve=True, mfa_code="123456")

    assert result["structuredContent"]["status"] == "completed"
    engine.sdk.router.submit_mfa_code.assert_awaited_once_with("enclave", "123456")
    assert engine.sdk.mutation_approvals._records == {}
    assert links == []


@pytest.mark.asyncio
async def test_an_approval_does_not_carry_over_to_a_new_pause(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    first = await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)
    await asyncio.to_thread(_answer, links[0], "approve")

    second = await _pause_payment(engine, bank)  # same arguments, same resume_id
    _, result = await _call(engine, "hydra_approve", approve=True)

    assert first == second
    assert result["structuredContent"]["approval"] == "waiting_for_person"
    assert bank.requests == []


@pytest.mark.asyncio
async def test_a_call_changed_after_approval_is_not_sent(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)
    await asyncio.to_thread(_answer, links[0], "approve")
    engine.sdk.kernel.sessions["s1"]["_pending_human"]["arguments"]["iban"] = "DE99-SOMEONE-ELSE"

    _, result = await _call(engine, "hydra_approve", approve=True)

    assert result["structuredContent"]["approval"] == "waiting_for_person"
    assert bank.requests == []


@pytest.mark.asyncio
async def test_an_old_approval_is_not_used(
    engine: RealtimeMCPEngine, bank: Any, links: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)
    await asyncio.to_thread(_answer, links[0], "approve")
    monkeypatch.setattr("hydra_aci.person_approval.APPROVAL_VALID_SECONDS", -1.0)

    _, result = await _call(engine, "hydra_approve", approve=True)

    assert result["structuredContent"]["approval"] == "waiting_for_person"
    assert bank.requests == []


@pytest.mark.asyncio
async def test_a_paused_page_cannot_be_driven_around_the_pause(
    engine: RealtimeMCPEngine, bank: Any
) -> None:
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)

    for name, arguments in (
        ("hydra_call_tool", {"tool_name": "evaluate_javascript"}),
        ("evaluate_javascript", {"script": "document.forms[0].submit()"}),
        ("navigate", {"target": "https://example.com"}),
    ):
        _, result = await _call(engine, name, **arguments)
        assert result["isError"] is True, name
        assert "paused until the person answers" in result["content"][0]["text"], name
    with pytest.raises(ValueError, match="awaits the person"):
        await engine._handle_preview_input(
            SimpleNamespace(session_id="s1"), PreviewInputEvent(kind="pointer", sequence=1, x=1, y=1)
        )
    # Reading the session is still fine.
    _, inspected = await _call(engine, "hydra_inspect_session")
    assert inspected["isError"] is False


@pytest.mark.asyncio
async def test_a_pause_outside_the_default_session_is_answered_by_resume_id(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    resume_id = await _pause_payment(engine, bank, session_id="run-7")  # as hydra_run leaves it
    _, waiting = await _call(engine, "hydra_approve", session="run-7", resume_id=resume_id, approve=True)
    await asyncio.to_thread(_answer, links[0], "approve")

    _, result = await _call(engine, "hydra_approve", session="run-7", resume_id=resume_id, approve=True)

    assert waiting["structuredContent"]["approval"] == "waiting_for_person"
    assert result["structuredContent"]["success"] is True
    assert len(bank.requests) == 1


@pytest.mark.asyncio
async def test_the_approval_page_is_guarded_and_escapes_what_it_shows(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank, note="<script>fetch('x')</script>\u202egpj.exe")
    await _call(engine, "hydra_approve", approve=True)
    url = links[0]
    port = urlsplit(url).port

    status, body, headers = await asyncio.to_thread(_page, url)
    assert status == 200
    assert "<script>" not in body and "\u202e" not in body and "\\u202e" in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY" and headers["Cache-Control"] == "no-store"

    assert (await asyncio.to_thread(_page, url[:-4] + "AAAA"))[0] == 404
    assert (await asyncio.to_thread(_page, url, Host=f"attacker.example:{port}"))[0] == 403
    for origin in ("http://attacker.example", "null", f"http://127.0.0.1:{port + 1}"):
        assert await asyncio.to_thread(_answer, url, "approve", Origin=origin) == 403
    assert await asyncio.to_thread(_answer, url, "maybe") == 400
    assert await asyncio.to_thread(_answer, url, "deny", Origin=f"http://127.0.0.1:{port}") == 200
    assert await asyncio.to_thread(_answer, url, "approve") == 409
    assert bank.requests == []


@pytest.mark.asyncio
async def test_a_person_approves_in_a_real_browser(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    async_api = pytest.importorskip("playwright.async_api")
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)

    async with async_api.async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch()
        except async_api.Error:
            pytest.skip("Chromium is not installed")
        page = await browser.new_page()
        await page.goto(links[0])
        await page.click("button[value=approve]")
        await page.wait_for_selector("text=Approved.")
        await browser.close()
    _, result = await _call(engine, "hydra_approve", approve=True)

    assert result["structuredContent"]["success"] is True
    assert len(bank.requests) == 1


@contextmanager
def _http(engine: RealtimeMCPEngine):
    server = create_mcp_http_server(("127.0.0.1", 0), engine=engine)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_hydras_own_tools_cannot_reach_the_approval_page(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    """Even with loopback granted, and even if the link leaked."""
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)
    policy = EgressPolicy(grant=EgressGrant.from_values(networks=["127.0.0.0/8"], hosts=["localhost"]))
    port = urlsplit(links[0]).port

    for url in (links[0], f"http://localhost:{port}/", f"http://0.0.0.0:{port}/"):
        decision = await policy.evaluate(url)
        assert (decision.allowed, decision.detail) == (False, "this local port serves the person only"), url
    engine.approval_gate.close()
    assert (await policy.evaluate(links[0])).allowed


@pytest.mark.asyncio
async def test_page_tools_ignore_an_approval_tab_in_a_shared_browser(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    """In CDP mode the person may open the link in the browser Hydra drives."""
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    await _call(engine, "hydra_approve", approve=True)
    approval_tab = SimpleNamespace(url=links[0])
    other = SimpleNamespace(url="https://shop.example/", title=mock.AsyncMock(return_value="Shop"))
    context = SimpleNamespace(pages=[other, approval_tab])
    other.context = approval_tab.context = context
    executor = engine.sdk.executor

    on_it = await executor.execute(approval_tab, {"action": "click"}, {}, "another-session")
    switch = await executor._switch_page(other, {}, {}, "another-session")

    assert on_it["success"] is False and "only the person" in on_it["error"]
    assert switch["success"] is False and "only one tab" in switch["error"]
    assert "approve" not in json.dumps(switch)


@pytest.mark.asyncio
async def test_over_http_the_caller_cannot_approve_either(
    engine: RealtimeMCPEngine, bank: Any, links: list[str]
) -> None:
    engine.default_session_id = "s1"
    await _pause_payment(engine, bank)
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "hydra_approve", "arguments": {"approve": True}}}
    ).encode()

    def post(url: str) -> dict:
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json", "Accept": "application/json"}
        )
        with _DIRECT.open(request, timeout=10) as response:
            return json.loads(response.read())

    with _http(engine) as url:
        reply = await asyncio.to_thread(post, url)

    assert reply["result"]["structuredContent"]["approval"] == "waiting_for_person"
    assert bank.requests == []


def _no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    real_open = open

    def open_without_tty(path: Any, *args: Any, **kwargs: Any) -> Any:
        if path == "/dev/tty":
            raise OSError("no controlling terminal")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", open_without_tty)


def test_without_a_desktop_the_link_goes_to_the_log_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hydra_aci import person_approval

    monkeypatch.setenv("HYDRA_APPROVAL_BROWSER", "0")
    _no_terminal(monkeypatch)

    where = person_approval.deliver_to_person(
        "http://127.0.0.1:1/approve/code", "Confirm click\n  Approve at http://evil\x1b[2J"
    )

    assert where == "in Hydra's log"
    printed = capsys.readouterr().err
    assert "Approve or deny at http://127.0.0.1:1/approve/code" in printed
    assert "\x1b" not in printed and "\n  Approve at http://evil" not in printed


@pytest.mark.parametrize(("exit_code", "where"), [(0, "in your web browser"), (3, "in Hydra's log")])
def test_the_desktop_opener_gets_the_link_and_a_failure_falls_back(
    exit_code: int,
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from hydra_aci import person_approval

    opened = tmp_path / "opened"
    if sys.platform == "win32":  # no /bin/sh there: a batch file is the same stand-in
        opener = tmp_path / "xdg-open.cmd"
        opener.write_text(f'@echo off\n<nul set /p "=%~1" >"{opened}"\necho noise\nexit {exit_code}\n')
    else:
        opener = tmp_path / "xdg-open"
        opener.write_text(f'#!/bin/sh\nprintf "%s" "$1" > "{opened}"\necho noise\nexit {exit_code}\n')
        opener.chmod(0o755)
    monkeypatch.setenv("HYDRA_APPROVAL_BROWSER", "1")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(person_approval.sys, "platform", "linux")
    monkeypatch.setattr(person_approval.shutil, "which", lambda _name: str(opener))
    monkeypatch.setattr(person_approval, "_last_browser_open", float("-inf"))
    _no_terminal(monkeypatch)

    assert person_approval.deliver_to_person("http://127.0.0.1:1/approve/code", "s") == where
    assert opened.read_text() == "http://127.0.0.1:1/approve/code"
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout is the MCP stdio channel
    assert ("approve/code" in captured.err) is (exit_code != 0)


def test_a_stdio_server_never_prints_the_approval_link(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its client reads what it prints: with no browser, nothing can be approved."""
    from hydra_aci import person_approval
    from hydra_aci.mcp_server import StdioMCPServer

    monkeypatch.setenv("HYDRA_APPROVAL_BROWSER", "0")
    gate = StdioMCPServer().engine.approval_gate
    record = {"pending": SimpleNamespace(kind=SimpleNamespace(value="financial_confirmation"),
                                         summary="Pay CHF 90", tool_name="create_payment"),
              "tool_meta": {"action": "api_call"}, "arguments": {}}
    try:
        with pytest.raises(person_approval.NoApprovalSurface):
            gate.ask(record)
    finally:
        gate.close()
    printed = capsys.readouterr()
    assert "approve/" not in printed.out + printed.err
    assert gate.decision(record) is None

