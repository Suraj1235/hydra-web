"""The one re-read pass at return (§15.8 rules 5-8)."""

from __future__ import annotations

from typing import Any

import pytest

from execute_support import BASE, arg, harness, read_capability, respond
from hydra_aci.core.ports import FetchRequest, FetchResponse
from hydra_aci.core.schema import FreshnessStatus, TimedValue

pytestmark = pytest.mark.asyncio


async def searched(h: Any, price: int = 10, etag: str | None = None) -> Any:
    headers = {"etag": etag} if etag else {}
    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = respond(
        {"products": [{"id": "p1", "price": price, "title": "Mug"}]}, headers=headers)
    result = await h.executor.run(read_capability(), {"q": arg("mug")}, h.context())
    return result.rows[0]


async def test_values_inside_their_window_are_not_read_again() -> None:
    h = harness()
    row = await searched(h)
    h.clock.advance(60)
    report = await h.executor.reread([row["price"], row["title"]], h.context())
    assert report.requests == 0 and [v.status for v in report.values] == [FreshnessStatus.FRESH] * 2


async def test_a_stale_value_is_read_again_once_and_a_change_is_named() -> None:
    h = harness()
    row = await searched(h)
    h.clock.advance(16 * 60)  # past the price window, inside the slow-record window
    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = respond(
        {"products": [{"id": "p0", "price": 1, "title": "Cheap"}, {"id": "p1", "price": 12, "title": "Mug"}]})
    before = len(h.egress.requests)
    report = await h.executor.reread([row["price"], row["title"]], h.context())
    assert len(h.egress.requests) == before + 1 and report.requests == 1
    price, title = report.values
    assert price.value == 12 and price.status is FreshnessStatus.FRESH and price.read_at == h.clock.now()
    assert title.value == "Mug" and title.status is FreshnessStatus.FRESH
    assert [(old.value, new.value) for old, new in report.changed] == [(10, 12)]


async def test_a_record_that_vanished_is_stale_not_replaced_by_its_neighbour() -> None:
    h = harness()
    row = await searched(h)
    h.clock.advance(16 * 60)
    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = respond({"products": [{"id": "p9", "price": 3}]})
    report = await h.executor.reread([row["price"]], h.context())
    assert report.values[0].value == 10 and report.values[0].status is FreshnessStatus.STALE
    assert any("no longer on the site" in n for n in report.notes)


async def test_a_failed_re_read_leaves_the_value_dated_and_stale() -> None:
    h = harness()
    row = await searched(h)
    h.clock.advance(16 * 60)
    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = respond({}, 500)
    report = await h.executor.reread([row["price"]], h.context())
    assert report.values[0].status is FreshnessStatus.STALE and report.stale == ("products[0].price",)
    assert report.values[0].read_at < h.clock.now()


async def test_a_validator_revalidates_with_one_conditional_request() -> None:
    """§15.8 rule 7: a 304 confirms the value at the time of the request."""

    h = harness()
    row = await searched(h, etag='"v1"')
    h.clock.advance(16 * 60)

    def conditional(request: FetchRequest) -> FetchResponse:
        assert request.headers.get("If-None-Match") == '"v1"'
        return FetchResponse(status=304, url=request.url)

    h.egress.routes[("GET", f"{BASE}/api/products?q=mug")] = conditional
    report = await h.executor.reread([row["price"]], h.context())
    assert report.requests == 1 and report.values[0].status is FreshnessStatus.FRESH
    assert report.values[0].read_at == h.clock.now()


async def test_a_value_bound_into_a_write_is_always_revalidated_and_current() -> None:
    """§15.8 rule 8: 'current' only for what a write is about to use."""

    h = harness()
    row = await searched(h)
    report = await h.executor.reread([row["price"]], h.context(), write_bound={"products[0].price"})
    assert report.requests == 1 and report.values[0].status is FreshnessStatus.CURRENT


async def test_the_allowance_caps_requests_per_site() -> None:
    """One re-read per value, at most 10 requests a site; the rest leave stale."""

    h = harness()
    values: list[TimedValue] = []
    for index in range(12):
        h.egress.add_json(f"{BASE}/api/products?q=q{index}", {"products": [{"id": "p", "price": index}]})
        result = await h.executor.run(read_capability(), {"q": arg(f"q{index}")}, h.context(step=index))
        values.append(result.rows[0]["price"])
    h.clock.advance(16 * 60)
    report = await h.executor.reread(values, h.context())
    assert report.requests == 10 and len(report.stale) == 2
    assert any("allowance" in n for n in report.notes)


async def test_a_value_no_command_read_cannot_be_re_read() -> None:
    from hydra_aci.core.testing import make_timed

    h = harness()
    h.clock.advance(3600)
    report = await h.executor.reread([make_timed()], h.context())
    assert report.values[0].status is FreshnessStatus.STALE and report.requests == 0
