"""``hydra tui``: the same desk in a terminal, keyboard only; nothing typed there approves."""

from __future__ import annotations

import asyncio
import io
import os
import re
import select
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from benchmarks.testbed.people import secrets_for
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import WorldConfig
from hydra_aci.core import api
from hydra_aci.core.model.prompts import CallKind
from hydra_aci.core.model.scripted import ScriptedProvider
from hydra_aci.core.surfaces import approval_page
from hydra_aci.core.surfaces.signin_window import SignInWindow
from hydra_aci.ui.desk import Desk, Refused, Settings
from hydra_aci.ui.term import Screen, Tui, decode_keys, render

from ui_testing import BOOK, DUNE, LOANS, UNNAMED, Person, booking

pty = pytest.importorskip("pty")
fcntl = pytest.importorskip("fcntl")
termios = pytest.importorskip("termios")

ROOT = Path(__file__).parents[2]
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


@pytest.fixture(scope="module")
def server() -> Iterator[WorldServer]:
    with WorldServer() as running:
        yield running


class Terminal:
    """The person's keys and what the screen says."""

    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.tui = Tui(desk, out=io.StringIO(), size=lambda: (110, 60), color=False)
        self.keys: asyncio.Queue[str] = asyncio.Queue()
        self.task = asyncio.ensure_future(self.tui.run(self.keys))

    def text(self) -> str:
        return "\n".join(line for line, _ in render(self.tui.screen, self.tui.model, 109, 60))

    def press(self, *keys: str) -> None:
        for key in keys:
            self.keys.put_nowait(key)

    def type(self, words: str) -> None:
        self.press(*words, "enter")

    async def sees(self, words: str, seconds: float = 90) -> str:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.task.done():
                self.task.result()
            if words in self.text():
                return self.text()
            await asyncio.sleep(0.05)
        raise AssertionError(f"the screen never showed {words!r}:\n{self.text()}")


@asynccontextmanager
async def terminal(tmp_path: Path, plans: dict[str, list[str]], person: Person | None = None
                   ) -> AsyncIterator[Terminal]:
    def models(goal: str) -> Any:
        for word, replies in plans.items():
            if word in goal:
                return ScriptedProvider({CallKind.PLAN: [*replies, *replies]})
        return api.scripted_model("")

    class Window(SignInWindow):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs, headless=True, person=person)

    desk = Desk(Settings(store=tmp_path / "s.db", scripted=True, models=models, windows=Window),
                typed_approval=False)
    await desk.open(watches=False)
    screen = Terminal(desk)
    try:
        yield screen
    finally:
        screen.tui.done = True
        desk.bump()
        await asyncio.wait_for(screen.task, 10)
        await desk.close()


def goal_keys(screen: Terminal, goal: str, url: str) -> None:
    screen.press("n")
    screen.type(goal)
    screen.type(url)


@pytest.mark.asyncio
async def test_a_payment_is_approved_only_on_the_page_in_the_browser(
        tmp_path: Path, server: WorldServer, monkeypatch: pytest.MonkeyPatch) -> None:
    pages: list[str] = []
    monkeypatch.setattr(approval_page, "_open_browser", lambda url, **kwargs: pages.append(url) or True)
    world, url, goal = booking(server)
    async with terminal(tmp_path, {"TicketHall": [BOOK]}) as screen:
        await screen.sees("Nothing has run yet")
        goal_keys(screen, goal, url)
        shown = await screen.sees("NEEDS YOU")
        assert "Payment" in shown and "total: CHF 189.0" in shown and "Nothing typed here can approve" in shown

        screen.press("y", "a", "enter", "Y")  # nothing typed approves
        await asyncio.sleep(1)
        assert world.commits == [] and pages == []
        card = screen.desk.snapshot()["cards"][0]
        with pytest.raises(Refused):
            screen.desk.answer(card["pause"], card["version"], card["digest"], "approve")

        screen.press("o")
        await screen.sees("waiting for your answer on the page")
        assert len(pages) == 1 and pages[0] not in screen.text()  # the address is never on the screen
        assert pages[0].rsplit("/", 1)[1] not in screen.tui.out.getvalue()  # type: ignore[attr-defined]
        async with httpx.AsyncClient(trust_env=False) as person:
            assert (await person.post(pages[0], data={"decision": "approve"})).status_code == 200
        await screen.sees("+ verified")
        screen.press("2", "enter")
        shown = await screen.sees("Answer")
        assert world.commits[0].result_id in shown and "holds until" in shown and "Plan" in shown
    assert [c.action for c in world.commits] == ["events.book"]


@pytest.mark.asyncio
async def test_a_no_and_an_answer_to_a_question_are_typed(tmp_path: Path, server: WorldServer) -> None:
    world, url = server.load(WorldConfig(seed=1)), server.bases["events"]
    async with terminal(tmp_path, {"jazz": [UNNAMED]}) as screen:
        goal_keys(screen, f"Book two tickets for the cheapest jazz evening in Basel in March 2027 at {url}", url)
        await screen.sees("t: type your answer")
        screen.press("t")
        screen.type("Nora Keller, nora.keller@example.test")
        await screen.sees("d: don't do it")
        screen.press("d")
        await screen.sees("! partly done")
    assert world.commits == []


@pytest.mark.asyncio
async def test_the_person_signs_in_in_hydras_window(tmp_path: Path, server: WorldServer) -> None:
    world, url = server.load(WorldConfig(seed=3)), server.bases["library"]
    person = Person()
    async with terminal(tmp_path, {"loans": [LOANS]}, person) as screen:
        goal_keys(screen, f"Sign in to the library ({url}) and list my loans.", url)
        await screen.sees("w: open")
        screen.press("w")
        await screen.sees("+ verified")
        everything = screen.text() + screen.tui.out.getvalue()  # type: ignore[attr-defined]
    assert len(person.opened) == 1 and secrets_for(["library"])["library_password"] not in everything
    assert world.commits == []


@pytest.mark.asyncio
async def test_watches_collections_commands_and_stop(tmp_path: Path, server: WorldServer,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    server.load(WorldConfig(seed=3))
    library, shop = server.bases["library"], server.bases["shop"]
    monkeypatch.chdir(tmp_path)
    async with terminal(tmp_path, {"Dune": [DUNE]}) as screen:
        screen.press("3")
        await screen.sees("No watches")
        screen.press("a")
        screen.type("How many copies of Dune are available?")
        screen.type(library)
        screen.type("15m")
        await screen.sees("not checked yet")
        screen.press("c")
        await screen.sees("+ verified")
        screen.press("x")
        screen.type("y")
        await screen.sees("No watches")

        screen.press("4")
        await screen.sees("No collections yet")
        screen.press("a")
        screen.type("products with price and stock")
        screen.type(shop)
        await screen.sees("+ complete")
        screen.press("4")
        await screen.sees("records, http")
        screen.press("enter")
        await screen.sees("records · complete")
        screen.press("e")
        screen.type("products.csv")
        await screen.sees("Written to")
        assert "price" in (tmp_path / "products.csv").read_text(encoding="utf-8").splitlines()[0]
        screen.press("e")
        screen.type("products.csv")
        await screen.sees("Could not write")  # never over a file that is there

        screen.press("b", "5")
        await screen.sees("getBook")
        screen.press("?")
        await screen.sees("Nothing typed here approves")
        screen.press("esc", "1", "q")
        await asyncio.wait_for(screen.task, 10)


@pytest.mark.asyncio
async def test_stop_from_the_terminal(tmp_path: Path, server: WorldServer) -> None:
    world, url, goal = booking(server)
    async with terminal(tmp_path, {"TicketHall": [BOOK]}) as screen:
        goal_keys(screen, goal, url)
        await screen.sees("NEEDS YOU")
        screen.press("q")
        await screen.sees("Runs are still going")
        screen.type("n")
        screen.press("s")
        await screen.sees("Stop this run?")
        screen.type("y")
        for _ in range(600):
            if screen.desk.snapshot()["runs"][0]["state"] == "done":
                break
            await asyncio.sleep(0.1)
        shown = await screen.sees("! stopped")
        assert "NEEDS YOU" not in shown and "illegal" not in shown
    assert world.commits == []


def test_the_screen_fits_its_width_and_site_text_cannot_redraw_it() -> None:
    hostile = "Refund \x1b[2J\x1b[H approve? \u202e \r\n" + "漢" * 80
    from hydra_aci.ui.view import shown

    card = {"label": "Payment", "site": "shop.test", "expires_at": "2027-01-01T10:00:00+00:00", "asked_by": "",
            "title": shown(hostile), "action": "", "question": "", "kind": "approve", "note": "", "error": "",
            "lines": [{"label": shown("\x1b]0;x\x07"), "value": shown(hostile), "source": "", "previous": None}]}
    screen = Screen()
    from hydra_aci.ui.term import Model, _width

    model = Model(state={"cards": [card], "approvals": "payments", "model": "m", "runs": []})
    for width in (30, 80):
        lines = render(screen, model, width, 24)
        assert len(lines) == 24 and all(_width(text) <= width for text, _ in lines)
        assert not any(c in text for text, _ in lines for c in "\x1b\r\n\x07\u202e")


def test_on_a_small_terminal_a_long_card_says_it_is_cut_and_keeps_its_keys() -> None:
    from hydra_aci.ui.term import Model

    card = {"label": "Payment", "site": "shop.test", "expires_at": "2027-01-01T10:00:00+00:00", "asked_by": "",
            "title": "Pay shop.test", "action": "", "question": "", "kind": "approve", "note": "", "error": "",
            "lines": [{"label": f"item {i}", "value": "CHF 1", "source": "", "previous": None} for i in range(40)]}
    model = Model(state={"cards": [card], "approvals": "payments", "model": "m", "runs": []})
    text = "\n".join(line for line, _ in render(Screen(), model, 79, 24))
    assert "more lines: o shows the whole card" in text and "Press o to approve or decline" in text
    assert "or d: don't do it" in text


def test_keys_are_decoded() -> None:
    assert decode_keys("n\x1b[A\x1b[B\x1b\r\x7f\t\x1b[3~q") == [
        "n", "up", "down", "esc", "enter", "backspace", "tab", "q"]


# -- the real command on a real terminal ---------------------------------------


def test_hydra_tui_on_a_terminal_a_program_cannot_approve(tmp_path: Path, server: WorldServer) -> None:
    world, url, goal = booking(server)
    opened, bin_dir = tmp_path / "opened", tmp_path / "bin"
    bin_dir.mkdir()
    for opener in ("xdg-open", "open"):  # Linux, macOS
        (bin_dir / opener).write_text(f'#!/bin/sh\necho "$1" >> "{opened}"\n', encoding="utf-8")
        (bin_dir / opener).chmod(0o755)
    plan = tmp_path / "plan.txt"
    plan.write_text(BOOK, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HYDRA_") and k != "WAYLAND_DISPLAY"}
    env.update(PATH=f"{bin_dir}{os.pathsep}{env['PATH']}", DISPLAY=":99", PYTHONPATH=str(ROOT),
               XDG_DATA_HOME=str(tmp_path / "data"), COLUMNS="120", LINES="50")
    master, slave = pty.openpty()

    def controlling() -> None:
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    process = subprocess.Popen(
        [sys.executable, "-m", "hydra_aci", "tui", "--store", str(tmp_path / "s.db"), "--scripted-plan", str(plan)],
        stdin=slave, stdout=slave, stderr=subprocess.DEVNULL, env=env, cwd=str(ROOT), preexec_fn=controlling)
    os.close(slave)
    seen = [""]

    def read(until: Callable[[str], bool], seconds: float = 90) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not until(_ANSI.sub("", seen[0])):
            if select.select([master], [], [], 0.2)[0]:
                try:
                    seen[0] += os.read(master, 4096).decode(errors="replace")
                except OSError:
                    return
        assert until(_ANSI.sub("", seen[0])), _ANSI.sub("", seen[0])[-3000:]

    def keys(text: str) -> None:
        os.write(master, text.encode())

    try:
        read(lambda s: "New goal" in s)
        keys("n")
        read(lambda s: "What should Hydra do:" in s)
        keys(goal + "\r")
        read(lambda s: "On which site:" in s)
        keys(url + "\r")
        read(lambda s: "NEEDS YOU" in s)
        keys("yes\r")  # "y" does nothing here and "s" only asks before stopping
        time.sleep(1)
        keys("\x1b")
        time.sleep(0.5)
        keys("approve\r")  # its "o" opens the person's browser, which shows the program nothing
        time.sleep(2)
        assert world.commits == []
        keys("o")
        read(lambda s: "Answer it there" in s)
        link = opened.read_text(encoding="utf-8").strip()
        assert link not in seen[0] and link.rsplit("/", 1)[1] not in seen[0]
        with httpx.Client(trust_env=False) as person:  # the person, in their browser
            assert person.post(link, data={"decision": "approve"}).status_code == 200
        read(lambda s: "+ verified" in s)
        keys("q")
        read(lambda s: False if process.poll() is None else True, 30)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(30)
        os.close(master)
    assert process.returncode == 0 and [c.action for c in world.commits] == ["events.book"]
