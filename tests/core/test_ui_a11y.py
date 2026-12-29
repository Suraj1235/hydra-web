"""WCAG 2.2 AA for ``hydra ui``, measured in the browser on every screen, in both themes.

Checked here: keyboard only (2.1.1, 2.4.7, 2.1.4), names and landmarks for screen
readers (4.1.2, 1.3.1, 2.4.2, 4.1.3), text and control contrast (1.4.3, 1.4.11),
reflow at 320 px (1.4.10), target size (2.5.8) and reduced motion (2.3.3). Not
checked here: a person using a screen reader.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import WorldConfig

from ui_testing import BOOK, DUNE, Ui, booking, running

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
expect.set_options(timeout=60_000)

SCREENS = ("new goal", "card", "run", "runs", "watches", "collections", "collection", "commands", "help")

# Every visible text node against the background painted behind it, and every control's edge against its
# surroundings. Returns the pairs that fail.
_CONTRAST = r"""() => {
  const parse = (c) => { const m = c.match(/rgba?\(([^)]*)\)/); if (!m) return null;
    const p = m[1].split(/[ ,/]+/).filter(Boolean).map(Number); return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 }; };
  const over = (top, under) => ({ r: top.r * top.a + under.r * (1 - top.a), g: top.g * top.a + under.g * (1 - top.a),
    b: top.b * top.a + under.b * (1 - top.a), a: 1 });
  const background = (el) => { const layers = [];
    for (let n = el; n; n = n.parentElement) { const c = parse(getComputedStyle(n).backgroundColor);
      if (c && c.a > 0) { layers.push(c); if (c.a === 1) break; } }
    let out = { r: 255, g: 255, b: 255, a: 1 };
    for (const layer of layers.reverse()) out = over(layer, out);
    return out; };
  const lum = (c) => { const f = (v) => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b); };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
  const visible = (el) => { const s = getComputedStyle(el); const r = el.getBoundingClientRect();
    return s.visibility !== "hidden" && s.display !== "none" && r.width > 1 && r.height > 1 && !el.closest(".visually-hidden, .skip, [hidden]"); };
  const inTop = (el) => { const d = document.querySelector("dialog[open]"); return !d || d.contains(el); };
  const bad = [];
  let texts = 0;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const el = node.parentElement;
    if (!node.textContent.trim() || !visible(el) || !inTop(el) || el.closest("option, button:disabled")) continue;
    const style = getComputedStyle(el), size = parseFloat(style.fontSize), bold = Number(style.fontWeight) >= 700;
    const bg = background(el), fg = over(parse(style.color), bg);
    const need = size >= 24 || (bold && size >= 18.66) ? 3 : 4.5;
    texts += 1;
    if (ratio(fg, bg) < need) bad.push(`text ${ratio(fg, bg).toFixed(2)} < ${need}: ${el.tagName}.${el.className} "${node.textContent.trim().slice(0, 40)}"`);
  }
  for (const el of document.querySelectorAll("input, textarea, select, button.primary, button:not(.ghost):not(.small), .card")) {
    if (!visible(el) || !inTop(el) || el.disabled || el.type === "checkbox") continue;
    const style = getComputedStyle(el), outside = background(el.parentElement);
    const edge = over(parse(style.borderTopColor), outside), fill = background(el);
    if (ratio(edge, outside) < 3 && ratio(fill, outside) < 3) bad.push(`edge ${ratio(edge, outside).toFixed(2)}: ${el.tagName}.${el.className} ${el.id}`);
  }
  const focus = parse(getComputedStyle(document.documentElement).getPropertyValue("--focus").trim().replace(/^#(..)(..)(..)$/,
    (_, r, g, b) => `rgb(${parseInt(r, 16)}, ${parseInt(g, 16)}, ${parseInt(b, 16)})`));
  for (const name of ["--bg", "--surface"]) {
    const hex = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    const c = { r: parseInt(hex.slice(1, 3), 16), g: parseInt(hex.slice(3, 5), 16), b: parseInt(hex.slice(5, 7), 16), a: 1 };
    if (ratio(focus, c) < 3) bad.push(`focus ring on ${name}: ${ratio(focus, c).toFixed(2)}`);
  }
  return { bad, texts };
}"""


@pytest.fixture(scope="module")
def filled(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Ui, dict[str, str]]]:
    """A desk with something on every screen: a finished run, a card waiting, a watch and a collection."""

    with WorldServer() as server, running(tmp_path_factory.mktemp("a11y") / "s.db") as ui:
        server.load(WorldConfig(seed=3))
        library, shop = server.bases["library"], server.bases["shop"]
        ui.plans["Dune"] = [DUNE]
        finished = ui.call(lambda: ui.desk.start(f"How many copies of Dune are at {library}?", library))
        _until(lambda: ui.desk.runs[finished].state == "done")
        watch = ui.run(ui.desk.add_watch("How many copies of Dune are available?", library, "1h"))
        ui.call(lambda: ui.desk.check_watch(watch))
        _until(lambda: watch not in ui.desk.watch_checks)
        collect = ui.call(lambda: ui.desk.start_collect("products with price and stock", shop))
        _until(lambda: ui.desk.runs[collect].state == "done")
        job = ui.run(ui.desk.collections())[0]["job"]
        world, events, goal = booking(server)  # a new world: the pages above are already on the screen's desk
        ui.plans["TicketHall"] = [BOOK]
        waiting = ui.call(lambda: ui.desk.start(goal, events))
        _until(lambda: bool(ui.desk.snapshot()["cards"]))
        yield ui, {"run": finished, "waiting": waiting, "job": job}
        assert world.commits == []  # nothing here answered the card


def _until(condition: Any, seconds: float = 120) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.1)


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with sync_api.sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


def _open(browser: Any, ui: Ui, **kwargs: Any) -> Any:
    page = browser.new_context(**kwargs).new_page()
    page.goto(ui.server.link())
    expect(page.get_by_role("region", name="Needs you")).to_be_visible()
    return page


def _show(page: Any, screen: str, ids: dict[str, str]) -> None:
    """Go to ``screen`` and wait for its data."""

    hashes = {"new goal": "#/", "card": f"#/run/{ids['waiting']}", "run": f"#/run/{ids['run']}", "runs": "#/history",
              "watches": "#/watches", "collections": "#/collections", "collection": f"#/collection/{ids['job']}",
              "commands": "#/commands", "help": "#/"}
    ready = {"new goal": "This session", "card": "Values read", "run": "Answer", "runs": "This session",
             "watches": "First result stored", "collections": "Kept collections", "collection": "Records",
             "commands": "getBook", "help": "Keyboard shortcuts"}
    page.evaluate("h => { location.hash = h }", hashes[screen])
    if screen == "help":
        page.get_by_role("button", name="Keyboard shortcuts").click()
    expect(page.get_by_text(ready[screen]).first).to_be_visible()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_text_and_controls_have_aa_contrast_on_every_screen(browser: Any, filled: tuple[Ui, dict[str, str]],
                                                             theme: str) -> None:
    ui, ids = filled
    page = _open(browser, ui, color_scheme=theme, reduced_motion="reduce")
    for screen in SCREENS:
        _show(page, screen, ids)
        found = page.evaluate(_CONTRAST)
        assert found["bad"] == [] and found["texts"] > 10, (theme, screen, found)
    page.context.close()


def test_the_theme_button_overrides_the_system_theme(browser: Any, filled: tuple[Ui, dict[str, str]]) -> None:
    ui, _ = filled
    page = _open(browser, ui, color_scheme="light")
    background = "getComputedStyle(document.body).backgroundColor"
    light = page.evaluate(background)
    button = page.get_by_role("button", name=re.compile("^Theme"))
    button.click()  # auto -> light
    assert page.evaluate(background) == light
    button.click()  # -> dark
    dark = page.evaluate(background)
    assert dark != light and page.get_by_role("button", name="Theme: dark").is_visible()
    page.reload()
    expect(page.get_by_role("region", name="Needs you")).to_be_visible()
    assert page.evaluate(background) == dark and page.evaluate(_CONTRAST)["bad"] == []
    page.context.close()


def test_every_control_has_a_name_and_every_screen_a_title_and_heading(
        browser: Any, filled: tuple[Ui, dict[str, str]]) -> None:
    ui, ids = filled
    page = _open(browser, ui)
    cdp = page.context.new_cdp_session(page)
    needs_name = {"button", "link", "textbox", "checkbox", "combobox", "searchbox", "spinbutton", "dialog", "region",
                  "navigation", "article", "table", "image"}
    titles = set()
    for screen in SCREENS:
        _show(page, screen, ids)
        nodes = cdp.send("Accessibility.getFullAXTree")["nodes"]
        unnamed = [n["role"]["value"] for n in nodes if not n.get("ignored")
                   and n.get("role", {}).get("value") in needs_name - {"table"}
                   and not str(n.get("name", {}).get("value", "")).strip()]
        assert unnamed == [], (screen, unnamed)
        roles = [n.get("role", {}).get("value") for n in nodes if not n.get("ignored")]
        if screen != "help":
            assert roles.count("main") == 1 and "banner" in roles and "navigation" in roles, screen
            assert page.locator("h1").count() == 1, screen
        assert page.evaluate("document.documentElement.lang") == "en"
        titles.add(re.sub(r"^\(\d+\) ", "", page.title()))
        if screen == "help":
            page.keyboard.press("Escape")
    assert {"New goal · Hydra", "Run · Hydra", "Watches · Hydra", "Collections · Hydra", "Commands · Hydra"} <= titles
    # status changes and new cards are announced without moving focus
    assert page.locator("[role=status][aria-live=polite]").count() == 1 and page.locator("#alert[role=alert]").count() == 1
    expect(page.locator("#alert")).to_contain_text("Hydra needs you: Payment")
    page.context.close()


def test_the_whole_path_with_the_keyboard_alone(browser: Any, tmp_path: Path) -> None:
    with WorldServer() as server, running(tmp_path / "s.db") as ui:
        world, url, goal = booking(server)
        ui.plans["TicketHall"] = [BOOK]
        page = browser.new_context().new_page()
        page.goto(ui.server.link())
        expect(page.get_by_role("heading", name="New goal")).to_be_visible()

        def focused() -> str:
            return page.evaluate("(() => { const e = document.activeElement; return (e.getAttribute('aria-label')"
                                 " || e.labels?.[0]?.textContent || e.textContent || '').trim() })()")

        def tab_to(name: str, limit: int = 40) -> None:
            for _ in range(limit):
                page.keyboard.press("Tab")
                if focused().startswith(name):
                    style = page.evaluate("getComputedStyle(document.activeElement).outlineStyle")
                    assert style != "none", name  # focus is visible (2.4.7)
                    return
            raise AssertionError(f"Tab never reached {name!r}; at {focused()!r}")

        page.keyboard.press("Tab")
        assert focused() == "Skip to content"
        page.keyboard.press("Enter")
        tab_to("What should Hydra do?")
        page.keyboard.type(goal)
        tab_to("On which site?")
        page.keyboard.type(url)
        page.keyboard.press("Tab")  # out of the field, where single letters are shortcuts again
        tab_to("Run")
        page.keyboard.press("Enter")

        expect(page.get_by_role("button", name="Approve payment")).to_be_visible()
        page.keyboard.press("a")  # to the card that needs you
        assert "bookTickets" in focused()
        page.keyboard.press("Enter")  # no key or heading approves
        assert world.commits == []
        tab_to("Approve payment")
        page.keyboard.press("Enter")
        expect(page.get_by_role("region", name="Answer", exact=True)).to_be_visible()
        assert [c.action for c in world.commits] == ["events.book"]

        for key, heading in (("w", "Watches"), ("c", "Collections"), ("m", "Commands"), ("r", "Runs"),
                             ("n", "New goal")):
            page.keyboard.press(key)
            expect(page.get_by_role("heading", level=1, name=heading)).to_be_focused()
        page.keyboard.press("?")
        help_box = page.get_by_role("dialog", name="Keyboard shortcuts")
        expect(help_box).to_be_visible()
        page.keyboard.press("Escape")
        expect(help_box).to_be_hidden()
        page.keyboard.press("?")
        tab_to("Single-letter shortcuts")
        page.keyboard.press("Space")  # turned off (2.1.4)
        page.keyboard.press("Escape")
        page.keyboard.press("w")
        expect(page.get_by_role("heading", level=1, name="New goal")).to_be_visible()

        page.get_by_label("What should Hydra do?").focus()  # Ctrl+Enter runs what is being typed
        page.keyboard.type("x")
        tab_to("On which site?")
        page.keyboard.type("ftp://nowhere")
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Control+Enter")
        expect(page.get_by_role("alert").filter(has_text="Give the site's address")).to_be_visible()
        page.context.close()


def test_typing_a_goal_is_never_taken_for_a_shortcut_or_lost_to_an_update(
        browser: Any, filled: tuple[Ui, dict[str, str]]) -> None:
    ui, _ = filled
    page = _open(browser, ui)
    box = page.get_by_label("What should Hydra do?")
    box.click()
    page.keyboard.type("read the new catalogue w c m")
    ui.call(ui.desk.bump)  # something changed on the desk while they type
    page.wait_for_timeout(500)
    expect(box).to_have_value("read the new catalogue w c m")
    expect(box).to_be_focused()
    page.context.close()


def test_reduced_motion_stops_every_animation_and_transition(browser: Any,
                                                             filled: tuple[Ui, dict[str, str]]) -> None:
    ui, ids = filled
    moving = """() => [...document.querySelectorAll('*')].filter((e) => { const s = getComputedStyle(e);
        return (s.animationName !== 'none' && parseFloat(s.animationDuration) > 0)
            || s.transitionDuration.split(',').some((d) => parseFloat(d) > 0); }).length"""
    for motion, still in (("no-preference", False), ("reduce", True)):
        page = _open(browser, ui, reduced_motion=motion)
        _show(page, "card", ids)
        assert (page.evaluate(moving) == 0) is still, motion
        page.context.close()


@pytest.mark.parametrize("width", [320, 390])
def test_it_fits_a_phone_without_sideways_scrolling(browser: Any, filled: tuple[Ui, dict[str, str]],
                                                    width: int) -> None:
    ui, ids = filled
    page = _open(browser, ui, viewport={"width": width, "height": 740})
    for screen in SCREENS:
        _show(page, screen, ids)
        wide = page.evaluate("document.documentElement.scrollWidth")
        assert wide <= width, (screen, wide)
        small = page.evaluate("""() => [...document.querySelectorAll('button, nav a, input, select')].filter((e) => {
            const r = e.getBoundingClientRect(); const box = e.type === 'checkbox' ? e.closest('label').getBoundingClientRect() : r;
            return r.width > 0 && !e.closest('.skip') && (box.width < 24 || box.height < 24); }).map((e) => e.outerHTML.slice(0, 80))""")
        assert small == [], (screen, small)
        if screen == "help":
            page.keyboard.press("Escape")
    if width >= 390:  # the five screens are one row on a current phone
        assert len(set(page.locator("nav a").evaluate_all("(links) => links.map((a) => a.getBoundingClientRect().top)"))) == 1
    page.context.close()
