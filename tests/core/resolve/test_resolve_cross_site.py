"""One goal that names two sites: both explored, commands told apart, a row chosen across them (§13.8).

The two shops are small fixtures with a headed table each, so no published interface and no browser is needed.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from hydra_aci.core import api
from hydra_aci.core.net.addresses import AllowList
from hydra_aci.core.resolve.htmlpage import extract, has_headed_table
from hydra_aci.core.schema import IdentityMode, RunStatus
from hydra_aci.core.surfaces.answer import typed_answer
from resolve_support import fixture_site, reply

HEAD = "<!doctype html><html lang=en><head><title>Shop</title></head><body>"


def _page(body: str) -> Any:
    nav = '<nav><a href="/">Home</a> <a href="/prices">Prices</a> <a href="/delivery">Delivery</a></nav>'
    return reply(f"{HEAD}{nav}<main>{body}</main></body></html>", content_type="text/html; charset=utf-8")


def _prices(rows: Mapping[str, str]) -> Any:
    cells = "".join(f"<tr><td>{name}</td><td>CHF {price}</td></tr>" for name, price in rows.items())
    return _page(f"<h1>Prices</h1><table><tr><th>Name</th><th>Price</th></tr>{cells}</table>")


def _routes(rows: Mapping[str, str]) -> dict[str, Any]:
    return {"/": _page("<h1>Welcome</h1>"), "/prices": _prices(rows),
            "/delivery": _page("<h1>Delivery</h1><p>Orders placed before noon on a weekday arrive the next "
                               "working day anywhere in the country.</p>")}


@pytest.fixture
def shops() -> Iterator[tuple[str, str]]:
    with fixture_site(_routes({"Steel kettle": "39.00", "Teapot": "25.00"})) as alpine, \
            fixture_site(_routes({"Steel kettle": "34.50", "Mug": "9.00"})) as birch:
        yield alpine, birch


async def run(goal: str, plan: str, start: str, store: Path) -> Any:
    async with api.Hydra(api.scripted_model(plan), store_path=store, allow=AllowList.of("127.0.0.0/8")) as core:
        core.egress.limiter = None  # one request a second would only slow a local fixture
        core.egress._interval = {mode: 0.0 for mode in IdentityMode}
        return await core.run(goal, start)


@pytest.mark.asyncio
async def test_the_cheaper_of_two_shops_is_named(shops: tuple[str, str], tmp_path: Path) -> None:
    alpine, birch = shops
    goal = f"Which sells the steel kettle cheaper, Alpine Goods ({alpine}/) or Birch Market ({birch}/)?"
    plan = ('r1 = call list_prices_alpine_goods()\nr2 = call list_prices_birch_market()\n'
            'r3 = observe r1, r2 : Product "the cheapest steel kettle"\ndone answer="shop={r3.site} price={r3.price}"')

    result = await run(goal, plan, alpine, tmp_path / "store.db")

    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.answer is not None and result.answer.text == "shop=Birch Market price=34.5"
    schema = {"properties": {"shop": {"type": "string"}, "price_chf": {"type": "number"}}}
    assert typed_answer(result.answer.values, schema, result.answer.text) == {"shop": "Birch Market",
                                                                             "price_chf": 34.5}


@pytest.mark.asyncio
async def test_a_total_adds_the_lists_of_both_sites(shops: tuple[str, str], tmp_path: Path) -> None:
    alpine, birch = shops
    goal = f"Add all prices at Alpine Goods ({alpine}/) and Birch Market ({birch}/) together."
    plan = ('r1 = call list_prices_alpine_goods()\nr2 = call list_prices_birch_market()\n'
            'r3 = observe r1, r2 : total "all prices"\ndone answer="total={r3}"')

    result = await run(goal, plan, alpine, tmp_path / "store.db")

    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.answer is not None and result.answer.text == "total=107.5"


def test_a_table_with_a_header_is_a_list_even_with_one_row() -> None:
    page = ("<main><table><tr><th>Reference</th><th>Status</th></tr>"
            "<tr><td>SH-1</td><td>confirmed</td></tr></table></main>")

    assert has_headed_table(page)
    assert extract(page, "https://x.test/trips", {"kind": "list"})["items"] == [{"reference": "SH-1",
                                                                                "status": "confirmed"}]


def test_a_page_of_prose_is_read_as_text() -> None:
    page = "<main><h1>Policy</h1><p>Cancellation is free until 1 March 2027.</p></main>"

    assert extract(page, "https://x.test/policy", {"kind": "text"}) == {
        "text": "Policy Cancellation is free until 1 March 2027."}
