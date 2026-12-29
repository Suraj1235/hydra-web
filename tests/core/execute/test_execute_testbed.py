"""The executor against the testbed sites over the real egress, commit gate, MCP SDK and Chromium.

Why: fakes agree with the code that wrote them. Here every request passes the
real gate and every result is compared with what the site itself holds.
"""

from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core.execute import HydraExecutor
from hydra_aci.core.net import AllowList, HttpEgress
from hydra_aci.core.ports import BoundArg, ExecutionContext
from hydra_aci.core.safety import CommitGate, EffectClassifier, HydraPolicy
from hydra_aci.core.schema import (PERSON, AdmittedServer, Budget, Capability, DescriptorState, ElementDescriptor,
                                   EffectState,
                                   Expectation, GoalRef, GraphQlBinding, GuidedStep, HttpBinding, HumanStep,
                                   IdentityMode, LayoutBinding, McpArg, McpBinding, Method, OperationVerb, OutputSchema, PageBinding, Param,
                                   Rung, ShapePredicate, SideEffect, Source, SourcePolicy, Verb, Verdict,
                                   ValidationRecord, WebMcpBinding, origin_of, server_id, site_key)
from hydra_aci.core.testing import (FakeClock, MemoryStore, RecordingSink, SequentialIds, make_capability, make_key,
                                    make_param)

pytestmark = pytest.mark.asyncio(loop_scope="module")

LOOPBACK = AllowList.of("127.0.0.0/8")
NO_WAIT = {IdentityMode.AGENT: 0.0, IdentityMode.PERSON_SESSION: 0.0}


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def _chromium() -> bool:
    if importlib.util.find_spec("playwright") is None:
        return False
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    def probe() -> bool:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as runtime:
            return Path(runtime.chromium.executable_path).exists()

    try:
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(probe).result(timeout=60)
    except Exception:  # noqa: BLE001 - no usable browser means the browser tests skip
        return False


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def browser() -> AsyncIterator[Any]:
    if not _chromium():
        pytest.skip("Chromium is not installed")
    from hydra_aci.core.page import ChromiumHost

    async with ChromiumHost(allow=LOOPBACK) as host:
        yield host


@dataclass
class Live:
    world: World
    executor: HydraExecutor
    egress: HttpEgress
    gate: CommitGate
    store: MemoryStore
    clock: FakeClock
    sink: RecordingSink

    def base(self, site: str) -> str:
        return self.world.bases[site]

    def context(self, *, page: Any = None, task: str = "task_1") -> ExecutionContext:
        return ExecutionContext(task_id=task, node_id="node_1", step=0, asked_by=PERSON, attended=True,
                                budget=Budget(), page=page, gate=self.gate)


@pytest_asyncio.fixture(loop_scope="module")
async def live(server: WorldServer) -> AsyncIterator[Live]:
    async with _live(server, WorldConfig()) as made:
        yield made


class _live:
    def __init__(self, server: WorldServer, config: WorldConfig) -> None:
        self.server, self.config = server, config

    async def __aenter__(self) -> Live:
        world = self.server.load(self.config)
        clock, store, sink = FakeClock(), MemoryStore(), RecordingSink()
        gate = CommitGate(clock=clock)
        self.egress = HttpEgress(allow=LOOPBACK, gate=gate, min_interval_s=NO_WAIT)
        executor = HydraExecutor(egress=self.egress, safety=HydraPolicy(clock=clock), classifier=EffectClassifier(),
                                 clock=clock, ids=SequentialIds(), evidence=store, events=sink, store=store,
                                 ledger=store, profiles=store, servers=store, gate=gate)
        return Live(world, executor, self.egress, gate, store, clock, sink)

    async def __aexit__(self, *exc: object) -> None:
        await self.egress.aclose()


def bound(value: Any) -> BoundArg:
    return BoundArg(value=value, source=SourcePolicy.GOAL)


def command(base: str, verb: OperationVerb, entity: str, *, effect: SideEffect = SideEffect.READ,
            **fields: Any) -> Capability:
    fields.setdefault("output", OutputSchema())
    fields.setdefault("expected", Expectation(response=ShapePredicate(status=(200,))))
    return make_capability(key=make_key(verb, entity, site_key(base), effect), **fields)


def cells(rows: Any, name: str) -> list[Any]:
    return [row[name].value for row in rows if name in row]


def products(world: World, words: str) -> list[dict[str, Any]]:
    return [p for p in world.state["shop"]["products"].values()
            if all(w in f"{p['name']} {p['category']}".casefold() for w in words.split())]


# -- request routes ----------------------------------------------------------------------


async def test_an_http_read_returns_exactly_what_the_site_holds(live: Live) -> None:
    """EXE-20/25: built from the binding template, sent through egress, typed rows with evidence."""

    base = live.base("shop")
    capability = command(base, OperationVerb.SEARCH, "Product", params=(make_param("q"),),
                         binding=HttpBinding(method=Method.GET, url=f"{base}api/products?q={{q}}"))
    result = await live.executor.run(capability, {"q": bound("kettle")}, live.context())
    assert result.verdict is Verdict.PASSED, result.detail
    truth = products(live.world, "kettle")
    assert truth, "the world should hold kettles"
    assert sorted(cells(result.rows, "name")) == sorted(p["name"] for p in truth)
    assert sorted(cells(result.rows, "price")) == sorted(p["price"] for p in truth)
    ids = {e.id for e in result.evidence}
    assert all(cell.evidence in ids and cell.read_at is not None for row in result.rows for cell in row.values())


async def test_a_refused_date_format_is_rewritten_once_from_its_source(live: Live) -> None:
    """EXE-36/110: the site states its format; the same value is rewritten, never invented."""

    base = live.base("flights")
    capability = command(base, OperationVerb.SEARCH, "Flight",
                         params=(make_param("origin"), make_param("destination"), make_param("date")),
                         binding=HttpBinding(method=Method.GET,
                                             url=f"{base}api/search?from={{origin}}&to={{destination}}&date={{date}}"))
    args = {"origin": bound("ZRH"), "destination": bound("LHR"), "date": bound("18.01.2027")}
    result = await live.executor.run(capability, args, live.context())
    assert result.verdict is Verdict.PASSED, result.detail
    assert "rewritten" in result.detail
    assert result.rows and all(row["price_cents"].value > 0 for row in result.rows)


async def test_an_mcp_read_runs_the_admitted_tool_and_a_booking_waits_for_the_person(live: Live) -> None:
    """§12.1: the pinned tool answers over the official SDK; a paid booking is never sent from here (EXE-88)."""

    pytest.importorskip("mcp")
    if "rooms" not in live.world.bases:
        pytest.skip("no MCP endpoint")
    from hydra_aci.core.resolve.mcp_transport import list_tools

    url = f"{live.base('rooms')}mcp"
    listing = await list_tools(live.egress, url, gate=live.gate)
    assert not listing.error, listing.error
    await live.store.put_server(AdmittedServer(id=server_id(url), artifact=url, transport="streamable-http",
                                               owner="person", tools=listing.pins, admitted_at=live.clock.now()))
    room = Param(name="room_id", ty={"type": "string"}, source_policy=SourcePolicy.GOAL,
                 maps_to=(McpArg(name="room_id"),))
    day = Param(name="date", ty={"type": "string"}, source_policy=SourcePolicy.GOAL, maps_to=(McpArg(name="date"),))
    rooms = command(url, OperationVerb.SEARCH, "Room", params=(),
                    binding=McpBinding(server=server_id(url), tool="list_rooms"))
    listed = await live.executor.run(rooms, {}, live.context())
    assert listed.verdict is Verdict.PASSED, listed.detail
    held = live.world.state["rooms"]["rooms"]
    room_id = next(iter(held))
    availability = command(url, OperationVerb.GET, "Availability", params=(room, day),
                           binding=McpBinding(server=server_id(url), tool="check_availability"))
    result = await live.executor.run(availability, {"room_id": bound(room_id), "date": bound("2027-01-18")},
                                     live.context())
    assert result.verdict is Verdict.PASSED, result.detail
    assert result.values or result.rows
    book = command(url, OperationVerb.CREATE, "Booking", effect=SideEffect.FINANCIAL, params=(room, day),
                   binding=McpBinding(server=server_id(url), tool="book_room"), identity=IdentityMode.PERSON_SESSION)
    refused = await live.executor.run(book, {"room_id": bound(room_id), "date": bound("2027-01-18")},
                                      live.context())
    assert refused.verdict is Verdict.FAILED and "needs_pause" in refused.detail
    assert not live.world.commits


async def test_a_graphql_read_returns_the_events_the_site_holds(live: Live) -> None:
    base = live.base("events")
    capability = command(base, OperationVerb.SEARCH, "Event", params=(make_param("city"),),
                         binding=GraphQlBinding(endpoint=f"{base}graphql",
                                                document="query($city: String) { events(city: $city) "
                                                         "{ id title city date } }",
                                                variables={"city": "{city}"}))
    result = await live.executor.run(capability, {"city": bound("Zurich")}, live.context())
    assert result.verdict is Verdict.PASSED, result.detail
    assert result.rows and set(cells(result.rows, "city")) == {"Zurich"}


async def test_the_return_pass_reads_a_moved_price_again(live: Live) -> None:
    """§15.8 rules 5-7: one pass; the changed value is reported with what it was."""

    base = live.base("shop")
    capability = command(base, OperationVerb.SEARCH, "Product", params=(make_param("q"),),
                         binding=HttpBinding(method=Method.GET, url=f"{base}api/products?q={{q}}"))
    result = await live.executor.run(capability, {"q": bound("kettle")}, live.context())
    price = next(row["price"] for row in result.rows)
    product = next(p for p in products(live.world, "kettle") if p["price"] == price.value)
    product["price"] += 7
    await live.clock.sleep(3_600)
    report = await live.executor.reread([price], live.context())
    assert [(old.value, new.value) for old, new in report.changed] == [(price.value, price.value + 7)]
    assert report.values[0].read_at > price.read_at and not report.stale and report.requests >= 1


# -- the page rungs ------------------------------------------------------------------------


async def test_a_webmcp_tool_the_page_declares_is_called_and_checked(live: Live, browser: Any) -> None:
    """§12.1.4: the bistro's own read-only tool, discovered on the settled page."""

    base = live.base("bistro")
    page = await browser.open_page(identity=IdentityMode.AGENT, gate=live.gate)
    try:
        day = Param(name="date", ty={"type": "string"}, source_policy=SourcePolicy.GOAL,
                    maps_to=(McpArg(name="date"),))
        party = Param(name="party_size", ty={"type": "integer"}, source_policy=SourcePolicy.GOAL,
                      maps_to=(McpArg(name="party_size"),))
        capability = command(base, OperationVerb.SEARCH, "Table", params=(day, party),
                             binding=WebMcpBinding(origin=origin_of(base), tool="search_tables"))
        result = await live.executor.run(capability, {"date": bound("2027-01-15"), "party_size": bound(2)},
                                         live.context(page=page))
        assert result.verdict is Verdict.PASSED, result.detail
        assert "19:00" in cells(result.rows, "time")
    finally:
        await page.close()


async def on_the_page(browser: Any, gate: CommitGate, url: str, *steps: HumanStep) -> dict[str, Any]:
    """An L1 command: a page binding for the layout the site shows, plus the same guided steps."""

    page = await browser.open_page(identity=IdentityMode.AGENT, gate=gate)
    try:
        await page.goto(url)
        layout = await page.layout()
    finally:
        await page.close()
    binding = LayoutBinding(layout=layout, binding=PageBinding(steps=steps),
                            validation=ValidationRecord(state=DescriptorState.ADMITTED))
    guided = tuple(GuidedStep(say=f"{step.verb.value} on the page", human=step) for step in steps)
    return {"binding": None, "layouts": (binding,), "steps": guided, "rung": Rung.L1, "source": Source.DOM}


async def test_guided_steps_search_the_shop_on_the_human_face(live: Live, browser: Any) -> None:
    """EXE-1/50: each verb settles, acts, reads back and records; the page's values are evidence."""

    base = live.base("shop")
    page = await browser.open_page(identity=IdentityMode.AGENT, gate=live.gate)
    try:
        await page.goto(base)
        words = HumanStep(verb=Verb.TYPE, target=ElementDescriptor(role="textbox", name="Search products"),
                          value=GoalRef(key="q"))
        search = HumanStep(verb=Verb.CLICK, target=ElementDescriptor(role="button", name="Search"))
        capability = command(base, OperationVerb.SEARCH, "Product", params=(make_param("q"),),
                             expected=Expectation(url="*/search"), **await on_the_page(browser, live.gate, base, words, search))
        result = await live.executor.run(capability, {"q": bound("kettle")}, live.context(page=page))
        assert result.verdict is Verdict.PASSED, result.detail
        seen = " ".join(e.observed.text or "" for e in result.evidence if e.observed) + " ".join(
            str(e.verbatim or "") for e in result.evidence)
        assert products(live.world, "kettle")[0]["name"] in seen
    finally:
        await page.close()


async def _add_to_cart(live: Live, browser: Any, *, task: str) -> tuple[Any, str, str]:
    base = live.base("shop")
    sku, product = next((k, p) for k, p in live.world.state["shop"]["products"].items() if p["stock"] > 1)
    page = await browser.open_page(identity=IdentityMode.PERSON_SESSION, gate=live.gate)
    try:
        steps = (HumanStep(verb=Verb.OPEN, value=GoalRef(key="page")),
                 HumanStep(verb=Verb.CLICK, target=ElementDescriptor(role="button", name="Add to cart")))
        capability = command(base, OperationVerb.CREATE, "CartLine", effect=SideEffect.REVERSIBLE,
                             params=(make_param("page"),), identity=IdentityMode.PERSON_SESSION,
                             expected=Expectation(url="*/cart", region_text=("main", product["name"])),
                             **await on_the_page(browser, live.gate, base, *steps))
        result = await live.executor.run(capability, {"page": bound(f"{base}product/{sku}")},
                                         live.context(page=page, task=task))
    finally:
        await page.close()
    return result, sku, capability.id


async def test_a_reversible_write_is_sent_once_and_read_back(live: Live, browser: Any) -> None:
    """EXE-26/87: the gate lets the armed click through, the cart shows it, and a repeat sends nothing."""

    result, sku, _ = await _add_to_cart(live, browser, task="task_1")
    assert result.verdict is Verdict.PASSED, result.detail
    adds = [c for c in live.world.commits if c.action == "shop.cart_add"]
    assert [dict(c.payload) for c in adds] == [{"sku": sku, "qty": 1}]
    again, _, _ = await _add_to_cart(live, browser, task="task_1")
    assert len([c for c in live.world.commits if c.action == "shop.cart_add"]) == 1, again.detail
    assert again.verdict is not Verdict.FAILED or "already" in again.detail


async def test_a_write_the_site_drops_silently_is_never_called_done(server: WorldServer, browser: Any) -> None:
    """EXE-26/111: a 303 to the cart is not success; the read-back finds it empty and nothing is re-sent."""

    async with _live(server, WorldConfig(block_commits=("shop.cart_add",))) as live:
        result, _, _ = await _add_to_cart(live, browser, task="task_2")
        assert result.verdict is not Verdict.PASSED
        assert result.detail.startswith(("NOT COMPLETED", "NOT VERIFIED")), result.detail
        assert [e.state for e in await live.store.effects("task_2")] == [EffectState.UNCONFIRMED]
        again, _, _ = await _add_to_cart(live, browser, task="task_2")
        assert again.verdict is not Verdict.PASSED
        assert len([c for c in live.world.commits if c.action == "shop.cart_add"]) == 1
