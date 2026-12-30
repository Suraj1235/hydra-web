"""Only the person reaches ``hydra ui``: not another site, not a page or tool a run uses, not a caller."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import WorldConfig
from hydra_aci.core import api
from hydra_aci.core.model.scripted import ScriptedProvider
from hydra_aci.core.net import AddressGuard, PinningProxy, launch_options
from hydra_aci.core.net.addresses import AllowList
from hydra_aci.core.net.egress import HttpEgress
from hydra_aci.core.ports import EgressRefused, FetchRequest, RunOptions
from hydra_aci.core.schema import Caller, CardLine, PauseCard, PauseReason, PauseRecord, RunStatus, SourcePolicy
from hydra_aci.core.surfaces.mcp_server import _CORE
from hydra_aci.ui.desk import Refused
from hydra_aci.ui.view import card_digest
from hydra_aci.ui.web import CSP

from ui_testing import BOOK, DUNE, Ui, booking, running

ROOT = Path(__file__).parents[2]
HOSTILE = '<img src=x onerror="window.hacked=1"><script>window.hacked=2</script>'


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running_server:
        yield running_server


@pytest.fixture
def ui(tmp_path: Path) -> Iterator[Ui]:
    with running(tmp_path / "s.db") as desk:
        yield desk


def base(ui: Ui) -> str:
    return f"http://127.0.0.1:{ui.server.port}"


@contextmanager
def session(ui: Ui) -> Iterator[httpx.Client]:
    """The person's page: the one-time code traded for the session token, as app.js does."""

    with httpx.Client(base_url=base(ui), trust_env=False, headers={"Origin": base(ui)}) as client:
        token = client.post("/api/session", json={"code": ui.server.link().split("code=")[1]}).json()["token"]
        client.headers["Authorization"] = f"Bearer {token}"
        yield client


def test_it_listens_on_this_machine_only(ui: Ui) -> None:
    assert ui.server._server.server_address[0] == "127.0.0.1"
    with pytest.raises(OSError):  # another loopback address of this machine
        socket.create_connection(("127.0.0.2", ui.server.port), timeout=2).close()


def test_nothing_is_read_or_done_without_the_token(ui: Ui) -> None:
    with httpx.Client(base_url=base(ui), trust_env=False, headers={"Origin": base(ui)}) as stranger:
        for path in ("/api/state", "/api/runs", "/api/watches", "/api/collections", "/api/commands"):
            assert stranger.get(path).status_code == 401
            assert stranger.get(path, headers={"Authorization": "Bearer guess"}).status_code == 401
        assert stranger.post("/api/runs", json={"goal": "g", "url": "https://example.test"}).status_code == 401
        assert stranger.post("/api/session", json={"code": "guess"}).status_code == 403
    code = ui.server.link().split("code=")[1]
    with httpx.Client(base_url=base(ui), trust_env=False, headers={"Origin": base(ui)}) as person:
        first = person.post("/api/session", json={"code": code})
        assert first.status_code == 200 and len(first.json()["token"]) >= 40
        assert person.post("/api/session", json={"code": code}).status_code == 403  # used once


@pytest.mark.parametrize("headers", [
    {"Host": "evil.example:{port}"},  # DNS rebinding: an outside name that resolves here
    {"Host": "localhost:{port}"},
    {"Host": "127.0.0.1"},
    {"Origin": "https://evil.example"},  # another site's page asking
    {"Origin": "null"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
])
def test_another_sites_page_is_refused(ui: Ui, headers: dict[str, str]) -> None:
    sent = {name: value.format(port=ui.server.port) for name, value in headers.items()}
    with session(ui) as person:
        assert person.get("/api/state?since=0").status_code == 200
        assert person.get("/api/state?since=0", headers=sent).status_code == 403
        assert person.get("/", headers=sent).status_code == 403
        post = person.post("/api/runs", json={"goal": "g", "url": "https://example.test"}, headers=sent)
        assert post.status_code == 403


def test_a_form_or_a_post_without_an_origin_is_refused(ui: Ui) -> None:
    with session(ui) as person:
        del person.headers["Origin"]
        assert person.post("/api/runs", json={"goal": "g", "url": "https://example.test"}).status_code == 403
        form = person.post("/api/runs", data={"goal": "g"}, headers={"Origin": base(ui)})
        assert form.status_code == 415
        huge = person.post("/api/runs", content=b"x" * 70_000,
                           headers={"Origin": base(ui), "Content-Type": "application/json"})
        assert huge.status_code == 400


def test_the_page_runs_only_its_own_script_and_cannot_be_framed(ui: Ui) -> None:
    with httpx.Client(base_url=base(ui), trust_env=False) as browser:
        for path in ("/", "/app.js", "/app.css", "/icon.svg"):
            reply = browser.get(path)
            assert reply.status_code == 200
            assert reply.headers["Content-Security-Policy"] == CSP
            assert reply.headers["X-Frame-Options"] == "DENY" and reply.headers["Cache-Control"] == "no-store"
        page = browser.get("/").text
    assert "default-src 'none'" in CSP and "require-trusted-types-for 'script'" in CSP
    assert "unsafe" not in CSP and "http" not in CSP  # no inline code, no third-party source
    assert "<script>" not in page and "onclick=" not in page and "://" not in page.replace("http-equiv", "")
    for name in ("app.js", "app.css", "index.html"):
        source = (ROOT / "hydra_aci" / "ui" / "static" / name).read_text(encoding="utf-8")
        assert "innerHTML" not in source and "insertAdjacentHTML" not in source and "outerHTML" not in source
        assert "@import" not in source and "url(http" not in source and "cdn" not in source.lower()


def test_neither_the_code_nor_the_token_is_logged(ui: Ui, caplog: pytest.LogCaptureFixture,
                                                  capfd: pytest.CaptureFixture[str]) -> None:
    caplog.set_level(logging.DEBUG)
    code = ui.server.link().split("code=")[1]
    with httpx.Client(base_url=base(ui), trust_env=False, headers={"Origin": base(ui)}) as person:
        token = person.post("/api/session", json={"code": code}).json()["token"]
        person.headers["Authorization"] = f"Bearer {token}"
        person.get("/api/state?since=0")
        person.get("/api/nothing")
        person.post("/api/runs", json={"goal": 1, "url": 2})
        person.post("/api/runs/x/stop", json={})
    written = caplog.text + "".join(capfd.readouterr())
    assert token not in written and code not in written


def _card(ui: Ui, reason: PauseReason, **fields: Any) -> PauseRecord:
    """A card on the desk, as a waiting run would show it."""

    async def show() -> PauseRecord:
        desk = ui.desk
        run = desk._new("run", "a goal", "https://example.test", False)
        now = desk.clock.now()
        record = PauseRecord(id=f"pause_{len(desk.cards)}", task="task_1", created_at=now,
                             expires_at=now + timedelta(minutes=30),
                             card=PauseCard(reason=reason, site="example.test", **fields))
        desk._show(run, record)
        return record

    return ui.run(show())


def test_an_answer_must_name_the_exact_card_that_was_shown(ui: Ui) -> None:
    record = _card(ui, PauseReason.FINANCIAL, title="Pay CHF 10")
    with session(ui) as person:
        shown = person.get("/api/state?since=0").json()["cards"][0]
        answer = f"/api/cards/{record.id}/answer"
        yes = {"decision": "approve", "version": shown["version"], "card": shown["digest"]}
        assert person.post(answer, json={**yes, "version": 2}).status_code == 409
        assert person.post(answer, json={**yes, "card": "0" * 64}).status_code == 409
        assert person.post(answer, json={"decision": "approve"}).status_code == 409

        # the card changes under the same id: the old yes no longer fits it
        changed = record.evolve(card=record.card.evolve(title="Pay CHF 900"))
        ui.call(lambda: setattr(ui.desk.cards[record.id], "record", changed))
        refused = person.post(answer, json=yes)
        assert refused.status_code == 409 and "changed" in refused.json()["error"]
        assert not ui.call(lambda: ui.desk.cards[record.id].reply.done())

        new = {"decision": "approve", "version": changed.version, "card": card_digest(changed)}
        assert person.post(answer, json=new).status_code == 200
        assert person.post(answer, json=new).status_code == 409  # once
    assert ui.call(lambda: ui.desk.cards[record.id].reply.result().answer.version_seen) == changed.version


def test_each_kind_of_card_takes_only_its_own_answers(ui: Ui) -> None:
    question = _card(ui, PauseReason.CLARIFICATION, title="Which?", question="Which city?")
    sign_in = _card(ui, PauseReason.AUTHENTICATION, title="Sign in", sign_in_url="https://example.test/login")
    payment = _card(ui, PauseReason.FINANCIAL, title="Pay")
    for record, decision in ((question, "approve"), (sign_in, "approve"), (sign_in, "value"),
                             (payment, "value"), (payment, "yes")):
        with pytest.raises(Refused):
            ui.call(lambda r=record, d=decision: ui.desk.answer(r.id, r.version, card_digest(r), d, "Basel"))
    with pytest.raises(Refused):
        ui.run(ui.desk.sign_in(payment.id, payment.version, card_digest(payment)))
    assert not any(ui.call(lambda: [c.reply.done() for c in ui.desk.cards.values()]))


def test_site_and_model_text_is_shown_as_text(ui: Ui) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    _card(ui, PauseReason.FINANCIAL, title=HOSTILE, action=HOSTILE,
          lines=(CardLine(label=HOSTILE, value=HOSTILE, source=SourcePolicy.PAGE_OPTION),
                 CardLine(label="bell\x07", value="right\u202eleft")))
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(ui.server.link())
        card = page.get_by_role("article")
        sync_api.expect(card).to_contain_text("<img src=x onerror=")
        sync_api.expect(card).to_contain_text("right\\u202eleft")
        assert page.locator("img[src=x], #view script, #cards script").count() == 0
        assert page.evaluate("window.hacked === undefined")
        refused = page.evaluate("() => { try { document.body.innerHTML = '<b>x</b>'; return false } "
                                "catch (e) { return true } }")
        assert refused  # even a mistake in this page's own script could not make markup of it
        browser.close()


def test_no_secret_reaches_the_screen(ui: Ui, server: WorldServer) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    ui.plans["Dune"] = [DUNE]
    secret, card_number = "hunter2-Zq9!xT", "4111 1111 1111 1111"
    goal = f"How many copies of Dune at {url}? My password is {secret} and my card {card_number}."
    with session(ui) as person:
        run = person.post("/api/runs", json={"goal": goal, "url": url}).json()["id"]
        for _ in range(600):
            detail = person.get(f"/api/runs/{run}").json()
            if detail["state"] == "done":
                break
            time.sleep(0.1)
        everything = json.dumps([detail, person.get("/api/state?since=0").json(), person.get("/api/runs").json()])
    assert detail["state"] == "done", detail
    assert secret not in everything and card_number not in everything


def test_hydras_own_fetches_and_browsers_cannot_reach_the_screen(ui: Ui) -> None:
    port = ui.server.port
    allowed = AllowList.of(f"127.0.0.1:{port}", f"localhost:{port}")  # even when a grant or a goal names it

    async def fetch(url: str) -> None:
        egress = HttpEgress(allow=allowed)
        try:
            with pytest.raises(EgressRefused):
                await egress.fetch(FetchRequest(url=url))
        finally:
            await egress.aclose()

    async def browse() -> tuple[list[int], int]:
        from playwright.async_api import async_playwright

        async with PinningProxy(AddressGuard(allowed)) as proxy, async_playwright() as playwright:
            browser = await playwright.chromium.launch(**launch_options(proxy.url))
            page = await browser.new_page()
            seen = []
            for url in (f"http://127.0.0.1:{port}/", f"http://localhost:{port}/app.js"):
                response = await page.goto(url)
                seen.append(response.status if response else 0)
            await browser.close()
            return seen, len(proxy.refusals)

    for url in (f"http://127.0.0.1:{port}/", f"http://localhost:{port}/api/state"):
        ui.run(fetch(url))
    statuses, refusals = ui.run(browse())
    assert all(status >= 400 for status in statuses) and refusals >= 2, statuses


def test_a_run_aimed_at_the_screen_reads_nothing_from_it(ui: Ui) -> None:
    ui.plans["look"] = [DUNE]
    url = base(ui)
    with session(ui) as person:
        run = person.post("/api/runs", json={"goal": f"look at {url}", "url": url}).json()["id"]
        for _ in range(600):
            detail = person.get(f"/api/runs/{run}").json()
            if detail["state"] == "done":
                break
            time.sleep(0.1)
    assert detail["state"] == "done" and detail["status"] != "verified"
    assert detail["values_read"] == [] and "Hydra</title>" not in json.dumps(detail)


def test_an_outside_callers_run_stays_the_persons_to_answer(ui: Ui, server: WorldServer) -> None:
    """A caller's card shows on the screen with its name; the caller can collect but never approve."""

    world, url, goal = booking(server)
    ui.desk.settings.models = lambda goal: ScriptedProvider(lambda prompt: BOOK)
    caller = Caller(caller="Trip Planner", caller_id="c1")

    async def caller_runs() -> str:
        async with api.Hydra(ScriptedProvider(lambda prompt: BOOK), store_path=ui.desk.path,
                             allow=api.named_private_destination(url)) as hydra:
            await hydra.store.put_caller(caller, _grant(url), token_hash="h")
            await hydra.refresh_grants()
            result = await hydra.run(goal, url, RunOptions(asked_by=caller))
            assert result.status is RunStatus.NEEDS_CONFIRMATION, result
            again = await hydra.resume(result.pauses[0].id, asked_by=caller)  # all a caller can do
            assert again.status is RunStatus.NEEDS_CONFIRMATION
            return result.pauses[0].id

    pause = ui.run(caller_runs())
    assert world.commits == []
    tools = [tool.name for tool in _CORE]  # an MCP client's whole surface: nothing that approves or opens a screen
    assert not [name for name in tools if "approve" in name or "answer" in name or name.endswith("_ui")]
    with session(ui) as person:
        entry = next(r for r in person.get("/api/runs").json() if r["pause"] == pause)
        assert entry["asked_by"] == "Trip Planner"
        assert person.post(f"/api/cards/{pause}/resume", json={}).status_code == 200
        for _ in range(600):
            cards = person.get("/api/state?since=0").json()["cards"]
            if cards:
                break
            time.sleep(0.1)
        assert cards[0]["asked_by"] == "Trip Planner" and world.commits == []


def _grant(url: str) -> Any:
    from hydra_aci.core.surfaces.callers import caller_for

    return caller_for("Trip Planner", "x", [url], writes=True)[1]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows opens links with no program a test can stand in for")
def test_the_link_goes_to_the_persons_browser_and_never_to_the_terminal(tmp_path: Path) -> None:
    opened = tmp_path / "opened"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for opener in ("xdg-open", "open"):  # Linux, macOS
        (bin_dir / opener).write_text(f'#!/bin/sh\necho "$1" >> "{opened}"\n', encoding="utf-8")
        (bin_dir / opener).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("HYDRA_") and k != "WAYLAND_DISPLAY"}
    env.update(PATH=f"{bin_dir}{os.pathsep}{env['PATH']}", DISPLAY=":99", PYTHONPATH=str(ROOT),
               XDG_DATA_HOME=str(tmp_path / "data"))
    out = tmp_path / "out"
    with open(out, "w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-m", "hydra_aci", "ui", "--store", str(tmp_path / "s.db")],
                                   env=env, cwd=str(ROOT), stdout=log, stderr=log, stdin=subprocess.DEVNULL)
    try:
        for _ in range(600):
            if opened.exists() and "Hydra is open" in out.read_text(encoding="utf-8"):
                break
            time.sleep(0.1)
        link = opened.read_text(encoding="utf-8").strip()
        code = link.split("#code=")[1]
        origin = link.split("/#")[0]
        with httpx.Client(base_url=origin, trust_env=False, headers={"Origin": origin}) as person:
            token = person.post("/api/session", json={"code": code}).json()["token"]
            state = person.get("/api/state?since=0", headers={"Authorization": f"Bearer {token}"}).json()
        assert state["approvals"] == "payments" and state["model"] == ""
    finally:
        process.send_signal(2)  # Ctrl-C
        process.wait(30)
    written = out.read_text(encoding="utf-8")
    assert process.returncode == 0, written
    assert code not in written and token not in written and "#code" not in written


def test_without_a_browser_it_stops_rather_than_print_the_link(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HYDRA_")}
    env.update(HYDRA_APPROVAL_BROWSER="0", PYTHONPATH=str(ROOT), XDG_DATA_HOME=str(tmp_path / "data"))
    done = subprocess.run([sys.executable, "-m", "hydra_aci", "ui", "--store", str(tmp_path / "s.db")], env=env,
                          cwd=str(ROOT), capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    assert done.returncode == 2
    assert "could not open your browser" in done.stderr and "#code" not in done.stdout + done.stderr
