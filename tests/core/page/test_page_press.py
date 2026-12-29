"""Pressing a page's buttons to the write they send, on a page that holds it (§15.1.5, §16.2)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from page_testing import LocalSite

from hydra_aci.core.page.press import Pressing, press_through
from hydra_aci.core.ports import CapturedRequest
from hydra_aci.core.schema import IdentityMode, Verb

pytestmark = pytest.mark.asyncio(loop_scope="module")

# One day at a time behind "Later"; each row hides its action in a menu and asks before it posts.
ROOMS = """<!doctype html><title>Rooms</title><main><h1>Rooms</h1>
<label>Your name <input id="who" value=""></label><div id="view"></div></main>
<script>
const DAYS = [['Monday 11 January', [['r1', '09:00', 'Atelier']]],
              ['Tuesday 12 January', [['r2', '09:00', 'Atelier'], ['r3', '14:00', 'Loft']]],
              ['Wednesday 13 January', [['r4', '14:00', 'Loft']]]];
let day = 0;
const view = document.getElementById('view');
function show() {
  view.innerHTML = '';
  const later = Object.assign(document.createElement('button'), {textContent: 'Later', disabled: day === 2});
  later.onclick = () => { day += 1; show(); };
  view.append(Object.assign(document.createElement('strong'), {textContent: DAYS[day][0]}), later);
  const list = document.createElement('ul');
  for (const [id, time, room] of DAYS[day][1]) {
    const row = document.createElement('li'), menu = document.createElement('details');
    const summary = Object.assign(document.createElement('summary'), {textContent: '⋯'});
    const book = Object.assign(document.createElement('button'), {textContent: 'Reserve', type: 'button'});
    book.onclick = () => {
      const box = document.createElement('div');
      box.setAttribute('role', 'dialog');
      const yes = Object.assign(document.createElement('button'), {textContent: 'Yes, reserve', type: 'button'});
      yes.onclick = () => fetch('/api/reserve', {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({room_id: id, name: document.getElementById('who').value})});
      const back = Object.assign(document.createElement('button'), {textContent: 'Back', type: 'button'});
      box.append(`Reserve ${room} at ${time}?`, yes, back);
      view.append(box);
    };
    menu.append(summary, book);
    row.append(`${time} ${room} `, menu);
    list.append(row);
  }
  view.append(list);
}
show();
</script>"""


def reserving(record: str) -> Any:
    def wanted(request: CapturedRequest) -> bool:
        return request.method == "POST" and json.loads(request.request_body or b"{}").get("room_id") == record

    return wanted


LOFT = {"date": ("13 january",), "time": ("14:00",), "room": ("Loft",)}


async def press(host: Any, url: str, record: str, **more: Any) -> Any:
    page = await host.open_page(identity=IdentityMode.AGENT)  # no write gate
    try:
        goal = Pressing(wanted=reserving(record), record=LOFT, dates=("13 january",), verbs=("book",), **more)
        return await press_through(page, url, goal)
    finally:
        await page.close()


async def test_the_path_is_found_and_nothing_leaves(host: Any, site: LocalSite) -> None:
    """The day is paged to, the row's menu opened, the dialog answered; the request is held, never sent."""

    found = await press(host, site.add("/rooms", ROOMS), "r4", values={"person_name": (None, "Nora Keller")})
    assert found is not None
    assert json.loads(found.request.request_body) == {"room_id": "r4", "name": "Nora Keller"}
    assert [(s.verb, s.target.name) for s in found.steps] == [
        (Verb.TYPE, "Your name"), (Verb.CLICK, "Later"), (Verb.CLICK, "Later"), (Verb.CLICK, "⋯"),
        (Verb.CLICK, "Reserve"), (Verb.CLICK, "Yes, reserve")]
    assert "14:00 Loft" in found.record_text and "Reserve Loft at 14:00?" in found.asked
    assert not site.posts("/api/reserve")


async def test_a_record_the_page_never_offers_ends_the_search(host: Any, site: LocalSite) -> None:
    assert await press(host, site.add("/rooms", ROOMS), "r9") is None
    assert not site.posts("/api/reserve")
