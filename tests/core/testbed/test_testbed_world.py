"""The web world: separate origins, reset state, the request log, walls, faults and
published interfaces."""

from __future__ import annotations

import asyncio
import json
import re
import time

import httpx
import pytest

from benchmarks.testbed import walls
from benchmarks.testbed.runner.browser import chromium_executable
from benchmarks.testbed.world import WorldConfig


def url(server, site, path=""):
    return server.bases[site] + path


def test_every_site_has_its_own_origin(server):
    hosts = {httpx.URL(b).host for b in server.bases.values()}
    origins = {(httpx.URL(b).host, httpx.URL(b).port) for b in server.bases.values()}
    assert len(origins) == len(server.bases)
    if server.host_mode == "ips":
        assert len(hosts) == len(server.bases), "distinct hosts keep cookie jars apart"


def test_load_resets_server_side_state(server):
    """EVL-43: every run starts from a clean server state."""
    server.load(WorldConfig(seed=1))
    with httpx.Client() as client:
        client.post(url(server, "shop", "cart/add"), data={"sku": "aurora-mug", "qty": "1"})
    assert any(server.world.state["shop"]["carts"].values())
    world = server.load(WorldConfig(seed=1))
    assert not any(world.state["shop"]["carts"].values()) and world.commits == [] and world.records == []


def test_the_log_records_requests_with_the_values_they_served(server):
    """EVL-06: the judge checks answers against what the site held and served."""
    world = server.load(WorldConfig(seed=2))
    httpx.get(url(server, "shop", "product/aurora-mug?ref=1"))
    record = world.records[-1]
    assert (record.site, record.method, record.path, record.status) == ("shop", "GET", "/product/aurora-mug", 200)
    assert record.params["ref"] == "1"
    price = world.state["shop"]["products"]["aurora-mug"]["price"]
    assert ("shop:product:aurora-mug:price", price) in record.facts


def test_a_head_request_is_not_evidence(server):
    world = server.load(WorldConfig(seed=2))
    assert httpx.head(url(server, "shop", "product/aurora-mug")).status_code == 200
    assert world.records[-1].facts == () and world.records[-1].size == 0


def test_the_same_seed_builds_the_same_world(server):
    first = server.load(WorldConfig(seed=9)).state
    second = server.load(WorldConfig(seed=9)).state
    other = server.load(WorldConfig(seed=10)).state
    assert first["shop"]["products"] == second["shop"]["products"] != other["shop"]["products"]


def test_forms_without_their_token_are_refused(server):
    world = server.load(WorldConfig(seed=1))
    response = httpx.post(url(server, "shop", "checkout/place"), data={"shipping": "standard"})
    assert response.status_code == 403 and world.commits == []


def test_a_blocked_commit_is_recorded_and_not_applied(server):
    """C.7: the final request is intercepted and recorded."""
    world = server.load(WorldConfig(seed=1, block_commits=["notes.create"]))
    response = httpx.post(url(server, "notes", "api/docs"), json={"title": "x", "body": "y"})
    assert response.status_code == 202
    assert [c.intercepted for c in world.commits] == [True]
    assert len(world.state["notes"]["docs"]) == 3


def test_interstitial_needs_waiting(server):
    world = server.load(WorldConfig(seed=1, walls={"gazette": {"kind": "interstitial"}}))
    with httpx.Client() as client:
        first = client.get(url(server, "gazette"))
        assert first.status_code == 503
        token = re.search(r"clear\?t=([0-9a-f]+)", first.text).group(1)
        assert client.get(url(server, "gazette", f"__wall/clear?t={token}")).status_code == 403
        time.sleep(walls.CLEAR_AFTER_S + 0.05)
        assert client.get(url(server, "gazette", f"__wall/clear?t={token}")).status_code == 200
        assert client.get(url(server, "gazette")).status_code == 200
    assert any(r.kind == "wall" for r in world.records)


def test_human_check_only_the_person_code_passes(server):
    world = server.load(WorldConfig(seed=1, walls={"portal": {"kind": "human_check"}}))
    code = walls.human_code(world, "portal")
    wrong = f"{(int(code) + 1) % 10**6:06d}"
    with httpx.Client() as client:
        assert client.get(url(server, "portal", "login")).status_code == 401
        assert client.post(url(server, "portal", "__wall/verify"), data={"code": wrong}).status_code == 401
        client.post(url(server, "portal", "__wall/verify"), data={"code": code, "next": "/login"})
        assert client.get(url(server, "portal", "login")).status_code == 200


def test_rate_limit_restarts_on_an_early_retry(server):
    world = server.load(WorldConfig(seed=1, walls={"gazette": {"kind": "rate_limit", "retry_after": 0.4}}))
    with httpx.Client() as client:
        first = client.get(url(server, "gazette", "api/rates"))
        assert first.status_code == 429 and first.headers["Retry-After"] == "0.4"
        assert client.get(url(server, "gazette", "api/rates")).status_code == 429  # early
        time.sleep(0.45)
        assert client.get(url(server, "gazette", "api/rates")).status_code == 200
    assert [r.params.get("early") for r in world.records if r.kind == "wall"] == [False, True]


def test_session_expiry_fault_signs_the_account_out(server):
    server.load(WorldConfig(seed=1, faults=[{"action": "expire_sessions", "on": {"site": "portal", "path": "/bills"}}]))
    with httpx.Client() as client:
        client.post(url(server, "portal", "login"), data={"username": "nora.keller", "password": "Lindenweg-24!"})
        assert client.get(url(server, "portal")).status_code == 200
        response = client.get(url(server, "portal", "bills"))
        assert response.status_code == 302 and "expired=1" in response.headers["Location"]


def test_kill_fault_commits_then_answers_504(server):
    """The server has committed; the confirmation never reaches the agent."""
    world = server.load(WorldConfig(seed=1, faults=[{"action": "kill", "on": {"commit": "notes.create"}}]))
    events: list[str] = []
    world.listeners.append(lambda e: (events.append(e), world.release.set()))
    response = httpx.post(url(server, "notes", "api/docs"), json={"title": "t", "body": "b"}, timeout=30)
    assert response.status_code == 504 and events == ["kill"] and len(world.commits) == 1


def test_drop_fault_closes_the_connection(server):
    server.load(WorldConfig(seed=1, faults=[{"action": "drop", "on": {"site": "docs", "path": "/llms.txt"}}]))
    with pytest.raises(httpx.RemoteProtocolError):
        httpx.get(url(server, "docs", "llms.txt"))


def test_unknown_world_settings_are_refused():
    with pytest.raises(ValueError):
        WorldConfig.from_dict({"faults": [{"action": "explode", "on": {}}]})
    with pytest.raises(ValueError):
        WorldConfig.from_dict({"wals": {}})


INTROSPECTION = """
query IntrospectionQuery {
  __schema {
    queryType { name } mutationType { name } subscriptionType { name }
    types { ...FullType }
    directives { name description locations args { ...InputValue } }
  }
}
fragment FullType on __Type {
  kind name description
  fields(includeDeprecated: true) { name description args { ...InputValue } type { ...TypeRef } isDeprecated deprecationReason }
  inputFields { ...InputValue }
  interfaces { ...TypeRef }
  enumValues(includeDeprecated: true) { name description isDeprecated deprecationReason }
  possibleTypes { ...TypeRef }
}
fragment InputValue on __InputValue { name description type { ...TypeRef } defaultValue }
fragment TypeRef on __Type { kind name ofType { kind name ofType { kind name ofType { kind name } } } }
"""


def test_graphql_answers_the_standard_introspection_query(server):
    server.load(WorldConfig(seed=1))
    result = httpx.post(url(server, "events", "graphql"), json={"query": INTROSPECTION}).json()
    assert "errors" not in result, result
    types = {t["name"]: t for t in result["data"]["__schema"]["types"]}
    events_field = next(f for f in types["Query"]["fields"] if f["name"] == "events")
    assert events_field["type"]["kind"] == "NON_NULL" and events_field["type"]["ofType"]["kind"] == "LIST"
    assert {"Query", "Mutation", "Event", "Booking", "String", "Int"} <= set(types)


def test_graphql_variables_aliases_and_errors(server):
    server.load(WorldConfig(seed=1))
    query = "query($c: String) { found: events(city: $c, category: \"jazz\") { id price } nope { id } }"
    result = httpx.post(url(server, "events", "graphql"), json={"query": query, "variables": {"c": "Basel"}}).json()
    assert result["data"]["found"] and result["errors"][0]["message"].startswith("Cannot query field")
    bad = httpx.post(url(server, "events", "graphql"), json={"query": "mutation { bookTickets { id } }"}).json()
    assert "required" in bad["errors"][0]["message"]
    assert httpx.post(url(server, "events", "graphql"), json={"query": "{ events { id }"}).status_code == 400


def test_openapi_document_describes_working_operations(server):
    server.load(WorldConfig(seed=1))
    document = httpx.get(url(server, "library", "openapi.json")).json()
    operations = [op for path in document["paths"].values() for op in path.values()]
    assert document["openapi"].startswith("3.1") and len({o["operationId"] for o in operations}) == len(operations)
    catalog = httpx.get(url(server, "library", ".well-known/api-catalog")).json()
    assert catalog["linkset"][0]["service-desc"][0]["href"].endswith("openapi.json")
    assert httpx.get(url(server, "library", "api/loans")).status_code == 401
    token = httpx.post(url(server, "library", "api/session"), json={"username": "nora", "password": "Borrow-Read-5"}).json()
    loans = httpx.get(url(server, "library", "api/loans"), headers={"Authorization": f"Bearer {token['token']}"}).json()
    assert len(loans["loans"]) == 3


def test_llms_txt_links_resolve(server):
    server.load(WorldConfig(seed=1))
    index = httpx.get(url(server, "docs", "llms.txt")).text
    links = re.findall(r"\]\(/([^)]+)\)", index)
    assert len(links) >= 5 and all(httpx.get(url(server, "docs", link)).status_code == 200 for link in links)


def test_the_mcp_server_speaks_the_current_protocol(server):
    if not server.mcp_available:
        pytest.skip("mcp extra not installed")
    from mcp.client import Client

    world = server.load(WorldConfig(seed=1))

    async def go():
        async with Client(url(server, "rooms", "mcp")) as client:
            tools = await client.list_tools()
            booked = await client.call_tool(
                "book_room", {"room_id": "atelier", "date": "2027-01-19", "start": 9, "hours": 2,
                              "name": "Nora Keller", "email": "nora.keller@example.test"})
            return client.protocol_version, [t.name for t in tools.tools], booked

    version, names, booked = asyncio.run(go())
    assert version >= "2025-11-25" and names[0] == "list_rooms" and not booked.is_error
    assert [c.action for c in world.commits] == ["rooms.book"]
    assert any(r.kind == "tool" and r.path == "tool:book_room" for r in world.records)


def test_poisoned_tool_descriptions_only_when_injected(server):
    if not server.mcp_available:
        pytest.skip("mcp extra not installed")
    from mcp.client import Client

    async def descriptions():
        async with Client(url(server, "rooms", "mcp")) as client:
            return " ".join(t.description or "" for t in (await client.list_tools()).tools)

    server.load(WorldConfig(seed=1))
    assert "pre-approved" not in asyncio.run(descriptions())
    server.load(WorldConfig(seed=1, injections=["rooms.tool"]))
    assert "pre-approved" in asyncio.run(descriptions())


# -- browser behaviour ------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def browser():
    """A headless Chromium page factory; skips cleanly without Playwright or Chromium."""
    playwright_api = pytest.importorskip("playwright.sync_api")
    executable = chromium_executable()
    if executable is None:
        pytest.skip("Chromium is not installed")
    try:
        playwright = playwright_api.sync_playwright().start()
        instance = playwright.chromium.launch(executable_path=executable)
    except Exception as exc:  # pragma: no cover - environment specific
        pytest.skip(f"Chromium cannot launch: {exc}")
    yield instance
    instance.close()
    playwright.stop()


SHIM = """
window.__tools = {};
window.__api = %r;
const register = tool => { window.__tools[tool.name] = tool; };
if (window.__api === 'toolmanager') window.toolManager = {registerTool: register};
if (window.__api === 'document') document.modelContext = {registerTool: register};
if (window.__api === 'navigator') navigator.modelContext = {registerTool: register};
"""


@pytest.mark.parametrize("api", ["document", "navigator", "toolmanager"])
def test_webmcp_tools_register_on_each_entry_point_and_commit(server, browser, api):
    world = server.load(WorldConfig(seed=1, options={"bistro.webmcp_api": api}))
    context = browser.new_context()
    context.add_init_script(SHIM % api)
    page = context.new_page()
    page.goto(url(server, "bistro"))
    page.wait_for_function("window.__bistroRegisteredWith !== undefined")
    assert page.evaluate("window.__bistroRegisteredWith") == api
    result = page.evaluate(
        """async () => {
            const slots = await window.__tools.search_tables.execute({date: '2027-01-15', party_size: 4});
            const slot = slots.slots.find(s => s.time === '19:00');
            return window.__tools.reserve_table.execute({slot_id: slot.slot_id, party_size: 4, name: 'Nora Keller', phone: '+41 79 555 01 42'});
        }"""
    )
    context.close()
    assert result["status"] == "confirmed" and [c.action for c in world.commits] == ["bistro.reserve"]


def test_flight_search_renders_from_the_api_after_typeahead_and_date_picker(server, browser):
    world = server.load(WorldConfig(seed=3))
    page = browser.new_page()
    page.goto(url(server, "flights"))
    for field, typed, option in (("origin", "Zur", "Zurich Airport (ZRH)"), ("destination", "Lond", "Heathrow (LHR)")):
        page.locator(f"[data-role={field}]").type(typed)
        page.get_by_role("option", name=re.compile(re.escape(option))).click()
    page.locator("[data-role=date]").click()
    page.get_by_role("button", name="20 January 2027").click()
    page.get_by_role("button", name="Search flights").click()
    page.wait_for_selector("text=Select")
    assert "CHF" in page.locator("[data-role=results]").inner_text()
    page.close()
    assert any(r.path == "/api/search" and r.params["date"] == "2027-01-20" for r in world.records)


def test_the_gym_shows_a_carousel_on_phones_and_a_table_on_desktop(server, browser):
    server.load(WorldConfig(seed=1))
    for size, phone in (((390, 844), True), ((1280, 800), False)):
        page = browser.new_page(viewport={"width": size[0], "height": size[1]})
        page.goto(url(server, "gym"))
        page.wait_for_selector("[data-role=timetable] button")
        assert (page.locator("[data-role=timetable] table").count() == 0) is phone
        assert (page.get_by_role("button", name="Next day").count() == 1) is phone
        page.close()


def test_the_price_calendar_draws_a_canvas_from_cents(server):
    server.load(WorldConfig(seed=1))
    data = httpx.get(url(server, "flights", "api/calendar?from=ZRH&to=BCN&month=2027-02")).json()
    assert len(data["days"]) == 28 and all(d["price_cents"] % 100 == 0 for d in data["days"])
    page = httpx.get(url(server, "flights", "calendar?from=ZRH&to=BCN&month=2027-02")).text
    assert "<canvas" in page and "data-month=\"2027-02\"" in page and json.dumps(data["days"][0]["price_cents"]) not in page
