"""Signing in: the person's password manager answers the pause; Hydra holds only the session.

Real testbed sites over HTTP. The secrets test greps everything a run leaves
behind for the password and for the session token the site issued.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from benchmarks.testbed.people import secrets_for
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.walls import human_code
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core import api
from hydra_aci.core.access.signin import SignIns
from hydra_aci.core.net.addresses import AllowList
from hydra_aci.core.net.egress import HttpEgress
from hydra_aci.core.page.host import ChromiumHost
from hydra_aci.core.ports import FetchRequest
from hydra_aci.core.safety.vault import Vault
from hydra_aci.core.schema import (
    HttpBinding,
    IdentityMode,
    Method,
    PauseCard,
    PauseReason,
    PauseRecord,
    RunStatus,
    origin_of,
    site_key,
)
from hydra_aci.core.surfaces.job import run_job
from hydra_aci.core.surfaces.signin import Login, PasswordManager, logins_from
from hydra_aci.core.surfaces.signin_window import SignInWindow
from hydra_aci.core.testing.factories import make_capability

LOOPBACK = AllowList.of("127.0.0.0/8")
LOANS = 'r1 = call listLoans()\ndone answer="{r1.loans}"'


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def manager(server: WorldServer, site: str, sessions: SignIns, **secrets: str) -> PasswordManager:
    url = server.bases[site]
    job = {"sites": {site: url}, "secrets": {**secrets_for([site]), **secrets}}
    return PasswordManager(logins_from(job), sessions, allow=LOOPBACK, start_url=url)


def card(url: str | None, reason: PauseReason = PauseReason.AUTHENTICATION) -> PauseRecord:
    fields = {"sign_in_url": url} if url else {}
    return PauseRecord(id="pause_0001", task="task_0001", created_at=datetime.now(timezone.utc),
                       card=PauseCard(reason=reason, title="Sign in", site="127.0.0.1", **fields))


async def answer(person: PasswordManager, record: PauseRecord):  # type: ignore[no-untyped-def]
    await person.present(record)
    return await person.wait(record.id, timeout_s=30.0)


def leaked(world: World, texts: list[bytes]) -> list[str]:
    values = [secrets_for(["library"])["library_password"], *world.sessions["library"]]
    return [value for value in values for text in texts if value.encode() in text]


@pytest.mark.asyncio
async def test_a_secured_api_pauses_for_sign_in_and_no_secret_is_left_behind(
        server: WorldServer, tmp_path: Path, caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("HYDRA_VAULT_KEY", "a2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2s=")  # a test key, on disk
    world = server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    sessions = SignIns(Vault.open(tmp_path / "vault.json"))
    events: list[str] = []
    async with api.Hydra(api.scripted_model(LOANS), store_path=tmp_path / "store.db", allow=LOOPBACK,
                         sessions=sessions, person=manager(server, "library", sessions),
                         on_event=lambda event: events.append(repr(event))) as hydra:
        result = await hydra.run(f"Sign in to the library ({url}) and list my loans.", url)
        assert result.answer is not None
        evidence = [await hydra.store.get_evidence(v.evidence) for v in result.answer.values]

    assert result.status is RunStatus.VERIFIED
    assert [p.card.reason for p in result.pauses] == [PauseReason.AUTHENTICATION]
    titles = [v.value for v in result.answer.values if (v.name or "").endswith("title")]
    assert titles == [loan["title"] for loan in world.state["library"]["loans"]]
    assert len(world.sessions["library"]) == 1  # one sign-in

    stored = [file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()]
    assert (tmp_path / "vault.json").exists() and len(stored) >= 2
    seen = [caplog.text, result.model_dump_json(), *events, *(e.model_dump_json() for e in evidence if e)]
    assert leaked(world, stored + [text.encode() for text in seen]) == []


@pytest.mark.asyncio
async def test_without_the_person_hydra_never_signs_in(server: WorldServer, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    world = server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    plans = tmp_path / "plans.json"
    plans.write_text(json.dumps({"t1": LOANS}))
    monkeypatch.setenv("HYDRA_SCRIPTED_PLANS", str(plans))
    monkeypatch.setenv("HYDRA_ALLOW_PRIVATE", "127.0.0.0/8")

    out = await run_job({"task_id": "t1", "goal": f"List my loans at the library ({url}).", "start_url": url,
                         "store_dir": str(tmp_path / "s"), "sites": {"library": url}, "secrets": {}})

    assert out["status"] == "needs_auth"
    assert not world.sessions.get("library")


@pytest.mark.asyncio
async def test_a_session_reads_html_pages_and_only_its_own_origin(server: WorldServer) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["portal"]
    sessions = SignIns(Vault())

    reply = await answer(manager(server, "portal", sessions), card(url + "bills"))

    assert reply is not None and reply.secret is None
    mine = make_capability(params=(), binding=HttpBinding(method=Method.GET, url=url + "bills"),
                           identity=IdentityMode.PERSON_SESSION)
    handle = sessions.handle_for(mine)
    assert handle is not None
    async with HttpEgress(allow=LOOPBACK, vault=sessions.vault) as egress:
        page = await egress.fetch(FetchRequest(url=url + "bills", credential=handle,
                                               identity=IdentityMode.PERSON_SESSION))
    assert page.url == url + "bills" and "CHF" in page.text()
    assert sessions.handle_for(mine.evolve(identity=IdentityMode.AGENT)) is None  # never lent to an agent read
    elsewhere = make_capability(params=(), binding=HttpBinding(method=Method.GET,
                                                              url=server.bases["library"] + "api/loans"),
                                identity=IdentityMode.PERSON_SESSION)
    assert sessions.handle_for(elsewhere) is None
    sessions.keep(url, SecretStr("sid=old"), expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert sessions.handle_for(mine) is None  # an expired session is not offered: the wall asks the person


@pytest.mark.asyncio
async def test_only_a_walls_sign_in_card_is_answered(server: WorldServer) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    sessions = SignIns(Vault())
    person = manager(server, "library", sessions)

    for record in (card(None),  # a pause written in a plan has no sign-in page
                   card(url + "account", PauseReason.FINANCIAL),
                   card(server.bases["portal"] + "bills")):  # no password for that origin
        assert await answer(person, record) is None
    wrong = manager(server, "library", sessions, library_password="not-it")
    assert await answer(wrong, card(url + "account")) is None
    assert sessions.vault.handles() == []


@pytest.mark.asyncio
async def test_the_password_is_not_posted_to_another_origin(serve_pages) -> None:  # type: ignore[no-untyped-def]
    other = serve_pages({})
    form = f'<form method="post" action="{other}/take"><input name="u"><input type="password" name="p"></form>'
    site = serve_pages({"/login": form})
    sessions = SignIns(Vault())
    person = PasswordManager({site: Login(SecretStr("nora"), SecretStr("pw-123456"))}, sessions, allow=LOOPBACK)

    assert await answer(person, card(site + "/login")) is None
    assert serve_pages.posts == []



async def pass_in_window(page: Any, world: World) -> None:
    """The person in Hydra's window: the one-time code from their phone."""

    await page.fill("input[name=code]", human_code(world, "portal"))
    await page.click("button[type=submit]")
    await asyncio.sleep(60)  # the window closes itself; this is cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["code", "window"])
async def test_a_passed_check_never_gives_agent_pages_the_persons_session(server: WorldServer, how: str) -> None:
    """SAF-10: pages of every identity load passed checks, so no session cookie goes in."""

    world = server.load(WorldConfig(seed=3, walls={"portal": {"kind": "human_check", "paths": ["/bills"]}}))
    url = server.bases["portal"]
    bills, origin = url + "bills", origin_of(url)
    sessions = SignIns(Vault())
    person = manager(server, "portal", sessions)
    assert await answer(person, card(url + "login")) is not None  # signed in: the person's session is kept
    session = person.session_cookies(origin)
    assert session

    if how == "code":
        assert await person.verify_code(bills, human_code(world, "portal"))
    else:
        window = SignInWindow(sessions, allow=LOOPBACK, headless=True,
                              person=lambda page: pass_in_window(page, world))
        assert await window.open(card(bills, PauseReason.HUMAN_CHECK))

    shared = sessions.checks[origin]
    assert list(shared) == ["wall_portal"]
    assert not set(shared.values()) & set(session.values())
    async with ChromiumHost(allow=LOOPBACK) as browser:
        browser.checks = sessions.checks
        page = await browser.open_page(identity=IdentityMode.AGENT, site=site_key(url))
        await page.goto(bills)
        held = {c["name"]: c["value"] for c in await page.cookies()}
        landed = await page.url()
    assert held.get("wall_portal") == shared["wall_portal"]  # the check stays passed
    assert not set(held.values()) & set(session.values()) and "/login" in landed  # but not signed in


@pytest.mark.asyncio
async def test_a_sign_in_in_the_window_shares_nothing_with_other_pages(server: WorldServer) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["portal"]
    sessions = SignIns(Vault())
    username, password = secrets_for(["portal"])["portal_username"], secrets_for(["portal"])["portal_password"]

    async def types(page: Any) -> None:
        await page.fill("input[name=username]", username)
        await page.fill("input[name=password]", password)
        await page.click("button[type=submit]")
        await asyncio.sleep(60)

    window = SignInWindow(sessions, allow=LOOPBACK, headless=True, person=types)

    assert await window.open(card(url + "bills"))
    assert sessions.handle_at(url) is not None and not sessions.checks.get(origin_of(url))


@pytest.mark.parametrize("onward", [405, 409])
@pytest.mark.asyncio
async def test_a_sign_in_that_leads_to_a_forms_target_still_counts(onward: int) -> None:
    """"next" may name an address that takes only a POST; the session cookie says the sign-in worked."""

    class Members(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def send(self, status: int, body: str = "", **headers: str) -> None:
            data = body.encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path.startswith("/login"):
                self.send(200, "<form method='post' action='/login'><input name='user'>"
                               "<input name='password' type='password'><button>Sign in</button></form>")
            elif self.path == "/":
                self.send(200, "<p>Welcome, Nora.</p>")
            else:
                self.send(onward, "<p>Not without its form.</p>")  # 409: a page that needs a value lost here

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send(303, Location="/tools/review", Set_Cookie="sid=ok; Path=/")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Members)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        sessions = SignIns(Vault())
        person = PasswordManager({origin: Login(SecretStr("nora"), SecretStr("pw-123456"))}, sessions, allow=LOOPBACK)
        assert await answer(person, card(origin + "/login?next=/tools/review")) is not None
        assert person.session_cookies(origin).get("sid") == "ok"
    finally:
        server.shutdown()
