"""``hydra ui`` in a real browser on testbed sites: every flow the person has (task 19).

The testbed world records every commit, so each test checks what the site received,
not what the page says.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import WorldConfig

from ui_testing import BOOK, DUNE, LOANS, RATES, UNNAMED, Ui, booking, running

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
expect.set_options(timeout=60_000)


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running_server:
        yield running_server


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with sync_api.sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


@pytest.fixture
def ui(tmp_path: Path) -> Iterator[Ui]:
    with running(tmp_path / "s.db") as desk:
        yield desk


@pytest.fixture
def page(browser: Any, ui: Ui) -> Iterator[Any]:
    context = browser.new_context(accept_downloads=True)
    tab = context.new_page()
    errors: list[str] = []
    tab.on("pageerror", lambda error: errors.append(str(error)))
    tab.on("console", lambda message: errors.append(message.text) if message.type == "error"
           and not message.text.startswith("Failed to load resource") else None)  # a refusal the screen shows
    tab.goto(ui.server.link())
    expect(tab.get_by_role("heading", name="New goal")).to_be_visible()
    yield tab
    context.close()
    assert not errors, errors  # a refused script or style (the policy) would show here


def give(page: Any, goal: str, url: str) -> None:
    page.get_by_role("link", name="New goal").click()
    page.get_by_label("What should Hydra do?").fill(goal)
    page.get_by_label("On which site?").fill(url)
    page.get_by_role("button", name="Run", exact=True).click()
    expect(page.get_by_role("heading", name="Run", exact=True)).to_be_visible()


def card(page: Any) -> Any:
    return page.get_by_role("region", name="Needs you").get_by_role("article")


def status(page: Any, words: str) -> None:
    expect(page.locator("#view .meta .chip").first).to_have_text(re.compile(words))


def test_a_goal_shows_its_plan_and_values_and_pays_only_after_the_persons_yes(
        page: Any, ui: Ui, server: WorldServer) -> None:
    world, url, goal = booking(server)
    ui.plans["TicketHall"] = [BOOK]
    expect(page.get_by_text("Nothing has run yet")).to_be_visible()
    give(page, goal, url)

    pay = card(page)
    expect(pay.get_by_role("heading", name=re.compile("bookTickets"))).to_be_visible()
    expect(pay.get_by_text("CHF 189.0")).to_be_visible()
    expect(pay.get_by_text("Nothing is sent until you approve.")).to_be_visible()
    expect(page.get_by_role("region", name="Plan")).to_contain_text("bookTickets(")
    expect(page.get_by_role("region", name="Values read", exact=True)).to_contain_text("holds")
    assert world.commits == []

    pay.get_by_role("button", name="Approve payment").click()
    status(page, "Verified")
    reference = world.commits[0].result_id
    assert [c.action for c in world.commits] == ["events.book"]
    answer = page.get_by_role("region", name="Answer", exact=True)
    expect(answer.get_by_role("rowheader", name=reference)).to_be_visible()
    expect(answer).to_contain_text(re.compile(r"holds .* more"))
    expect(answer.get_by_role("link")).to_have_attribute("href", re.compile("^" + re.escape(url)))
    expect(page.get_by_role("region", name="Activity")).to_contain_text("waiting for you")
    expect(card(page)).to_have_count(0)


def test_a_no_sends_nothing(page: Any, ui: Ui, server: WorldServer) -> None:
    world, url, goal = booking(server)
    ui.plans["TicketHall"] = [BOOK]
    give(page, goal, url)
    card(page).get_by_label("Saying no? Say why").fill("Wrong evening: I meant Saturday.")
    card(page).get_by_role("button", name="Don’t do it").click()
    status(page, "Partly done")
    left = page.get_by_role("region", name="What was not done")
    expect(left).to_contain_text("declined")
    expect(left).to_contain_text("Wrong evening: I meant Saturday.")  # the person's words reach the run
    assert world.commits == []


def test_stop_ends_a_run_that_is_waiting_and_sends_nothing(page: Any, ui: Ui, server: WorldServer) -> None:
    world, url, goal = booking(server)
    ui.plans["TicketHall"] = [BOOK]
    give(page, goal, url)
    expect(card(page)).to_have_count(1)
    page.get_by_role("button", name="Stop").click()
    expect(card(page)).to_have_count(0)
    expect(page.get_by_role("button", name="Stop")).to_have_count(0)
    status(page, "Stopped")
    assert world.commits == []


def test_not_now_closes_an_open_sign_in_window(page: Any, ui: Ui, server: WorldServer) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    ui.plans["loans"] = [LOANS]
    ui.person.wait = True  # they leave the window open
    give(page, f"Sign in to the library ({url}) and list my loans.", url)
    card(page).get_by_role("button", name="Open sign-in window").click()
    expect(card(page)).to_contain_text("The window is open")
    card(page).get_by_role("button", name="Not now").click()
    expect(card(page)).to_have_count(0)
    status(page, "Partly done|Failed|Blocked|Needs sign-in")
    ui.run(_windows_closed(ui))


async def _windows_closed(ui: Ui) -> None:
    for _ in range(300):
        if not ui.desk._jobs:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the sign-in window stayed open")


def test_the_person_signs_in_on_the_site_in_hydras_window(page: Any, ui: Ui, server: WorldServer) -> None:
    world, url = server.load(WorldConfig(seed=3)), server.bases["library"]
    ui.plans["loans"] = [LOANS]
    give(page, f"Sign in to the library ({url}) and list my loans.", url)

    sign_in = card(page)
    expect(sign_in.get_by_text("never what you type")).to_be_visible()
    ui.person.give_up = True  # they close the window: nothing is kept and they may try again
    sign_in.get_by_role("button", name="Open sign-in window").click()
    expect(sign_in.get_by_role("alert")).to_contain_text("did not let you in")
    ui.person.give_up = False
    sign_in.get_by_role("button", name="Open sign-in window").click()

    status(page, "Verified")
    assert len(ui.person.opened) == 2
    answer = page.get_by_role("region", name="Answer", exact=True)
    for loan in world.state["library"]["loans"]:
        expect(answer).to_contain_text(loan["id"])
    assert page.locator("input[type=password]").count() == 0  # this screen never asks for one


def test_a_human_check_is_passed_by_the_person(page: Any, ui: Ui, server: WorldServer) -> None:
    ui.person.world = server.load(WorldConfig(seed=3, walls={"gazette": {"kind": "human_check"}}))
    url = server.bases["gazette"]
    ui.plans["rates"] = [RATES]
    give(page, f"What are today's EUR/CHF and GBP/CHF rates in the Morning Gazette ({url})?", url)

    check = card(page)
    expect(check).to_contain_text("Human check")
    check.get_by_role("button", name="Open the check").click()
    status(page, "Verified")
    assert len(ui.person.opened) == 1


def test_hydra_asks_a_question_and_goes_on_with_the_answer(page: Any, ui: Ui, server: WorldServer) -> None:
    world, url = server.load(WorldConfig(seed=1)), server.bases["events"]
    ui.plans["jazz"] = [UNNAMED, UNNAMED]
    give(page, f"Book two tickets for the cheapest jazz evening in Basel in March 2027 at {url}", url)

    question = card(page)
    expect(question).to_contain_text("What should they be?")
    question.get_by_label(re.compile("What should they be")).fill("Nora Keller, nora.keller@example.test")
    question.get_by_role("button", name="Send answer").click()
    card(page).get_by_role("button", name="Approve payment").click()
    status(page, "Verified")
    assert [(c.action, c.payload["name"]) for c in world.commits] == [("events.book", "Nora Keller")]


def test_a_card_left_from_an_earlier_session_is_answered_from_runs(
        browser: Any, tmp_path: Path, server: WorldServer) -> None:
    world, url, goal = booking(server)
    with running(tmp_path / "s.db") as first:
        first.plans["TicketHall"] = [BOOK]
        first.call(lambda: first.desk.start(goal, url))
        first.run(_until_card(first))
    assert world.commits == []

    with running(tmp_path / "s.db") as later:
        later.plans["TicketHall"] = [BOOK]
        context = browser.new_context()
        tab = context.new_page()
        tab.goto(later.server.link())
        tab.get_by_role("link", name="Runs").click()
        expect(tab.get_by_role("heading", name="Waiting for you from before")).to_be_visible()
        tab.get_by_role("button", name="Review").click()
        card(tab).get_by_role("button", name="Approve payment").click()
        status(tab, "Verified")
        context.close()
    assert [c.action for c in world.commits] == ["events.book"]


async def _until_card(ui: Ui) -> None:
    revision = 0
    while not ui.desk.snapshot()["cards"]:
        revision = await ui.desk.changed(revision, 1)


def test_collections_are_collected_listed_and_exported(page: Any, ui: Ui, server: WorldServer) -> None:
    world, url = server.load(WorldConfig(seed=3)), server.bases["shop"]
    page.get_by_role("link", name="Collections").click()
    expect(page.get_by_text("No collections yet")).to_be_visible()
    page.get_by_label("Which records, with which fields?").fill("products with price and stock")
    page.get_by_label("Site").fill(url)
    page.get_by_role("button", name="Collect", exact=True).click()
    status(page, "Complete")
    products = world.state["shop"]["products"].values()
    expect(page.locator("#view tbody tr")).to_have_count(len(products))

    page.get_by_role("link", name="Collections").click()
    page.get_by_role("link", name=re.compile("products with price and stock")).click()
    expect(page.locator("#view tbody tr")).to_have_count(len(products))
    with page.expect_download() as waiting:
        page.get_by_role("button", name="Export CSV").click()
    text = Path(waiting.value.path()).read_text(encoding="utf-8")
    assert all(p["name"] in text for p in products)
    with page.expect_download() as waiting:
        page.get_by_role("button", name="Export JSON").click()
    assert len(json.loads(Path(waiting.value.path()).read_text(encoding="utf-8"))["rows"]) == len(products)


def test_watches_are_added_checked_and_removed(page: Any, ui: Ui, server: WorldServer) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    ui.plans["Dune"] = [DUNE]
    page.get_by_role("link", name="Watches").click()
    expect(page.get_by_text("No watches")).to_be_visible()
    page.get_by_label("What should Hydra check?").fill("How many copies of Dune are available?")
    page.get_by_label("Site").fill(url)
    page.get_by_label("How often").select_option("15m")
    page.get_by_role("button", name="Add watch").click()
    expect(page.get_by_role("heading", name="How many copies of Dune are available?")).to_be_visible()

    page.get_by_role("button", name="Check now").click()
    expect(page.get_by_text("First result stored")).to_be_visible()
    expect(page.get_by_text("checked 1 time")).to_be_visible()

    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Remove").click()
    expect(page.get_by_text("No watches")).to_be_visible()


def test_a_bad_watch_says_why(page: Any, ui: Ui) -> None:
    page.get_by_role("link", name="Watches").click()
    page.get_by_label("What should Hydra check?").fill("my password is hunter2hunter2 at the shop")
    page.get_by_label("Site").fill("https://example.test")
    page.get_by_role("button", name="Add watch").click()
    expect(page.get_by_role("alert").filter(has_text="holds no secrets")).to_be_visible()


def test_learned_commands_and_past_runs_are_listed(page: Any, ui: Ui, server: WorldServer) -> None:
    server.load(WorldConfig(seed=3))
    url = server.bases["library"]
    ui.plans["Dune"] = [DUNE]
    page.get_by_role("link", name="Commands").click()
    expect(page.get_by_text("No commands yet")).to_be_visible()
    give(page, f"How many copies of Dune are available at {url}?", url)
    status(page, "Verified")

    page.get_by_role("link", name="Commands").click()
    expect(page.get_by_role("rowheader", name=re.compile("getBook"))).to_be_visible()
    page.get_by_label("Find a command").fill("nothing like this")
    expect(page.get_by_text("No command matches")).to_be_visible()
    page.get_by_label("Find a command").fill("getbook")
    expect(page.get_by_role("rowheader", name=re.compile("getBook"))).to_be_visible()

    page.reload()  # the tab keeps its session
    page.get_by_role("link", name="Runs").click()
    expect(page.get_by_role("link", name=re.compile("copies of Dune")).first).to_be_visible()


def test_a_run_that_cannot_start_says_why(page: Any, ui: Ui) -> None:
    page.get_by_role("button", name="Run", exact=True).click()
    expect(page.get_by_role("alert").filter(has_text="Say what Hydra should do.")).to_be_visible()
    page.get_by_label("What should Hydra do?").fill("look")
    page.get_by_label("On which site?").fill("ftp://example.test")
    page.get_by_role("button", name="Run", exact=True).click()
    expect(page.get_by_role("alert").filter(has_text="Give the site's address")).to_be_visible()


def test_the_page_updates_without_a_reload(page: Any, ui: Ui, server: WorldServer) -> None:
    """A run started elsewhere on the desk appears, and its card arrives, while the person watches."""

    world, url, goal = booking(server)
    ui.plans["TicketHall"] = [BOOK]
    page.evaluate("window.notReloaded = true")
    ui.call(lambda: ui.desk.start(goal, url))
    expect(card(page)).to_have_count(1)
    expect(page).to_have_title(re.compile(r"^\(1\) "))
    card(page).get_by_role("button", name="Don’t do it").click()
    expect(card(page)).to_have_count(0)
    assert page.evaluate("window.notReloaded") is True and world.commits == []


def test_the_person_may_ask_for_more_cards_never_fewer(browser: Any, tmp_path: Path, server: WorldServer) -> None:
    server.load(WorldConfig(seed=3))
    with running(tmp_path / "s.db", approvals="all") as strict:
        context = browser.new_context()
        tab = context.new_page()
        tab.goto(strict.server.link())
        expect(tab.get_by_role("note", name="Approval rules")).to_contain_text("every change")
        box = tab.get_by_label("Ask me before every change")
        expect(box).to_be_checked()
        expect(box).to_be_disabled()
        context.close()
        assert strict.desk.mode(False) == "all"
    with running(tmp_path / "t.db") as usual:
        assert usual.desk.mode(False) == "payments" and usual.desk.mode(True) == "all"
