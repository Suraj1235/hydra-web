"""The human face: each verb acts by effect and reads back (§12.4, §14.4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from page_testing import LocalSite, find, wanted
from pydantic import SecretStr

from hydra_aci.core.schema import HumanStep, ParamRef, Verb

pytestmark = pytest.mark.asyncio(loop_scope="module")


def step(verb: Verb, element: Any = None) -> HumanStep:
    value = ParamRef(name="v") if verb in (Verb.TYPE, Verb.CHOOSE, Verb.UPLOAD) else None
    return HumanStep(verb=verb, target=element.descriptor if element else None, value=value)


async def open_html(page: Any, site: LocalSite, path: str, html: str) -> Any:
    await page.goto(site.add(path, "<!doctype html>" + html))
    return await page.snapshot()


async def test_click_refuses_covered_disabled_and_removed_elements(page: Any, site: LocalSite) -> None:
    """EXE-9: a target is attached, visible, enabled and uncovered at its centre, or nothing happens."""

    snap = await open_html(page, site, "/cover", """<button>Under</button><button disabled>Off</button>
        <button onclick="this.remove()">Vanish</button>
        <div id=cover style="position:fixed;top:0;left:0;width:80px;height:40px;background:red"></div>""")
    under = find(snap, "Under")
    report = await page.act(step(Verb.CLICK, under), under.handle)
    assert not report.performed and "covered" in report.detail
    off = find(snap, "Off")
    assert "disabled" in (await page.act(step(Verb.CLICK, off), off.handle)).detail
    vanish = find(snap, "Vanish")
    assert (await page.act(step(Verb.CLICK, vanish), vanish.handle)).performed
    gone = await page.act(step(Verb.CLICK, vanish), vanish.handle)
    assert not gone.performed and "removed" in gone.detail
    assert (await page.act(step(Verb.CLICK, vanish), "e999999")).detail == "unknown handle"


async def test_a_recycled_row_is_not_acted_on(page: Any, site: LocalSite) -> None:
    """EXE/A1.3: the same node re-used for another item fails the act (virtualised lists)."""

    snap = await open_html(page, site, "/recycle", """<ul><li><span id=t>Mug</span> <button id=b>Delete</button></li>
        <li><span>Apron</span> <button>Delete</button></li></ul><button onclick="t.textContent='Board'">Recycle</button>""")
    mug = find(snap, "Delete", row="Mug")
    recycle = find(snap, "Recycle")
    await page.act(step(Verb.CLICK, recycle), recycle.handle)
    report = await page.act(step(Verb.CLICK, mug), mug.handle)
    assert not report.performed and "changed" in report.detail
    await page.snapshot()  # re-records the recycled node; the step still names the mug
    report = await page.act(step(Verb.CLICK, mug), mug.handle)
    assert not report.performed and "target" in report.detail


async def test_type_reads_back_and_reports_reformatting_and_rejection(page: Any, site: LocalSite) -> None:
    """EXE-50: what was typed is read back; a field that keeps something else is a failure."""

    snap = await open_html(page, site, "/type", """
        <label>Phone <input name=p oninput="this.value=this.value.replace(/\\D/g,'').replace(/(\\d{3})(?=\\d)/g,'$1 ')"></label>
        <label>Code <input name=c maxlength=3></label>
        <label>Notes <textarea name=n></textarea></label>
        <label>Day <input type=date name=d></label>
        <label>Locked <input name=l readonly value=x></label>
        <form onsubmit="document.title='submitted'; return false"><label>One line <input name=o></label></form>""")
    phone = find(snap, "Phone")
    report = await page.act(step(Verb.TYPE, phone), phone.handle, value="0791234567")
    assert report.performed and "reformatted" in report.detail
    code = find(snap, "Code")
    report = await page.act(step(Verb.TYPE, code), code.handle, value="ABCDE")
    assert not report.performed and "holds 'ABC'" in report.detail
    notes = find(snap, "Notes")
    assert (await page.act(step(Verb.TYPE, notes), notes.handle, value="line one\nline two")).performed
    day = find(snap, "Day")
    assert (await page.act(step(Verb.TYPE, day), day.handle, value="2027-02-17")).performed
    assert await page.read_value(day.handle) == "2027-02-17"
    locked = find(snap, "Locked")
    assert "read-only" in (await page.act(step(Verb.TYPE, locked), locked.handle, value="y")).detail
    one = find(snap, "One line")
    await page.act(step(Verb.TYPE, one), one.handle, value="no\nsubmit")
    assert await page.frames.evaluate(page.frames.get(""), "document.title") != "submitted"


async def test_secrets_go_only_into_secret_fields_from_the_vault(page: Any, site: LocalSite) -> None:
    """EXE-41, §16.3: passwords and cards take only SecretStr; payment frames are the person's."""

    other = """<!doctype html><label>Card <input name=card autocomplete=cc-number></label>"""
    site.add("/payment-frame", other)
    snap = await open_html(page, site, "/secrets", """<label>Password <input type=password name=pw></label>
        <label>Card <input name=cc autocomplete=cc-number></label>""")
    password = find(snap, "Password")
    plain = await page.act(step(Verb.TYPE, password), password.handle, value="hunter2!")
    assert not plain.performed and "vault" in plain.detail
    secret = await page.act(step(Verb.TYPE, password), password.handle, value=SecretStr("hunter2!"))
    assert secret.performed and "hunter2" not in secret.detail
    assert await page.read_value(password.handle) is None
    assert "hunter2" not in (await page.snapshot()).text
    card = find(snap, "Card")
    assert "vault" in (await page.act(step(Verb.TYPE, card), card.handle, value="4111111111111111")).detail


async def test_cross_origin_payment_frame_is_never_filled(page: Any, sites: list[LocalSite]) -> None:
    """EXE-41: no automated input in a payment frame, even with a vault secret."""

    top, other, _ = sites
    other.add("/payment", "<!doctype html><label>Card number <input name=n autocomplete=cc-number></label>")
    await page.goto(top.add("/checkout", f"<!doctype html><iframe src='{other.base}/payment' width=300 height=100></iframe>"))
    card = find(await page.snapshot(), "Card number")
    report = await page.act(step(Verb.TYPE, card), card.handle, value=SecretStr("4111111111111111"))
    assert not report.performed and "person's step" in report.detail


async def test_a_check_that_asks_for_a_person_is_never_answered(page: Any, sites: list[LocalSite]) -> None:
    """§16.8.1: no click or text goes to a CAPTCHA, in a frame or on the page; a plain submit button still works."""

    top, other, _ = sites
    other.add("/recaptcha/anchor", "<!doctype html><label><input type=checkbox onclick=\"parent.postMessage('x','*')\">"
                                   " Widget box</label>")
    await page.goto(top.add("/signup", f"""<!doctype html><script>window.answered = 0;
        addEventListener('message', () => answered++)</script>
        <iframe src='{other.base}/recaptcha/anchor' width=300 height=80></iframe>
        <div class=cf-turnstile data-sitekey=k><div role=checkbox aria-label="Widget square" tabindex=0
          onclick="answered++" style="width:40px;height:40px">[ ]</div></div>
        <button onclick="answered++">I'm not a robot</button>
        <label>Enter the characters you see <input name=code></label>
        <button class=g-recaptcha data-sitekey=k onclick="this.textContent='Sent'">Send form</button>"""))
    snap = await page.snapshot()
    for name in ("Widget box", "Widget square", "I'm not a robot"):
        target = find(snap, name)
        report = await page.act(step(Verb.CLICK, target), target.handle)
        assert not report.performed and "person's to pass" in report.detail, (name, report.detail)
    code = find(snap, "Enter the characters you see")
    report = await page.act(step(Verb.TYPE, code), code.handle, value="x7q2")
    assert not report.performed and "person's to pass" in report.detail
    assert await page.pw.evaluate("answered") == 0
    send = find(snap, "Send form")
    assert (await page.act(step(Verb.CLICK, send), send.handle)).performed


async def test_choose_selects_by_meaning_never_the_first(page: Any, site: LocalSite) -> None:
    """EXE-31: choose by value; an ambiguous value is refused; a preselected box is not toggled off."""

    snap = await open_html(page, site, "/choose", """<label>Seat <select name=s><option>--</option>
        <option value=a>Window seat</option><option value=b>Aisle seat</option><option disabled>Exit row</option></select></label>
        <label><input type=checkbox name=news checked> Newsletter</label>
        <label><input type=radio name=r value=1> Standard</label><label><input type=radio name=r value=2 checked> Express</label>
        <input type=checkbox id=h style="display:none"><label for=h>Terms</label>""")
    seat = find(snap, "Seat")
    ambiguous = await page.act(step(Verb.CHOOSE, seat), seat.handle, value="seat")
    assert not ambiguous.performed and "no single option" in ambiguous.detail
    assert (await page.act(step(Verb.CHOOSE, seat), seat.handle, value="Aisle seat")).performed
    assert await page.read_value(seat.handle) == "Aisle seat"
    assert "disabled" in (await page.act(step(Verb.CHOOSE, seat), seat.handle, value="Exit row")).detail
    news = find(snap, "Newsletter")
    report = await page.act(step(Verb.CHOOSE, news), news.handle, value="true")
    assert report.performed and "already" in report.detail and await page.read_value(news.handle) == "true"
    standard = find(snap, "Standard")
    assert (await page.act(step(Verb.CHOOSE, standard), standard.handle, value="true")).performed
    terms = find(snap, "Terms")  # a hidden checkbox operated through its label
    assert (await page.act(step(Verb.CHOOSE, terms), terms.handle, value="on")).performed
    assert await page.read_value(terms.handle) == "true"


async def test_scroll_read_wait_find_and_back(page: Any, site: LocalSite) -> None:
    site.add("/second", "<!doctype html><h1>Second page</h1>")
    snap = await open_html(page, site, "/misc", """<h1>First</h1><a href="/second">Go on</a>
        <button onclick="setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<p>Ready now</p>'),300)">Load</button>
        <div style="height:3000px"></div><p>Bottom text</p>""")
    assert (await page.act(step(Verb.SCROLL), None)).performed
    read = await page.act(step(Verb.READ), None)
    assert read.performed and "Bottom text" in read.detail
    found = await page.act(step(Verb.FIND), None, value="load")
    assert found.performed and '"name": "Load"' in found.detail
    load = find(await page.snapshot(), "Load") if "Load" in (await page.snapshot()).text else None
    if load is None:
        await page.pw.evaluate("window.scrollTo(0, 0)")
        load = find(await page.snapshot(), "Load")
    await page.act(step(Verb.CLICK, load), load.handle)
    assert (await page.act(step(Verb.WAIT), None, value="Ready now", timeout_s=5)).performed
    timed_out = await page.act(step(Verb.WAIT), None, value="Never appears", timeout_s=0.5)
    assert not timed_out.performed and "timed out" in timed_out.detail
    await page.pw.evaluate("window.scrollTo(0, 0)")
    link = find(await page.snapshot(), "Go on")
    await page.act(step(Verb.CLICK, link), link.handle)
    await page.settle()
    back = await page.act(step(Verb.BACK), None)
    assert back.performed and (await page.url()).endswith("/misc")
    opened = await page.act(step(Verb.OPEN), None, value="/second")
    assert opened.performed and (await page.url()).endswith("/second")
    missing = await page.act(step(Verb.OPEN), None, value="/nope")
    assert not missing.performed and "404" in missing.detail
    assert snap is not None


async def test_showing_goes_to_the_price_and_not_to_the_menu_of_model_names(page: Any, site: LocalSite) -> None:
    about = "<p>" + "A watch for every day of the week. " * 20 + "</p>"  # a page longer than one block
    await open_html(page, site, "/lineup", f"""<nav><a>Watch Series 12</a> <a>Watch SE 3</a> <a>Watch Ultra 4</a></nav>
        <div style="height:2500px">{about}</div><section><h3>Watch Series 12</h3><p>From $399 or $33.25/mo. for 12 mo.
        </p></section><section><h3>Watch SE 3</h3><p>From $249 or $20.75/mo. for 12 mo.</p></section>
        <div style="height:2500px"></div>""")
    words = ["12", "399", "249", "Watch Series 12", "Watch SE 3"]  # a name with a number is not a figure
    assert await page.call_main("showText", words)
    price = await page.pw.locator("text=From $399").bounding_box()
    assert price is not None and 0 <= price["y"] < 720, price
    await open_html(page, site, "/plans", f"""<p>50,000 minutes a month</p><div style="height:2500px">{about}</div>
        <p>Storage: 50GB</p><div style="height:2500px"></div>""")
    assert await page.call_main("showText", ["50"])  # the unit does not hide it; the longer number is another one
    held = await page.pw.locator("text=Storage").bounding_box()
    assert held is not None and 0 <= held["y"] < 720, held


async def test_open_refuses_non_web_schemes(page: Any) -> None:
    for url in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,x"):
        report = await page.act(HumanStep(verb=Verb.OPEN), None, value=url)
        assert not report.performed, url


async def test_upload_reads_back_and_refuses_missing_files(page: Any, site: LocalSite, tmp_path: Path) -> None:
    """§12.4 upload: the file is the person's and the field accepts it."""

    snap = await open_html(page, site, "/upload", "<label>Passport <input type=file name=f></label><button onclick=\"f.click()\">Attach</button><input type=file id=f hidden>")
    field = find(snap, "Passport")
    document = tmp_path / "scan.pdf"
    document.write_bytes(b"%PDF-1.4")
    assert (await page.act(step(Verb.UPLOAD, field), field.handle, value=str(document))).performed
    assert await page.read_value(field.handle) == "scan.pdf"
    missing = await page.act(step(Verb.UPLOAD, field), field.handle, value=str(tmp_path / "nothing.pdf"))
    assert not missing.performed and "no such file" in missing.detail
    attach = find(snap, "Attach")
    chooser = await page.act(step(Verb.UPLOAD, attach), attach.handle, value=str(document))
    assert chooser.performed, chooser.detail


async def test_popups_are_followed_and_downloads_kept(page: Any, site: LocalSite) -> None:
    site.add("/child", "<!doctype html><h1>Child tab</h1>")
    site.add("/file", "a,b\n1,2\n", content_type="text/csv",
             headers=[("Content-Disposition", 'attachment; filename="../bills.csv"')])
    snap = await open_html(page, site, "/popup", """<a href="/child" target=_blank>Open tab</a><a href="/file">Export</a>""")
    export = find(snap, "Export")
    await page.act(step(Verb.CLICK, export), export.handle)
    for _ in range(50):
        if page.downloads:
            break
        await page.settle()
    assert page.downloads and page.downloads[0].parent == page.downloads_dir
    assert page.downloads[0].name.endswith("bills.csv") and page.downloads[0].read_text().startswith("a,b")
    assert ".." not in page.downloads[0].name  # the server's "../bills.csv" cannot leave the folder
    opener = find(await page.snapshot(), "Open tab")
    report = await page.act(step(Verb.CLICK, opener), opener.handle)
    assert report.performed and "new tab" in report.detail
    assert (await page.url()).endswith("/child")
    back = await page.act(step(Verb.BACK), None)
    assert back.performed and (await page.url()).endswith("/popup")


async def test_unbuilt_gestures_are_refused(page: Any, site: LocalSite) -> None:
    snap = await open_html(page, site, "/drag", "<button>Handle</button>")
    handle = find(snap, "Handle")
    for verb in (Verb.DRAG, Verb.SWIPE, Verb.LONG_PRESS):
        report = await page.act(HumanStep(verb=verb, target=handle.descriptor), handle.handle)
        assert not report.performed and "no driver" in report.detail
    assert (await page.resolve(wanted("button", "Nothing like it"))).handle is None
