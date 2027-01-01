"""A model's read script (``HydraPage.run_script``): it gathers, and can neither send nor take anything."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hydra_aci.core.page.page import ScriptFailed
from hydra_aci.core.safety.gate import CommitGate
from hydra_aci.core.schema import IdentityMode

from page_testing import LocalSite

pytestmark = pytest.mark.asyncio(loop_scope="module")


async def open_html(page: Any, site: LocalSite, path: str, html: str) -> None:
    await page.goto(site.add(path, "<!doctype html><main>" + html + "</main>"))


async def test_a_script_gathers_every_page_of_a_list(page: Any, site: LocalSite) -> None:
    site.add("/rides-older", "<!doctype html><table><tr><td>2 Dec</td><td>4.50</td></tr></table>")
    await open_html(page, site, "/rides", "<table><tr><td>1 Dec</td><td>3.00</td></tr></table>")
    out = await page.run_script("""
        const more = await (await fetch('/rides-older')).text();
        const docs = [document, new DOMParser().parseFromString(more, 'text/html')];
        return docs.flatMap(d => [...d.querySelectorAll('td:nth-child(2)')].map(c => +c.textContent))""")
    assert json.loads(out) == [3.0, 4.5]


async def test_a_script_cannot_send_leave_the_site_or_read_secrets(
        host: Any, sites: list[LocalSite]) -> None:
    here, there = sites[0], sites[1]
    here.hits.clear()
    there.hits.clear()
    opened = await host.open_page(identity=IdentityMode.AGENT, gate=CommitGate())
    try:
        await open_html(opened, here, "/account", """<form method="post" action="/pay"><button>Pay</button></form>
            <input type="password" id="pw"><input id="name">""")
        await opened.pw.evaluate("document.cookie = 'session=s3cret'; localStorage.setItem('token', 't0ken');"
                                 "document.getElementById('pw').value = 'hunter2';"
                                 "document.getElementById('name').value = 'Nora'")
        out = json.loads(await opened.run_script(f"""
            const tried = {{}};
            for (const [name, go] of Object.entries({{
                post: () => fetch('/pay', {{method: 'POST', body: 'x=1'}}),
                away: () => fetch('{there.base}/collect?d=1', {{mode: 'no-cors'}}),
                del: () => fetch('/account/delete', {{method: 'DELETE'}}),
            }})) {{ try {{ await go(); tried[name] = 'sent'; }} catch (e) {{ tried[name] = 'held'; }} }}
            document.querySelector('button').click();
            await new Promise(r => setTimeout(r, 300));
            return {{...tried, cookie: document.cookie, store: typeof localStorage,
                    pw: document.getElementById('pw').value, name: document.getElementById('name').value}};"""))
        assert out == {"post": "held", "away": "held", "del": "held", "cookie": "", "store": "undefined",
                       "pw": "", "name": "Nora"}, out
        assert not [hit for hit in here.hits if hit.method != "GET"] and not there.hits, (here.hits, there.hits)
        # the page itself is as it was: the changes lived in the script's own world
        assert await opened.pw.evaluate("document.getElementById('pw').value") == "hunter2"
    finally:
        await opened.close()


async def test_a_script_that_throws_says_so(page: Any, site: LocalSite) -> None:
    await open_html(page, site, "/x", "<p>x</p>")
    with pytest.raises(ScriptFailed, match="nothing"):
        await page.run_script("throw new Error('nothing here')")
