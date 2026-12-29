"""Expectation checks: passed, failed or unsure (§14.5, §14.5.1)."""

from __future__ import annotations

from typing import Any

import pytest
from page_testing import LocalSite, find, wanted

from hydra_aci.core.schema import (CountChange, Expectation, HumanStep, ParamRef, PredicateOp, ShapePredicate,
                                   ValuePredicate, Verb, Verdict)

pytestmark = pytest.mark.asyncio(loop_scope="module")

CART = """<!doctype html><main><h1>Cart</h1>
<form onsubmit="return false"><label>Coupon <input name=coupon value="SAVE10"></label>
<label>Password <input type=password value="x"></label></form>
<ul aria-label="Items"><li>Mug <button onclick="this.parentNode.remove()">Remove mug</button></li></ul>
<div role=status id=st></div>
<button onclick="add()">Add apron</button></main>
<script>async function add(){ const r = await fetch('/api/cart', {method:'POST', body: JSON.stringify({item:'apron'})});
const data = await r.json(); document.querySelector('ul').insertAdjacentHTML('beforeend', '<li>Apron</li>');
st.textContent = 'Added. Total CHF ' + data.total; history.pushState({}, '', '/cart?added=1'); }</script>"""


@pytest.fixture
def cart(site: LocalSite) -> str:
    site.add("/api/cart", '{"ok": true, "total": "57.00", "lines": [{"sku": "apron"}]}', content_type="application/json")
    return site.add("/cart", CART)


async def test_each_exact_part_passes_on_the_real_effect(page: Any, cart: str) -> None:
    """EXE-48: url, element, gone, value, response, count and region text are each checked."""

    await page.goto(cart)
    add = find(await page.snapshot(), "Add apron")
    report = await page.act(HumanStep(verb=Verb.CLICK, target=add.descriptor), add.handle)
    expect = Expectation(
        url="/cart?added=1",
        element=wanted("button", "Remove mug"),
        response=ShapePredicate(request="/api/cart", path="$.total",
                                predicate=ValuePredicate(op=PredicateOp.EQUALS, expected="57.00")),
        count=CountChange(region="list:Items", change="increase", by=1),
        region_text=("status", "Total CHF 57.00"),
    )
    await page.settle(expect=expect)
    result = await page.check(expect)
    assert result.verdict is Verdict.PASSED, result
    value = Expectation(element=wanted("textbox", "Coupon"),
                        value=ValuePredicate(op=PredicateOp.MATCHES, expected=r"^SAVE\d+$"))
    assert (await page.check(value)).verdict is Verdict.PASSED
    assert report.requests and report.requests[0].method == "POST"
    gone = Expectation(element_gone=wanted("button", "Remove mug"))
    assert (await page.check(gone)).verdict is Verdict.FAILED
    mug = find(await page.snapshot(), "Remove mug")
    await page.act(HumanStep(verb=Verb.CLICK, target=mug.descriptor), mug.handle)
    assert (await page.check(gone)).verdict is Verdict.PASSED


async def test_a_failed_part_fails_the_check(page: Any, cart: str) -> None:
    await page.goto(cart)
    for expect in (
        Expectation(url="/checkout"),
        Expectation(element=wanted("heading", "Order confirmed")),
        Expectation(value=ValuePredicate(expected="SAVE20", field=wanted("textbox", "Coupon"))),
        Expectation(region_text=("main", "Order confirmed")),
        Expectation(response=ShapePredicate(request="/api/cart")),
    ):
        result = await page.check(expect)
        assert result.verdict is Verdict.FAILED, (expect, result)


async def test_a_server_refusal_fails_even_when_the_page_looks_fine(page: Any, site: LocalSite) -> None:
    """EXE-26: the server's answer to the request the act caused is checked."""

    site.add("/api/save", '{"error": "nope"}', status=422, content_type="application/json")
    url = site.add("/save", """<!doctype html><button onclick="fetch('/api/save',{method:'PUT'}); this.textContent='Saved'">Save</button>""")
    await page.goto(url)
    save = find(await page.snapshot(), "Save")
    await page.act(HumanStep(verb=Verb.CLICK, target=save.descriptor), save.handle)
    expect = Expectation(element=wanted("button", "Saved"), response=ShapePredicate())
    await page.settle(expect=expect, timeout_s=1)
    result = await page.check(expect)
    assert result.verdict is Verdict.FAILED and result.failed == ("response",) and "422" in result.detail


async def test_unsure_is_never_rounded_up(page: Any, cart: str) -> None:
    """EXE-53: weak, secret, unresolved, ambiguous or unsettled checks are unsure."""

    await page.goto(cart)
    weak = await page.check(Expectation(text="the cart looks right"))
    assert weak.verdict is Verdict.UNSURE
    secret = await page.check(Expectation(value=ValuePredicate(expected="x", field=wanted("textbox", "Password"))))
    assert secret.verdict is Verdict.UNSURE and "secret" in secret.detail
    missing = await page.check(Expectation(value=ValuePredicate(expected="x", field=wanted("textbox", "Voucher code"))))
    assert missing.verdict is Verdict.UNSURE
    partial = await page.check(Expectation(element=wanted("button", "Add mug")))  # "Add apron" is close
    assert partial.verdict in (Verdict.UNSURE, Verdict.FAILED) and partial.verdict is not Verdict.PASSED
    reference = await page.check(Expectation(value=ValuePredicate(
        ref=ParamRef(name="code"), field=wanted("textbox", "Coupon"))))
    assert reference.verdict is Verdict.UNSURE


async def test_absence_on_a_loading_page_is_unsure(page: Any, site: LocalSite) -> None:
    site.add("/slow", '{"n": 1}', content_type="application/json", delay=1.5)
    url = site.add("/loading", """<!doctype html><button onclick="fetch('/slow').then(()=>document.body.append('Loaded results'))">Load</button>""")
    await page.goto(url)
    load = find(await page.snapshot(), "Load")
    await page.act(HumanStep(verb=Verb.CLICK, target=load.descriptor), load.handle)
    result = await page.check(Expectation(region_text=("main", "Loaded results")))
    assert result.verdict is Verdict.UNSURE, result


async def test_held_requests_fail_the_response_check(host: Any, cart: str) -> None:
    """A write the gate held is a failed step, not an unsure one."""

    from hydra_aci.core.schema import IdentityMode

    page = await host.open_page(identity=IdentityMode.AGENT)  # no gate: reads only
    try:
        await page.goto(cart)
        add = find(await page.snapshot(), "Add apron")
        await page.act(HumanStep(verb=Verb.CLICK, target=add.descriptor), add.handle)
        result = await page.check(Expectation(response=ShapePredicate(request="/api/cart")))
        assert result.verdict is Verdict.FAILED and "held" in result.detail
    finally:
        await page.close()


async def test_rows_and_cells_are_read_only_when_named(page: Any, site: LocalSite) -> None:
    """Large tables stay cheap; a check that names a row or counts rows still works."""

    rows = "".join(f"<tr><td>Item {i}</td><td><button onclick='this.closest(\"tr\").remove()'>Drop</button></td></tr>"
                   for i in range(3))
    await page.goto(site.add("/rows", f"<!doctype html><table>{rows}</table>"))
    assert not [i for i in await page.items() if i.descriptor.role in ("row", "cell")]
    drop = find(await page.snapshot(), "Drop", row="Item 1")
    await page.act(HumanStep(verb=Verb.CLICK, target=drop.descriptor), drop.handle)
    result = await page.check(Expectation(count=CountChange(of=wanted("row"), change="decrease", by=1)))
    assert result.verdict is Verdict.PASSED, result
    gone = await page.check(Expectation(element_gone=wanted("cell", "Item 1")))
    assert gone.verdict is Verdict.PASSED, gone
    named = await page.check(Expectation(count=CountChange(of=wanted("cell", "Item 0"), change="change")))
    assert named.verdict is Verdict.UNSURE
