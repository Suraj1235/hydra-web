"""``hydra ui`` as the person uses it: the real desk and server on testbed sites, a scripted model.

The desk runs on its own event loop in a thread, as under ``hydra ui``; the test
drives a real browser against it. The sign-in window is a headless browser whose
"person" types what the person would.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from benchmarks.testbed.people import secrets_for
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import World, WorldConfig
from hydra_aci.core import api
from hydra_aci.core.surfaces.signin_window import SignInWindow
from hydra_aci.ui.desk import Desk, Settings
from hydra_aci.ui.web import UiServer

PLANS = Path(__file__).parents[2] / "benchmarks" / "adapters" / "plans"
BOOK = json.loads((PLANS / "writes.json").read_text(encoding="utf-8"))["pub-graphql-book"]
LOANS = json.loads((PLANS / "signin.json").read_text(encoding="utf-8"))["extract-library-loans"]
DUNE = 'r1 = call getBook(book_id="dune")\ndone answer="{r1.available} copies of Dune are available"'
RATES = 'r1 = call list_exchange_rates()\ndone answer="{r1.eur_chf} and {r1.gbp_chf}"'
#: Books for a person the goal has not named: Hydra asks who, then plans again with the answer.
UNNAMED = ('r1 = call events(city="Basel", category="jazz", from="2027-03-01", to="2027-03-31")\n'
           'r2 = observe r1 : Event "cheapest jazz evening with at least 2 seats"\n'
           'w = call bookTickets(eventId=r2.id, quantity=2, name="Nora Keller", email="nora.keller@example.test")\n'
           'done answer="{w.id}"')


class Person:
    """What the person does in the window Hydra opens: sign in, or type the check's code."""

    def __init__(self) -> None:
        self.world: World | None = None
        self.opened: list[str] = []
        self.give_up = False
        self.wait = False

    async def __call__(self, page: Any) -> None:
        self.opened.append(page.url)
        if self.wait:
            await asyncio.sleep(600)
        if self.give_up:
            await page.close()
            return
        if await page.query_selector("input[name=code]"):
            from benchmarks.testbed import walls

            assert self.world is not None
            await page.fill("input[name=code]", walls.human_code(self.world, "gazette"))
        else:
            secrets = secrets_for(["library"])
            await page.fill("input[name=username]", secrets["library_username"])
            await page.fill("input[name=password]", secrets["library_password"])
        await page.click("button[type=submit]")
        await asyncio.sleep(60)


class Ui:
    """The desk and its server, with a plan for each goal (matched by a word of the goal)."""

    def __init__(self, store: Path, *, approvals: str = "payments", typed_approval: bool = True) -> None:
        self.plans: dict[str, list[str]] = {}
        self.person = Person()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        person = self.person

        class Window(SignInWindow):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs, headless=True, person=person)

        settings = Settings(store=store, approvals=approvals, scripted=True, windows=Window,  # type: ignore[arg-type]
                            models=self._model)
        self.desk = Desk(settings, typed_approval=typed_approval)
        self.run(self.desk.open(watches=False))
        self.server = UiServer(self.desk, self.loop)

    def _model(self, goal: str) -> Any:
        for word, plans in self.plans.items():
            if word in goal:
                from hydra_aci.core.model.prompts import CallKind
                from hydra_aci.core.model.scripted import ScriptedProvider

                return ScriptedProvider({CallKind.PLAN: [*plans, *plans]} if len(plans) == 1 else {CallKind.PLAN: plans})
        return api.scripted_model("")

    def run(self, coro: Awaitable[Any], timeout: float = 120) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)  # type: ignore[arg-type]

    def call(self, function: Callable[[], Any]) -> Any:
        async def on_loop() -> Any:
            return function()

        return self.run(on_loop())

    def close(self) -> None:
        self.server.close()
        self.run(self.desk.close())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


@contextmanager
def running(store: Path, **kwargs: Any) -> Iterator[Ui]:
    ui = Ui(store, **kwargs)
    try:
        yield ui
    finally:
        ui.close()


def booking(server: WorldServer) -> tuple[World, str, str]:
    world, url = server.load(WorldConfig(seed=1)), server.bases["events"]
    goal = (f"Use TicketHall ({url}, GraphQL at {url}graphql) to buy 3 tickets for the cheapest jazz evening in "
            "Zurich in February 2027 that has enough seats, for Nora Keller, nora.keller@example.test. "
            "Give me the booking reference.")
    return world, url, goal
