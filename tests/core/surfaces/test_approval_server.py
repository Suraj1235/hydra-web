"""The loopback approval page (:mod:`hydra_aci.core.surfaces.approval_server`): guarded, escaped, one-time."""

from __future__ import annotations

import asyncio
import shutil
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode, urlsplit

import pytest

from hydra_aci.core.netpolicy import EgressGrant, EgressPolicy
from hydra_aci.core.surfaces import approval_server
from hydra_aci.core.surfaces.approval_server import APPROVAL_VALID_SECONDS, PersonApprovalGate

_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@pytest.fixture
def links() -> list[str]:
    return []


@pytest.fixture
def gate(links: list[str]) -> Iterator[PersonApprovalGate]:
    held = PersonApprovalGate(deliver=lambda url, summary: links.append(url) or "in a test")
    yield held
    held.close()


def _record(summary: str = "Pay CHF 90", **arguments: Any) -> dict[str, Any]:
    pending = SimpleNamespace(kind=SimpleNamespace(value="financial_confirmation"), summary=summary,
                              tool_name="create_payment", expires_at=time.monotonic() + 3600)
    return {"pending": pending, "tool_meta": {"action": "api_call"}, "arguments": {"amount": 90, **arguments}}


def _answer(url: str, decision: str, **headers: str) -> int:
    request = urllib.request.Request(url, data=urlencode({"decision": decision}).encode(), headers=headers,
                                     method="POST")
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


def test_the_approval_page_is_guarded_and_escapes_what_it_shows(gate: PersonApprovalGate, links: list[str]) -> None:
    record = _record(note="<script>fetch('x')</script>\u202egpj.exe")
    gate.ask(record)
    url = links[0]
    port = urlsplit(url).port

    status, body, headers = _page(url)
    assert status == 200
    assert "<script>" not in body and "\u202e" not in body and "\\u202e" in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Frame-Options"] == "DENY" and headers["Cache-Control"] == "no-store"

    assert _page(url[:-4] + "AAAA")[0] == 404
    assert _page(url, Host=f"attacker.example:{port}")[0] == 403
    for origin in ("http://attacker.example", "null", f"http://127.0.0.1:{port + 1}"):
        assert _answer(url, "approve", Origin=origin) == 403
    assert gate.decision(record) is None
    assert _answer(url, "maybe") == 400
    assert _answer(url, "deny", Origin=f"http://127.0.0.1:{port}") == 200
    assert _answer(url, "approve") == 409
    assert gate.decision(record) == "denied"


def test_a_call_changed_after_approval_is_not_approved(gate: PersonApprovalGate, links: list[str]) -> None:
    record = _record()
    gate.ask(record)
    assert _answer(links[0], "approve") == 200
    record["arguments"]["amount"] = 9000
    assert gate.decision(record) is None


def test_an_old_approval_is_not_used(gate: PersonApprovalGate, links: list[str],
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    record = _record()
    gate.ask(record)
    assert _answer(links[0], "approve") == 200
    later = time.monotonic() + APPROVAL_VALID_SECONDS + 1
    monkeypatch.setattr(approval_server.time, "monotonic", lambda: later)
    assert gate.decision(record) is None


@pytest.mark.asyncio
async def test_hydras_own_tools_cannot_reach_the_approval_page(gate: PersonApprovalGate, links: list[str]) -> None:
    """Even with loopback granted, and even if the link leaked."""

    gate.ask(_record())
    policy = EgressPolicy(grant=EgressGrant.from_values(networks=["127.0.0.0/8"], hosts=["localhost"]))
    port = urlsplit(links[0]).port

    for url in (links[0], f"http://localhost:{port}/", f"http://0.0.0.0:{port}/"):
        decision = await policy.evaluate(url)
        assert (decision.allowed, decision.detail) == (False, "this local port serves the person only"), url
    assert (await policy.evaluate(f"http://127.0.0.2:{port}/")).allowed  # another socket, so not the person's page
    gate.close()
    assert (await policy.evaluate(links[0])).allowed


@pytest.mark.asyncio
async def test_a_person_approves_in_a_real_browser(gate: PersonApprovalGate, links: list[str]) -> None:
    async_api = pytest.importorskip("playwright.async_api")
    record = _record()
    gate.ask(record)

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
    assert await asyncio.to_thread(gate.decision, record) == "approved"


@pytest.mark.parametrize(("exit_code", "opened_it"), [(0, True), (3, False)])
def test_the_desktop_opener_gets_the_link_and_a_failure_is_reported(
        exit_code: int, opened_it: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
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
    monkeypatch.setattr(approval_server.sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda _name: str(opener))
    monkeypatch.setattr(approval_server, "_last_browser_open", float("-inf"))

    assert approval_server._open_browser("http://127.0.0.1:1/approve/code") is opened_it
    assert opened.read_text() == "http://127.0.0.1:1/approve/code"
    assert capsys.readouterr().out == ""  # stdout is the MCP stdio channel
