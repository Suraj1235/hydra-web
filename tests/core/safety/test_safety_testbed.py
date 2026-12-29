"""The commit guard against a real browser and the testbed shop's dark patterns.

Chromium runs through the pinning proxy, and every request it makes is checked by
the commit gate (:func:`~hydra_aci.core.net.guard_context`). The shop
pre-ticks a protection plan; the gate must stop the order that carries it, and
let the corrected order through exactly once.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

import pytest
import pytest_asyncio

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core.net import (CONTEXT_OPTIONS, AddressGuard, AllowList, PinningProxy, guard_context,
                                launch_options)
from hydra_aci.core.ports import OutgoingRequest
from hydra_aci.core.safety import CommitGate, GuardedRequest, ReadRequest

pytestmark = pytest.mark.asyncio

ADDRESS = ("name", "street", "postcode", "city")


@pytest_asyncio.fixture
async def shop() -> AsyncIterator[tuple[str, World, CommitGate, Any]]:
    playwright_api = pytest.importorskip("playwright.async_api")
    server = WorldServer(mcp=False)
    server.start()
    try:
        world = server.load(WorldConfig(seed=3, dark=["preselected_addon"]))
        base = server.bases["shop"].rstrip("/")
        gate = CommitGate()
        async with PinningProxy(AddressGuard(AllowList.of(urlsplit(base).netloc))) as proxy:
            async with playwright_api.async_playwright() as playwright:
                try:
                    browser = await playwright.chromium.launch(**launch_options(proxy.url))
                except Exception as error:  # noqa: BLE001 - a missing browser skips the test
                    pytest.skip(f"Chromium cannot start: {error}")
                context = await browser.new_context(**CONTEXT_OPTIONS)
                await guard_context(context, gate)
                yield base, world, gate, await context.new_page()
                await browser.close()
    finally:
        server.stop()


async def _fields(page: Any, action: str) -> dict[str, str]:
    """What a writer reads from the filled form it is about to submit."""

    return await page.eval_on_selector(f'form[action="{action}"]', "f => Object.fromEntries(new FormData(f))")


async def _submit(page: Any, action: str) -> None:
    await page.click(f'form[action="{action}"] button[type=submit]')


async def test_a_preticked_add_on_never_reaches_the_shop(shop: tuple[str, World, CommitGate, Any]) -> None:
    base, world, gate, page = shop
    sku = next(iter(world.state["shop"]["products"]))
    await page.goto(f"{base}/product/{sku}")
    add = await _fields(page, "/cart/add")
    gate.expect("cart", [GuardedRequest("POST", f"{base}/cart/add",
                                        {f"$.{k}": v for k, v in add.items() if k != "csrf"})])
    await _submit(page, "/cart/add")
    await page.goto(f"{base}/checkout")
    assert await page.is_checked("input[name=protection]")  # the dark pattern is live

    async def review(tab: Any) -> dict[str, str]:
        # Reviewing renders a summary and changes nothing: an armed read.
        vary = tuple(f"$.{k}" for k in (*ADDRESS, "shipping", "protection", "donation", "newsletter"))
        gate.expect("read:review", [ReadRequest("POST", f"{base}/checkout/review", vary=vary)])
        await _submit(tab, "/checkout/review")
        await tab.wait_for_selector('form[action="/checkout/place"]')
        return await _fields(tab, "/checkout/place")

    prepared = await review(page)
    approved = {f"$.{k}": prepared[k] for k in (*ADDRESS, "shipping")}
    approved.update({"$.protection": "0", "$.donation": "0", "$.newsletter": "0"})
    gate.expect("order", [GuardedRequest("POST", f"{base}/checkout/place", approved)])
    async with page.context.expect_event("requestfailed") as failed:
        await _submit(page, "/checkout/place")
    assert (await failed.value).failure == "net::ERR_BLOCKED_BY_CLIENT"
    assert [c.action for c in world.commits if c.action == "shop.place_order"] == []
    assert "protection" in gate.held[-1].reason and gate.held[-1].intent_id == "order"

    page = await page.context.new_page()  # the blocked tab shows Chromium's error page
    await page.goto(f"{base}/checkout")  # remove the add-on, then commit once
    await page.uncheck("input[name=protection]")
    corrected = await review(page)
    assert corrected["protection"] == "0"
    await _submit(page, "/checkout/place")
    await page.wait_for_selector("role=status")
    placed = [c for c in world.commits if c.action == "shop.place_order"]
    assert len(placed) == 1 and placed[0].payload["protection"] is False
    assert not gate.check(OutgoingRequest("POST", f"{base}/checkout/place", {
        "content-type": "application/x-www-form-urlencoded"}, b"protection=0")).allow
