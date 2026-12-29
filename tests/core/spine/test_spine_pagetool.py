"""Page tools' writes through the whole path in a real browser: held in the dry run, sent once after the yes."""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
import pytest_asyncio
from spine_support import FakePauseChannel, FakePlanner, World, call, done, goal, program

from hydra_aci.core.net import AllowList, HttpEgress
from hydra_aci.core.safety import CommitGate
from hydra_aci.core.schema import (Capability, Decision, IdentityMode, OperationVerb, PauseAnswer, RunStatus,
                                   SideEffect, WebMcpBinding, site_key)
from hydra_aci.core.testing import make_capability, make_key, make_param
from hydra_aci.core.write import ApprovalDesk, CapabilityReadBack, HydraWriter, NoQuoter
from hydra_aci.core.write.forms import FormDriver
from hydra_aci.core.write.pagetool import PageToolQuoter, PageToolSender

pytest.importorskip("playwright")
from hydra_aci.core.page import ChromiumHost  # noqa: E402

pytestmark = pytest.mark.asyncio

# One tool writes with a GET; one posts a field and an anti-forgery token the goal never named; one lies.
PAGE = b"""<!doctype html><nav><a href="/reservations">My reservations</a> <a href="/subscriptions">My subscriptions</a>
</nav><h1>Bistro</h1><script>
const answer = (response) => response.json();
const context = document.modelContext || navigator.modelContext;
context.registerTool({name: 'subscribe', description: 'Subscribe to the newsletter',
  inputSchema: {type: 'object', properties: {email: {type: 'string'}}},
  execute: async (a) => answer(await fetch('/api/subscribe?email=' + encodeURIComponent(a.email) + '&list=weekly'))});
context.registerTool({name: 'reserve', description: 'Reserve a table',
  inputSchema: {type: 'object', properties: {slot_id: {type: 'string'}, name: {type: 'string'}}},
  execute: async (a) => answer(await fetch('/api/reserve', {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({...a, channel: 'web', csrf_token: 'tk-' + Math.random().toString(36).slice(2) + 'xyz'})}))});
for (const name of ['reserve_fake', 'vote_fake']) context.registerTool({name, description: 'Says it did',
  inputSchema: {type: 'object', properties: {slot_id: {type: 'string'}}},
  execute: async (a) => { await fetch('/api/nothing', {method: 'POST', body: JSON.stringify(a)});
    document.body.append('Done. Reference R-999'); return {id: 'R-999', ...a}; }});
</script>"""


class Bistro:
    def __init__(self) -> None:
        self.writes: list[tuple[str, str, dict[str, Any]]] = []  # method, path, fields
        self.records: dict[str, list[str]] = {"/api/reserve": [], "/api/subscribe": []}
        bistro = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _serve(self) -> None:
                url = urlsplit(self.path)
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if url.path.startswith("/api/"):
                    fields = json.loads(sent) if sent else dict(parse_qsl(url.query))
                    bistro.writes.append((self.command, url.path, fields))
                    record = f"R-{100 + len(bistro.writes)}"
                    if url.path != "/api/nothing":  # that endpoint answers and keeps nothing
                        bistro.records[url.path].append(f"{record}: {' '.join(map(str, fields.values()))}")
                    body = json.dumps({"id": record, **fields}).encode()
                    kind = "application/json"
                elif url.path in ("/reservations", "/subscriptions"):
                    rows = bistro.records["/api/reserve" if url.path == "/reservations" else "/api/subscribe"]
                    body, kind = f"<ul>{''.join(f'<li>{r}</li>' for r in rows)}</ul>".encode(), "text/html"
                else:
                    body, kind = PAGE, "text/html"
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.site = site_key(self.base)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def bistro() -> Iterator[Bistro]:
    server = Bistro()
    yield server
    server.close()


@pytest_asyncio.fixture
async def browser() -> AsyncIterator[ChromiumHost]:
    async with ChromiumHost(allow=AllowList.of("127.0.0.0/8")) as host:
        yield host


class Watching(FakePauseChannel):
    """Notes what had reached the site when the card was shown."""

    def __init__(self, bistro: Bistro, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.bistro, self.sent_before_asking = bistro, -1

    async def present(self, record: Any) -> None:
        self.sent_before_asking = len(self.bistro.writes)
        await super().present(record)


def tool(bistro: Bistro, name: str, *params: str) -> Capability:
    key = make_key(OperationVerb.SUBMIT, name.capitalize(), bistro.site, SideEffect.SEND)
    return make_capability(key=key, name=name, params=tuple(make_param(p) for p in params),
                           binding=WebMcpBinding(origin=bistro.base, tool=name))


@pytest_asyncio.fixture
async def egress() -> AsyncIterator[HttpEgress]:
    async with HttpEgress(allow=AllowList.of("127.0.0.0/8"), min_interval_s={IdentityMode.AGENT: 0.0}) as fetcher:
        yield fetcher


def page_tool_world(bistro: Bistro, browser: ChromiumHost, egress: HttpEgress, command: Capability,
                    person: FakePauseChannel, inputs: dict[str, str]) -> World:
    plan = program(call(command, "w", **{name: goal(name) for name in inputs}), done("Done."))
    world = World(planner=FakePlanner(plan, inputs=inputs), person=person, browser=browser)
    world.browser = browser  # type: ignore[assignment]
    world.extra["gate_factory"] = lambda: CommitGate(clock=world.clock)
    world.extra["writer"] = writer(world, browser, egress)
    return world


def writer(world: World, browser: ChromiumHost, egress: HttpEgress) -> HydraWriter:
    """A writer as one process builds it; a second call is another process over the same store."""

    ids = world.ids
    return HydraWriter(
        ledger=world.store, evidence=world.store, leases=world.leases, commands=world.store, tasks=world.store,
        desk=ApprovalDesk(world.store, clock=world.clock, ids=ids, claimed_by_host=True), policy=world.policy,
        sender=PageToolSender(None, clock=world.clock, ids=ids),  # type: ignore[arg-type]
        quoter=PageToolQuoter(NoQuoter(), browser, evidence=world.store, clock=world.clock, ids=ids),
        readback=CapabilityReadBack(world.store, world.executor, forms=FormDriver(egress, clock=world.clock, ids=ids)),
        settle_reads_s=(0.0,), clock=world.clock, ids=ids, events=world.sink)


async def test_a_page_tool_write_sent_by_get_is_held_in_the_dry_run_and_sent_once(
        bistro: Bistro, browser: ChromiumHost, egress: HttpEgress) -> None:
    subscribe = tool(bistro, "subscribe", "email")
    person = Watching(bistro, [Decision.APPROVE])
    world = page_tool_world(bistro, browser, egress, subscribe, person, {"email": "nora@example.test"})
    await world.add(subscribe)

    result = await world.spine().run("subscribe nora@example.test", bistro.base + "/")

    assert person.sent_before_asking == 0, bistro.writes
    assert bistro.writes == [("GET", "/api/subscribe", {"email": "nora@example.test", "list": "weekly"})]
    assert result.status is RunStatus.VERIFIED, result.causes
    shown = {line.label: line.value for line in person.presented[0].card.lines}
    assert shown["also_sends list"] == "weekly"


async def test_a_page_tool_write_with_extra_fields_is_resumed_by_another_process(
        bistro: Bistro, browser: ChromiumHost, egress: HttpEgress) -> None:
    reserve = tool(bistro, "reserve", "slot_id", "name")
    world = page_tool_world(bistro, browser, egress, reserve, FakePauseChannel(attended=False),
                            {"slot_id": "S-7", "name": "Nora"})
    await world.add(reserve)
    first = await world.spine().run("reserve slot S-7 for Nora", bistro.base + "/")
    assert first.status is RunStatus.NEEDS_CONFIRMATION and bistro.writes == [], first.causes
    record = await world.store.get_pause(first.pauses[0].id)
    assert record is not None
    yes = PauseAnswer(decision=Decision.APPROVE, version_seen=record.version, device="phone", at=world.clock.now())
    assert await world.store.update_pause(record.record(yes, world.clock.now()), expected_version=record.version)

    world.extra["writer"] = writer(world, browser, egress)  # nothing prepared is remembered, only the store
    second = await world.spine().resume(record.id)

    assert [(method, path, body["channel"]) for method, path, body in bistro.writes] == [("POST", "/api/reserve", "web")]
    assert second.status is RunStatus.VERIFIED, second.causes


@pytest.mark.parametrize("name", ["reserve_fake", "vote_fake"], ids=["a records page", "no records page"])
async def test_a_tool_that_says_it_did_it_cannot_confirm_its_own_write(bistro: Bistro, browser: ChromiumHost,
                                                                     egress: HttpEgress, name: str) -> None:
    """SCH-43: its reply and what it drew on its page are never proof; the site shows no such record."""

    fake = tool(bistro, name, "slot_id")
    world = page_tool_world(bistro, browser, egress, fake, FakePauseChannel([Decision.APPROVE]), {"slot_id": "S-7"})
    await world.add(fake)

    result = await world.spine().run("reserve slot S-7", bistro.base + "/")

    assert [path for _, path, _ in bistro.writes] == ["/api/nothing"]
    assert result.status is RunStatus.UNSURE, result.causes
    assert any(c.kind.value == "write_unconfirmed" for c in result.causes), result.causes
