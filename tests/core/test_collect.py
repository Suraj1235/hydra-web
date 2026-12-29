"""Intelligent collection, checked against the testbed's server-side state (task 18).

Fixed collections over fixed sites: every value collected must be the one the
World holds (nothing invented), nearly every value the World holds must be
collected, and a second run makes no model call.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from pydantic import SecretStr

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.sites.portal import ACCOUNTS
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.cli.commands import main
from hydra_aci.core import api
from hydra_aci.core.access.signin import SignIns
from hydra_aci.core.collect import collect, to_csv
from hydra_aci.core.collect.fields import coerce
from hydra_aci.core.collect.sources import read
from hydra_aci.core.safety.vault import Vault
from hydra_aci.core.store.sqlite import SqliteStore
from hydra_aci.core.surfaces.callers import pair
from hydra_aci.core.surfaces.compat import CompatTools
from hydra_aci.core.surfaces.gateway import Gateway, Refused
from hydra_aci.core.surfaces.mcp_server import CoreTools


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


def _products(world: World, site: str) -> list[dict[str, Any]]:
    return [{"name": p["name"], "price": p["price"], "stock": p["stock"]}
            for p in world.state[site]["products"].values()]


def _events(world: World) -> list[dict[str, Any]]:
    return [{"title": e["title"], "city": e["city"], "date": e["date"], "price": e["price"],
             "seats_left": e["seatsLeft"]} for e in world.state["events"]["events"].values()]


# site, path, words, what the World holds
COLLECTIONS = [
    ("shop", "/", "products with price and stock", lambda w: _products(w, "shop")),
    ("grocer", "/", "products with price and stock", lambda w: _products(w, "grocer")),
    ("events", "/", "events with title, city, date, price and seats_left", _events),
    ("hotel", "/rooms?checkin=2027-01-18&checkout=2027-01-20", "rooms with name, price and sleeps",
     lambda w: [{"name": r["name"], "price": r["rate"], "sleeps": r["sleeps"]}
                for r in w.state["hotel"]["rooms"].values()]),
    ("rooms", "/", "rooms with name, price and capacity",
     lambda w: [{"name": r["name"], "price": r["rate"], "capacity": r["capacity"]}
                for r in w.state["rooms"]["rooms"].values()]),
    ("docs", "/", "rate limits with plan and requests per minute",
     lambda w: [{"plan": plan.title(), "requests_per_minute": limit}
                for plan, limit in w.state["docs"]["rate_limits"].items()]),
    ("library", "/", "books with title, author and available",
     lambda w: [{"title": b["title"], "author": b["author"], "available": b["available"]}
                for b in w.state["library"]["books"].values()]),
    ("portal", "/bills", "bills with bill, month, amount and status",
     lambda w: [{"bill": b["id"], "month": b["month"], "amount": b["amount"], "status": b["status"]}
                for b in w.state["portal"]["bills"]]),
    ("portal", "/usage", "usage with month and usage",
     lambda w: [{"month": u["month"], "usage": f"{u['gb']} GB"} for u in w.state["portal"]["usage"]]),
]


def _signed_in(world: World, url: str) -> SignIns:
    """The person's own sign-in to the portal, as the password manager would leave it."""

    user, password = ACCOUNTS["portal"]

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any) -> None:
            return None

    try:
        urllib.request.build_opener(Stay).open(f"{url}/login", urlencode(
            {"username": user, "password": password}).encode(), timeout=10)
    except urllib.error.HTTPError as answer:
        cookie = answer.headers["set-cookie"].split(";")[0]
    sessions = SignIns(Vault())
    sessions.keep(url, SecretStr(cookie))
    return sessions


def _open(url: str, store: Path, sessions: SignIns | None = None) -> api.Hydra:
    return api.Hydra(api.scripted_model("unused"), store_path=store, sessions=sessions,
                     allow=api.named_private_destination(url))


def _score(found: list[dict[str, Any]], truth: list[dict[str, Any]]) -> tuple[int, int, int]:
    """``(right values, values collected, values the site holds)``, matching each row once."""

    def pairs(row: dict[str, Any]) -> set[tuple[str, str]]:
        return {(k, str(float(v)) if isinstance(v, (int, float)) else str(v)) for k, v in row.items() if v is not None}

    left = [pairs(row) for row in truth]
    right = 0
    for row in sorted(found, key=lambda r: -len(pairs(r))):
        have = pairs(row)
        best = max(range(len(left)), key=lambda i: len(have & left[i]), default=None)
        if best is not None:
            right += len(have & left.pop(best))
    return right, sum(len(pairs(r)) for r in found), sum(len(pairs(r)) for r in truth)


@pytest.mark.asyncio
@pytest.mark.parametrize(("site", "path", "words", "truth"), COLLECTIONS,
                         ids=[f"{c[0]}{c[1].split('?')[0]}" for c in COLLECTIONS])
async def test_a_fixed_collection_matches_the_world_twice_and_invents_nothing(
        server: WorldServer, tmp_path: Path, site: str, path: str, words: str, truth: Any) -> None:
    world = server.load(WorldConfig(seed=3))
    url = server.bases[site].rstrip("/")
    sessions = _signed_in(world, url) if site == "portal" else None
    async with _open(url, tmp_path / "store.db", sessions) as hydra:
        first = await collect(hydra, words, url + path, interval_s=0)
        second = await collect(hydra, words, url + path, interval_s=0)

    right, collected, held = _score([r["values"] for r in first.rows], truth(world))
    assert first.status == "complete", first.reason
    assert right == collected, "a collected value the World does not hold"
    assert right / held >= 0.98
    assert all(set(r["sources"]) == set(r["read_at"]) == {k for k, v in r["values"].items() if v is not None}
               for r in first.rows)
    assert second.model_calls == 0 and second.status == "complete"
    assert second.changes == {"added": [], "changed": [], "gone": []}
    assert world.commits == []


@pytest.mark.asyncio
async def test_a_rerun_reports_what_changed_and_what_is_gone(server: WorldServer, tmp_path: Path) -> None:
    world = server.load(WorldConfig(seed=3))
    url = server.bases["shop"].rstrip("/")
    async with _open(url, tmp_path / "store.db") as hydra:
        first = await collect(hydra, "products with price and stock", url, interval_s=0)
        products = world.state["shop"]["products"]
        changed, removed = list(products)[:2]
        products[changed]["price"] += 1
        gone = products.pop(removed)["name"]
        second = await collect(hydra, "products with price and stock", url, interval_s=0)

    names = {r["key"]: r["values"]["name"] for r in first.rows}
    assert second.changes is not None and second.status == "complete", second.reason
    assert [names[k] for k in second.changes["changed"]] == [products[changed]["name"]]
    assert [names[k] for k in second.changes["gone"]] == [gone]
    assert second.changes["added"] == []


@pytest.mark.asyncio
async def test_a_cut_list_is_partial_with_the_reason_and_nothing_is_called_gone(
        server: WorldServer, tmp_path: Path) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["events"].rstrip("/")
    async with _open(url, tmp_path / "store.db") as hydra:
        await collect(hydra, "events with title and city", url, interval_s=0)
        cut = await collect(hydra, "events with title and city", url, limit=5, interval_s=0)

    assert cut.status == "partial" and "limit of 5" in cut.reason and len(cut.rows) == 5
    assert cut.changes is not None and cut.changes["gone"] == []
    assert to_csv(cut).splitlines()[0] == "title,city,source,read_at"


@pytest.mark.asyncio
async def test_a_page_behind_a_sign_in_is_reported_not_guessed(server: WorldServer, tmp_path: Path) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["portal"].rstrip("/")
    async with _open(url, tmp_path / "store.db") as hydra:
        found = await collect(hydra, "bills with month and amount", url + "/bills", interval_s=0)

    assert found.status == "partial" and "sign-in" in found.reason and found.rows == []


def test_embedded_data_cut_titles_and_star_classes_are_read_without_a_model() -> None:
    script = ('<html><body><script>var data = [{"text": "A", "author": {"name": "X"}, "tags": ["t"]},'
              ' {"text": "B", "author": {"name": "Y"}, "tags": []}];</script>'
              '<nav><ul><li class="next"><a href="/js/page/2/">Next</a></li></ul></nav></body></html>')
    page = read("https://q.example/js/", script, "text/html")
    embedded = next(s for s in page.sets if s.kind == "embedded")
    assert [(r["text"], r["author.name"]) for r in embedded.records] == [("A", "X"), ("B", "Y")]
    assert page.next == "https://q.example/js/page/2/"

    card = ('<li><article><p class="star-rating Three"></p><h3><a href="/c/{n}/index.html" title="{full}">{cut}</a></h3>'
            '<div><p class="price_color">£5{n}.00</p><p class="availability">In stock</p></div></article></li>')
    html = "<html><body><ol>" + card.format(n=1, full="A Light in the Attic", cut="A Light in the ...") \
        + card.format(n=2, full="Soumission", cut="Soumission") + "</ol></body></html>"
    found = next(s for s in read("https://b.example/", html, "text/html").sets if s.kind == "markup")
    assert [(r["name"], r["price"], r["rating"]) for r in found.records] == [
        ("A Light in the Attic", 51, "3"), ("Soumission", 52, "3")]
    assert found.links[0] == "https://b.example/c/1/index.html"


def test_a_value_the_text_does_not_state_is_left_out() -> None:
    assert coerce("call us", "number") is None
    assert coerce(True, "integer") is None
    assert coerce("In stock (22 available)", "integer") == 22
    assert coerce("Out of stock", "stock") is False


def test_the_command_writes_every_record_with_its_source(server: WorldServer, tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    world = server.load(WorldConfig(seed=3))
    url = server.bases["rooms"]
    monkeypatch.delenv("HYDRA_LLM_BASE_URL", raising=False)
    out = tmp_path / "rooms.csv"

    code = main(["collect", "rooms with name, price and capacity", url, "--out", str(out),
                 "--store", str(tmp_path / "store.db")])

    lines = out.read_text(encoding="utf-8").splitlines()
    assert code == 0 and lines[0] == "name,price,capacity,source,read_at"
    assert len(lines) == 1 + len(world.state["rooms"]["rooms"])
    assert all(url.rstrip("/") in line for line in lines[1:])


@pytest.mark.asyncio
async def test_the_mcp_tool_collects_only_from_a_granted_site(server: WorldServer, tmp_path: Path) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["rooms"]
    store = tmp_path / "store.db"
    async with SqliteStore(store) as opened:
        caller, _ = await pair(opened, "bot", [url])
        grants = [grant for _, grant in await opened.list_callers()]
    gateway = Gateway(api.scripted_model("unused"), store_path=store, grants=grants)
    await gateway.open()
    try:
        tools = CoreTools(gateway)
        found = await tools.call(caller, "hydra_collect", {"what": "rooms with name and price", "target": url})
        with pytest.raises(Refused):
            await tools.call(caller, "hydra_collect", {"what": "events", "target": server.bases["events"]})
    finally:
        await gateway.close()

    assert found.structured_content is not None
    assert (found.structured_content["status"], found.structured_content["count"]) == ("complete", 3)


@pytest.mark.asyncio
async def test_the_old_scrape_diff_and_crawl_tools_use_collection(server: WorldServer, tmp_path: Path) -> None:
    world = server.load(WorldConfig(seed=3))
    url = server.bases["rooms"]
    store = tmp_path / "store.db"
    async with SqliteStore(store) as opened:
        caller, _ = await pair(opened, "bot", [url], store_access=True)
        grants = [grant for _, grant in await opened.list_callers()]
    gateway = Gateway(api.scripted_model("unused"), store_path=store, grants=grants)
    await gateway.open()
    try:
        tools = CompatTools(gateway)
        scraped = await tools.call(caller, "hydra_scrape", {"target": url})
        first = await tools.call(caller, "hydra_diff", {"target": url})
        world.state["rooms"]["rooms"]["alpine"]["rate"] += 2
        diffed = await tools.call(caller, "hydra_diff", {"target": url})
        crawled = (await tools.call(caller, "hydra_crawl", {"target": url, "limit": 3})).structured_content
    finally:
        await gateway.close()

    assert scraped is not None and first is not None and diffed is not None and crawled is not None
    old = json.loads(scraped.content[0].text)  # the old formats, and the page's records typed
    assert len(old["records"]) == 3 and "Alpine" in old["markdown"]
    changes = json.loads(diffed.content[0].text)["record_changes"]
    assert len(changes["changed"]) == 1 and changes["added"] == changes["gone"] == []
    assert crawled["count"] == 3


def test_a_long_text_is_collected_whole() -> None:
    quote = " ".join(["word"] * 300)
    html = "".join(f'<div class="quote"><span class="text">{n} {quote}</span><span class="author">A</span></div>'
                   for n in (1, 2))

    found = read("https://q.example/", f"<html><body>{html}</body></html>", "text/html").sets[0]

    assert [r["text"] for r in found.records] == [f"{n} {quote}" for n in (1, 2)]
