"""The first Hydra's tools over the new core, driven by the MCP SDK's own client (§25.3).

Page tools read small local sites whose requests the tests count; previews and
admissions use the testbed, whose world records every commit.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client, StdioServerParameters

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import WorldConfig
from hydra_aci.core.model.scripted import ScriptedProvider
from hydra_aci.core.schema import site_key
from hydra_aci.core.store.sqlite import SqliteStore
from hydra_aci.core.surfaces.approval_page import PagePerson
from hydra_aci.core.surfaces.callers import caller_for, register_local
from hydra_aci.core.surfaces.compat import CompatTools
from hydra_aci.core.surfaces.gateway import Gateway
from hydra_aci.core.surfaces.mcp_server import build_server

ROOT = Path(__file__).parents[2]
PROSE = "Our cellar holds Merlot and Chasselas, tasted every month by the whole team of the house. Prices include tax."


class Site:
    """A local site: ``pages[path]`` is HTML, or ``(status, headers, body)``; every GET is counted."""

    def __init__(self) -> None:
        self.pages: dict[str, Any] = {}
        self.hits: list[str] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                site.hits.append(self.path)
                page = site.pages.get(self.path, (404, {}, "Nothing here."))
                status, headers, body = page if isinstance(page, tuple) else (200, {}, page)
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", headers.get("Content-Type", "text/html; charset=utf-8"))
                self.send_header("Content-Length", str(len(data)))
                for name, value in headers.items():
                    if name != "Content-Type":
                        self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.host = f"127.0.0.1:{self.server.server_address[1]}"
        self.url = f"http://{self.host}"
        threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True).start()


@pytest.fixture
def sites() -> Iterator[Callable[[], Site]]:
    made: list[Site] = []

    def make() -> Site:
        made.append(Site())
        return made[-1]

    yield make
    for site in made:
        site.server.shutdown()
        site.server.server_close()


@pytest.fixture(scope="module")
def world_server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def cellar(site: Site, partner: Site) -> None:
    """Pages with a table, navigation, a disallowed part, a sitemap, a sign-in page and a redirect elsewhere."""

    links = " ".join(f'<a href="{href}">{href}</a>' for href in (
        "/wines", "/private/stock", "/logo.png", "https://elsewhere.example/", "/away", "/login"))
    site.pages.update({
        "/": f'<!doctype html><html lang="en"><head><title>Cellar notes</title>'
             f'<meta name="description" content="Wines we keep"></head><body><nav><a href="/about">About</a></nav>'
             f'<main><h1>Cellar notes</h1><p>{PROSE}</p><table><tr><th>Wine</th><th>Price</th></tr>'
             f'<tr><td>Merlot</td><td>CHF 18</td></tr><tr><td>Pinot Noir</td><td>CHF 21</td></tr></table>{links}</main>'
             f'<footer>Footer words.</footer></body></html>',
        "/wines": f"<h1>Wines</h1><p>{PROSE}</p>",
        "/about": f"<h1>About</h1><p>{PROSE}</p>",
        "/seasonal": f"<h1>Seasonal</h1><p>{PROSE}</p>",
        "/private/stock": f"<h1>Stock</h1><p>{PROSE}</p>",
        "/login": '<title>Sign in</title><form method="post"><input name="user"><input type="password" name="p">'
                  "<button>Sign in</button></form>",
        "/away": (302, {"Location": partner.url + "/offer"}, ""),
        "/robots.txt": (200, {"Content-Type": "text/plain"},
                        f"User-agent: *\nDisallow: /private\nSitemap: {site.url}/sitemap.xml\n"),
        "/sitemap.xml": (200, {"Content-Type": "application/xml"},
                         f"<urlset><url><loc>{site.url}/seasonal</loc></url></urlset>"),
    })
    partner.pages["/offer"] = "<h1>Partner offer</h1>"


@asynccontextmanager
async def compat(tmp_path: Path, urls: list[str], monkeypatch: pytest.MonkeyPatch, *, writes: bool = False,
                 store_access: bool = False, plan: str = 'done answer="x"', pages: list[str] | None = None,
                 **options: Any) -> AsyncIterator[Client]:
    """The compatibility server in process, the SDK client on it, and the old archive in ``tmp_path``."""

    monkeypatch.setenv("HYDRA_ARCHIVE_DB", str(tmp_path / "archive.db"))
    store = tmp_path / "s.db"
    async with SqliteStore(store) as records:
        caller = await register_local(records, "Old agent", urls, writes=writes, store_access=store_access)
    grant = caller_for("Old agent", "x", urls, writes=writes, store_access=store_access)[1]

    def deliver(page: str, summary: str) -> str:
        (pages if pages is not None else []).append(page)
        return "in the test"

    gateway = Gateway(ScriptedProvider(lambda prompt: plan), store_path=store, grants=[grant],
                      person=PagePerson(deliver), allow_private=options.pop("allow_private", ()))
    await gateway.open()

    async def who(ctx: Any) -> Any:
        return caller

    try:
        async with Client(build_server(CompatTools(gateway, **options), who)) as client:
            yield client
    finally:
        await gateway.close()


async def call(client: Client, tool: str, /, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert result.structured_content is not None
    return result.structured_content


async def press(page: str, decision: str) -> None:
    """The person, in their own browser."""

    async with httpx.AsyncClient(trust_env=False) as browser:
        assert (await browser.post(page, data={"decision": decision})).status_code == 200


@pytest.mark.asyncio
async def test_scrape_reads_a_granted_page_under_hydras_own_identity(
        sites: Callable[[], Site], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site, partner = sites(), sites()
    cellar(site, partner)
    async with compat(tmp_path, [site.url], monkeypatch) as client:
        result = await call(client, "hydra_scrape", target=site.url + "/",
                            formats=["markdown", "prose", "links", "metadata", "html", "tables", "csv"])
        signed_in = await call(client, "hydra_scrape", target=site.url, authenticated=True)
        away = await call(client, "hydra_scrape", target=site.url + "/away")
        other = await call(client, "hydra_scrape", target=partner.url + "/offer")
        walled = await call(client, "hydra_scrape", target=site.url + "/login")

    assert (result["url"], result["cache_hit"], result["browser_launched"]) == (site.url + "/", False, False)
    assert "Cellar notes" in result["markdown"] and "About" in result["markdown"]
    assert PROSE in result["prose"] and "About" not in result["prose"] and "Footer" not in result["prose"]
    assert site.url + "/wines" in result["links"] and result["metadata"]["title"] == "Cellar notes"
    assert result["tables"][0]["columns"] == ["Wine", "Price"] and result["csv"][0].startswith("Wine,Price")
    assert result["provenance"]["source_url"] == site.url + "/" and result["html"].startswith("<!doctype html>")
    assert result["run_status"] == "verified" and result["evidence"] and result["cost"]["model_calls"] == 0
    assert (signed_in["status"], signed_in["code"]) == ("refused", "not_served")
    assert away["code"] == "refused_url" and partner.hits == []  # a redirect never leaves the grant's network
    assert (other["status"], other["code"]) == ("refused", "not_granted")
    assert walled["code"] == "blocked" and "does not work around it" in walled["message"]


@pytest.mark.asyncio
async def test_crawl_collects_the_sites_records_and_map_lists_pages_by_the_sites_rules(
        sites: Callable[[], Site], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``hydra_crawl`` is intelligent collection: it reads only what holds the records."""

    site, partner = sites(), sites()
    cellar(site, partner)
    async with compat(tmp_path, [site.url], monkeypatch) as client:
        crawled = await client.call_tool("hydra_crawl", {"target": site.url})
        walked = list(site.hits)
        mapped = await client.call_tool("hydra_map", {"target": site.url})

    report = crawled.structured_content
    assert report is not None and report["status"] == "complete" and report["model_calls"] == 0
    assert [r["values"]["wine"] for r in report["rows"]] == ["Merlot", "Pinot Noir"]
    assert [r["values"]["price"] for r in report["rows"]] == [18, 21]
    assert all(r["sources"]["price"] == site.url and r["read_at"]["price"] for r in report["rows"])
    assert walked == ["/robots.txt", "/"] and partner.hits == []  # the list was on the first page
    assert mapped.structured_content
    urls = json.loads(mapped.content[0].text)  # type: ignore[union-attr]
    assert urls[0] == site.url + "/seasonal" and site.url + "/wines" in urls
    assert not any("elsewhere" in u or u.endswith(".png") for u in urls)
    assert "/private/stock" not in site.hits


@pytest.mark.asyncio
async def test_archive_tools_need_store_access_and_report_what_changed(
        sites: Callable[[], Site], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site, partner = sites(), sites()
    cellar(site, partner)
    wines, about = site.url + "/wines", site.url + "/about"
    async with compat(tmp_path / "without", [site.url], monkeypatch) as client:
        for tool in ("hydra_diff", "hydra_archive_page", "hydra_watch_pages"):
            refused = await call(client, tool, target=wines, targets=[wines])
            assert (refused["status"], refused["code"]) == ("refused", "not_granted"), tool
        compared = await call(client, "hydra_compare_pages", target=wines, other=about)
        assert compared["compared"] and not compared["identical"] and "+# About" in compared["diff"]

    async with compat(tmp_path / "with", [site.url], monkeypatch, store_access=True) as client:
        first = await call(client, "hydra_diff", target=wines)
        same = await call(client, "hydra_diff", target=wines)
        site.pages["/wines"] = f"<h1>Wines</h1><p>{PROSE} The Merlot is sold out.</p>"
        changed = await call(client, "hydra_diff", target=wines)
        watched = await call(client, "hydra_watch_pages", targets=[wines, about, partner.url + "/offer"])
        archived = await call(client, "hydra_archive_page", target=about, pinned=True)
        history = await call(client, "hydra_changelog", target=wines)

    assert first["change_class"] == "first_capture" and (same["changed"], same["diff"]) == (False, "")
    assert changed["changed"] and "sold out" in changed["diff"] and changed["old_hash"] == same["new_hash"]
    assert [r["ok"] for r in watched["results"]] == [True, True, False]
    assert watched["failed"] == [partner.url + "/offer"] and watched["changed"] == []
    assert archived["pinned"] == 1 and archived["url"] == about
    assert history["versions"] == 2 and partner.hits == []  # the archive the old changelog reads holds the diffs


@pytest.mark.asyncio
async def test_wayback_reads_a_public_page_of_a_granted_site_with_its_capture_date(
        sites: Callable[[], Site], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive, partner = sites(), sites()
    page = "https://cellar.example/list"
    for stamp, asked, price in (("20200105120000", "2020", 18), ("20210301080000", "2021", 21)):
        archive.pages[f"/web/{asked}id_/{page}"] = (302, {"Location": f"/web/{stamp}id_/{page}"}, "")
        archive.pages[f"/web/{stamp}id_/{page}"] = (200, {"Memento-Datetime": "Sun, 05 Jan 2020 12:00:00 GMT"}
                                                     if asked == "2020" else {}, f"<h1>List</h1><p>Merlot {price}</p>")
    urls = [page, partner.url, "http://10.1.2.3/"]
    options = {"archive": (archive.url + "/wayback/available", archive.url + "/web"),
               "allow_private": [archive.host]}
    async with compat(tmp_path, urls, monkeypatch, **options) as client:
        one = await call(client, "hydra_wayback", target=page, timestamp="2020")
        both = await call(client, "hydra_wayback", target=page, timestamp="2020", second_timestamp="2021")
        missing = await call(client, "hydra_wayback", target=page, timestamp="1999")
        private = await call(client, "hydra_wayback", target=partner.url + "/x", timestamp="2020")
        lan = await call(client, "hydra_wayback", target="http://10.1.2.3/", timestamp="2020")
        ungranted = await call(client, "hydra_wayback", target="https://other.example/", timestamp="2020")

    assert one["available"] and one["snapshot_timestamp"] == "20200105120000" and "Merlot 18" in one["markdown"]
    assert one["captured_at"] == "2020-01-05T12:00:00+00:00" and one["run_status"] == "partial"
    assert "captured on 2020-01-05" in one["causes"][0]["detail"]
    assert both["compared"] and "+Merlot 21" in both["diff"] and both["second"]["captured_at"].startswith("2021-03-01")
    assert not missing["available"]
    assert private["code"] == lan["code"] == "not_served" and ungranted["code"] == "not_granted"
    assert not any("127.0.0.1" in hit or "10.1.2.3" in hit for hit in archive.hits)  # no private URL was sent


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_a_preview_shows_the_person_the_card_and_never_the_caller(
        world_server: WorldServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str) -> None:
    world, url = world_server.load(WorldConfig(seed=1)), world_server.bases["events"]
    plan = json.loads((ROOT / "benchmarks/adapters/plans/writes.json").read_text(encoding="utf-8"))["pub-graphql-book"]
    goal = (f"Use TicketHall ({url}, GraphQL at {url}graphql) to buy 3 tickets for the cheapest jazz evening in "
            "Zurich in February 2027 that has enough seats, for Nora Keller, nora.keller@example.test.")
    shown: list[str] = []
    async with compat(tmp_path, [url], monkeypatch, writes=True, plan=plan, pages=shown) as client:
        nothing = await call(client, "hydra_open_preview")
        waiting = await call(client, "hydra_run", goal=goal, target=url)
        opened = await call(client, "hydra_open_preview", ttl_seconds=600)
        status = await call(client, "hydra_preview_status", lease_id=opened["lease_id"])
        elsewhere = await call(client, "hydra_preview_status", lease_id=opened["lease_id"], session="other")
        assert world.commits == []
        await press(shown[-1], decision)
        answered = await call(client, "hydra_preview_status", lease_id=opened["lease_id"])
        done = await call(client, "hydra_approve", session="default", approve=True)
        closed = await call(client, "hydra_close_preview", lease_id=opened["lease_id"])

    assert nothing["code"] == "no_pause" and elsewhere["code"] == "unknown_lease"
    assert (opened["state"], status["state"], answered["state"], closed["state"]) == (
        "open", "open", "completed", "cancelled")
    assert opened["resume_id"] == waiting["resume_id"] and len(set(shown)) == 1  # the same page, shown to the person
    everything = json.dumps([waiting, opened, status, answered, closed])
    assert "/approve/" not in everything
    assert [c.action for c in world.commits] == (["events.book"] if decision == "approve" else [])
    assert (done["status"] == "completed") is (decision == "approve"), done


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_importing_an_mcp_server_waits_for_the_persons_admission(
        world_server: WorldServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str) -> None:
    world, url = world_server.load(WorldConfig(seed=1)), world_server.bases["rooms"]
    shown: list[str] = []
    async with compat(tmp_path, [url], monkeypatch, writes=True, pages=shown) as client:
        waiting = await call(client, "hydra_import_mcp", app=url + "mcp")
        early = await call(client, "hydra_approve", session="default", resume_id=waiting["resume_id"], approve=True)
        before = await call(client, "hydra_import_mcp")
        await press(shown[-1], decision)
        done = await call(client, "hydra_approve", session="default", approve=True)
        after = await call(client, "hydra_import_mcp")
        booked: dict[str, Any] = {}
        if decision == "approve":
            tool = next(c["tool"] for c in done["capabilities"] if c["name"] == "book_room")
            booked = await call(client, "hydra_call_tool", tool_name=tool, arguments={
                "room_id": "studio", "date": "2027-02-02", "start": 10, "hours": 2, "name": "Nora Keller",
                "email": "nora.keller@example.test"})

    assert (waiting["status"], waiting["kind"]) == ("pending_human", "admission"), waiting
    assert "Asked by Old agent, not by you" in waiting["pending_action"]["summary"]
    assert early["approval"] == "waiting_for_person" and before["capabilities"] == []
    names = {c["name"] for c in after["capabilities"]}
    if decision == "approve":
        assert done["status"] == "completed" and {"book_room", "list_rooms"} <= names
        assert booked["status"] == "pending_human", booked  # a write from the admitted server still waits
    else:
        assert done["status"] != "completed" and names == set()
    assert world.commits == []


@pytest.mark.asyncio
async def test_an_old_client_over_stdio_reads_a_page(sites: Callable[[], Site], tmp_path: Path) -> None:
    """``hydra mcp --compat`` as an old caller starts it: a subprocess on stdio."""

    site, partner = sites(), sites()
    cellar(site, partner)
    command = StdioServerParameters(
        command=sys.executable, cwd=str(ROOT),
        args=["-m", "hydra_aci", "mcp", "--compat", "--site", site.url, "--store", str(tmp_path / "s.db"),
              "--scripted-plan", str(ROOT / "benchmarks/adapters/plans/writes.json")],
        env={"PYTHONPATH": str(ROOT), "XDG_DATA_HOME": str(tmp_path / "data"),
             "HYDRA_ARCHIVE_DB": str(tmp_path / "archive.db"), "HYDRA_APPROVAL_BROWSER": "0",
             "PATH": "/usr/bin:/bin"})

    async with Client(command, read_timeout_seconds=90) as client:
        tools = {t.name for t in (await client.list_tools(cache_mode="bypass")).tools}
        page = await call(client, "hydra_scrape", target=site.url + "/wines")
        refused = await call(client, "hydra_auth_connect", domain=site_key(site.url))

    assert len(tools) == 29 and {"hydra_scrape", "hydra_wayback", "hydra_open_preview", "hydra_import_mcp"} <= tools
    assert page["run_status"] == "verified" and "Wines" in page["markdown"]
    assert refused["code"] == "not_served" and site.hits == ["/wines"]
