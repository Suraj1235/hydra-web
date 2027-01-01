"""The person's desk: every function of ``hydra ui`` and ``hydra tui``, over the core's public API.

Why one layer under both screens: they cannot drift apart, and the rules that
keep the person in charge live in one place:

* A card is answered only by naming the exact version and digest of what was
  shown; a changed card is shown again.
* The only answers the desk takes are the person's: from ``hydra ui`` (whose
  token only their browser gets) or, for ``hydra tui``, from the approval page
  their browser opens, since a program can type into a terminal.
* A sign-in or a human check is passed on the site itself, in a window.

Nothing here is a tool: no model, plan or MCP client can call it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..cli.core_run import _addresses, _allow, _kept_sessions
from ..core import api, watch
from ..core.access.signin import SignIns
from ..core.collect import collect, to_csv, to_json
from ..core.collect.engine import Collection
from ..core.ports import Event, ModelProvider, PauseReply
from ..core.safety.policy import ApprovalMode
from ..core.safety.vault import Vault
from ..core.schema import Decision, PauseAnswer, PauseRecord, RunResult, redact_text, thaw_json
from ..core.store.clock import SystemClock
from ..core.store.sqlite import SqliteStore, default_store_path
from ..core.surfaces.approval_page import PagePerson, open_at_once
from ..core.surfaces.signin_window import NoWindow, SignInWindow
from . import view

__all__ = ["Desk", "DeskPerson", "Refused", "Settings"]

logger = logging.getLogger("hydra_aci.ui.desk")

MAX_LIVE = 4  # runs, collections and watch checks at once
MAX_EVENTS = 300
_WATCH_POLL_S = 5.0
_CLOSE_S = 10.0  # for waiting runs to suspend
_ROWS_SHOWN = 500


class Refused(Exception):
    """The desk will not do this; ``status`` is the HTTP status that says why."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _no_model(goal: str) -> ModelProvider | None:
    return api.model_from_env()


@dataclass
class Settings:
    store: Path | None = None
    approvals: ApprovalMode = "payments"
    #: the model for one goal (tests give each its own scripted plan); None: none configured
    models: Callable[[str], ModelProvider | None] = _no_model
    model_name: str = ""
    scripted: bool = False
    #: the window a sign-in happens in; tests pass one whose "person" types
    windows: Callable[..., SignInWindow] = SignInWindow


@dataclass(eq=False)
class Card:
    record: PauseRecord
    run: str
    reply: asyncio.Future[PauseReply | None]  # None: the screen is closing, so the run suspends
    note: str = ""  # what is happening: "window open", or why it did not work
    error: str = ""
    window: asyncio.Task[Any] | None = None  # the open sign-in window


@dataclass(eq=False)
class Run:
    id: str
    kind: str  # "run", "collect" or "resume"
    goal: str  # as displayed: secrets hidden
    url: str
    ask_all: bool
    started_at: datetime
    state: str = "running"  # running, stopping, done
    task_id: str | None = None
    asked_by: str = ""  # an outside caller's name, when the run is theirs
    events: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    collection: Collection | None = None
    error: str = ""
    hydra: api.Hydra | None = None
    allow: Any = None
    task: asyncio.Task[None] | None = None

    @property
    def status(self) -> str:
        if self.error:
            return "error"
        if self.collection is not None:
            return self.collection.status
        if self.result is not None:
            return str(self.result["status"])
        return self.state


class DeskPerson:
    """:class:`hydra_aci.core.ports.PauseChannel` for one run on the desk."""

    def __init__(self, desk: Desk, run: Run) -> None:
        self.desk, self.run = desk, run
        self.device = desk.device

    def attended(self) -> bool:
        return True

    async def present(self, record: PauseRecord) -> None:
        self.desk._show(self.run, record)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        card = self.desk.cards.get(pause_id)
        if card is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.shield(card.reply), timeout_s or 0.001)
        except TimeoutError:
            return None

    async def withdraw(self, pause_id: str) -> None:
        card = self.desk.cards.get(pause_id)
        if card is not None and self.run.state == "stopping":
            self.desk._decline(card)  # Stop: a "no" sends nothing
        else:
            self.desk.cards.pop(pause_id, None)
        self.desk.bump()

    async def notify(self, message: str) -> None:
        self.desk._event(self.run, {"at": _now().isoformat(), "kind": "note", "text": view.shown(message, 400)})


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Desk:
    """One person's runs, cards, watches, collections and commands. Lives on one event loop."""

    def __init__(self, settings: Settings | None = None, *, typed_approval: bool = True) -> None:
        self.settings = settings or Settings()
        #: False for the terminal: there a yes is taken only on the approval page
        self.typed_approval = typed_approval
        self.device = "hydra-ui" if typed_approval else "hydra-tui"
        self.path = Path(self.settings.store) if self.settings.store else default_store_path()
        self.runs: dict[str, Run] = {}
        self.cards: dict[str, Card] = {}
        self.watch_checks: dict[str, str] = {}  # watch id -> "running" or why it failed
        self.revision = 1
        self._changed = asyncio.Event()
        self._closing = False
        self._jobs: set[asyncio.Task[Any]] = set()
        self._page: PagePerson | None = None
        self.clock = SystemClock()

    async def open(self, *, watches: bool = True) -> None:
        self.store = SqliteStore(self.path, clock=self.clock)
        self.sessions: SignIns = _kept_sessions(str(self.path))
        if watches:
            self._spawn(self._watch_loop())

    async def close(self) -> None:
        self._closing = True
        self.bump()  # pages waiting for news are answered now
        # A run waiting on a card suspends cleanly, so the card can be answered next time; nothing is sent.
        waiting = []
        for card in list(self.cards.values()):
            if not card.reply.done():
                card.reply.set_result(None)
                task = self.runs[card.run].task
                if task is not None:
                    waiting.append(task)
        if waiting:
            await asyncio.wait(waiting, timeout=_CLOSE_S)
        jobs = [run.task for run in self.runs.values() if run.task] + list(self._jobs)
        for job in jobs:
            job.cancel()
        for job in jobs:
            with contextlib.suppress(BaseException):
                await job
        if self._page is not None:
            self._page.close()
        await self.store.close()

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        job = asyncio.ensure_future(coro)
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)
        return job

    # -- change notification ---------------------------------------------------

    def bump(self) -> None:
        self.revision += 1
        self._changed.set()
        self._changed = asyncio.Event()

    async def changed(self, since: int, timeout_s: float) -> int:
        """The revision, once it is past ``since`` or after ``timeout_s``."""

        if self.revision <= since and not self._closing:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), timeout_s)
        return self.revision

    # -- what is on the desk now -----------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        now = _now()
        cards = []
        for card in list(self.cards.values()):
            if card.reply.done() or card.record.expires_at <= now:
                continue
            run = self.runs.get(card.run)
            cards.append({**view.card_view(card.record), "run": card.run, "goal": run.goal if run else "",
                          "note": card.note, "error": card.error})
        return {
            "revision": self.revision,
            "approvals": self.settings.approvals,
            "model": self.settings.model_name,
            "scripted": self.settings.scripted,
            "cards": cards,
            "runs": [self._summary(run) for run in reversed(list(self.runs.values()))],
            "watch_checks": dict(self.watch_checks),
        }

    def _summary(self, run: Run) -> dict[str, Any]:
        waiting = any(c.run == run.id and not c.reply.done() for c in self.cards.values())
        return {"id": run.id, "kind": run.kind, "goal": run.goal, "url": run.url, "state": run.state,
                "status": "waiting" if waiting and run.state == "running" else run.status,
                "started_at": run.started_at.isoformat(), "task": run.task_id, "asked_by": run.asked_by}

    # -- cards ----------------------------------------------------------------

    def _show(self, run: Run, record: PauseRecord) -> None:
        self.cards[record.id] = Card(record, run.id, asyncio.get_running_loop().create_future())
        self.bump()

    def _decline(self, card: Card, why: str = "") -> None:
        if card.window is not None:
            card.window.cancel()  # a "no" closes the sign-in window too
        if not card.reply.done():
            self._settle(card, Decision.DECLINE, surface="hydra ui" if self.typed_approval else "hydra tui",
                         note=" ".join(why.split())[:500] or None)

    def _settle(self, card: Card, decision: Decision, *, surface: str, values: Mapping[str, str] | None = None,
                note: str | None = None) -> None:
        card.reply.set_result(PauseReply(PauseAnswer(
            decision=decision, values=dict(values) if values else None, version_seen=card.record.version,
            device=self.device, at=_now(), surface=surface, note=note)))
        self.bump()

    def _card(self, pause_id: str, version: int, digest: str) -> Card:
        """The card the answer names, only if it is still exactly what was shown."""

        card = self.cards.get(pause_id)
        if card is None or card.reply.done():
            raise Refused("This card is no longer waiting for an answer.", 409)
        if card.record.expires_at <= _now():
            raise Refused("This card has expired; nothing was sent.", 410)
        if version != card.record.version or not hmac.compare_digest(digest.encode(),
                                                                    view.card_digest(card.record).encode()):
            raise Refused("This card changed since you read it. Read it again, then answer.", 409)
        return card

    def answer(self, pause_id: str, version: int, digest: str, decision: str, value: str = "") -> None:
        card = self._card(pause_id, version, digest)
        kind = view.kind_of(card.record)
        if decision == "decline":
            self._decline(card, value if kind == "approve" else "")
        elif decision == "approve" and kind == "approve":
            if not self.typed_approval:
                raise Refused("Only the approval page in your browser can approve.", 403)
            self._settle(card, Decision.APPROVE, surface="hydra ui")
        elif decision == "value" and kind == "question":
            value = value.strip()
            if not value or len(value) > 2000:
                raise Refused("Type an answer of at most 2000 characters.")
            self._settle(card, Decision.VALUE, values={"answer": value},
                         surface="hydra ui" if self.typed_approval else "hydra tui")
        else:
            raise Refused("That answer does not fit this card.", 403)

    async def approve_in_browser(self, pause_id: str, version: int, digest: str) -> str:
        """The terminal's yes: the card opens on the approval page in the person's browser (§22.3.4)."""

        card = self._card(pause_id, version, digest)
        if view.kind_of(card.record) != "approve":
            raise Refused("That card is not a yes-or-no card.")
        if self._page is None:
            self._page = PagePerson(open_at_once, approved_note="Hydra continues in your terminal.")
        page = self._page
        await page.present(card.record)
        if page.where(pause_id) is None:
            raise Refused("Hydra could not open your browser. A terminal cannot approve.", 409)
        if card.note != "approval page open":
            card.note = "approval page open"
            self._spawn(self._page_answer(card, page))
        self.bump()
        return str(page.where(pause_id))

    async def _page_answer(self, card: Card, page: PagePerson) -> None:
        # Once the card is gone from the desk, so is its page: a yes there must not look as if it was heard.
        while not card.reply.done() and self.cards.get(card.record.id) is card and card.record.expires_at > _now():
            reply = await page.wait(card.record.id, timeout_s=0)
            if reply is not None and not card.reply.done():
                card.reply.set_result(reply)
                self.bump()
                return
            await asyncio.sleep(0.2)
        await page.withdraw(card.record.id)

    async def sign_in(self, pause_id: str, version: int, digest: str) -> None:
        """Open the site in Hydra's own window; the person signs in or passes the check there."""

        card = self._card(pause_id, version, digest)
        if view.kind_of(card.record) != "site":
            raise Refused("That card is not a sign-in or a check.")
        if card.note == "window open":
            raise Refused("The window is already open.", 409)
        run = self.runs[card.run]
        card.note, card.error = "window open", ""
        self.bump()
        card.window = self._spawn(self._window(card, run))

    async def _window(self, card: Card, run: Run) -> None:
        window = self.settings.windows(self.sessions, allow=run.allow, start_url=run.url)
        try:
            passed = await window.open(card.record)
        except NoWindow as why:
            card.note, card.error = "", f"No window can be opened here ({why}). Run this on a computer with a screen."
        except Exception as error:  # the type only: a message could repeat what was typed
            logger.warning("the sign-in window failed: %s", type(error).__name__)
            card.note, card.error = "", f"The window failed ({type(error).__name__}). Try again."
        else:
            if passed and not card.reply.done():
                self._settle(card, Decision.APPROVE, surface="sign-in window")
                return
            card.note, card.error = "", "The site did not let you in; nothing was kept. Try again."
        self.bump()

    # -- runs -----------------------------------------------------------------

    def _event(self, run: Run, entry: dict[str, Any]) -> None:
        if run.events and run.events[-1]["text"] == entry["text"]:
            return
        run.events.append(entry)
        del run.events[:-MAX_EVENTS]
        self.bump()

    def _on_event(self, run: Run) -> Callable[[Event], None]:
        def listen(event: Event) -> None:
            if event.task and run.task_id is None:
                run.task_id = event.task
                self.bump()
            entry = view.activity(event)
            if entry is not None:
                self._event(run, entry)

        return listen

    def _new(self, kind: str, goal: str, url: str, ask_all: bool) -> Run:
        if sum(1 for r in self.runs.values() if r.state != "done") >= MAX_LIVE:
            raise Refused(f"{MAX_LIVE} runs are already going; stop one or wait.", 429)
        run = Run(id="r" + secrets.token_hex(6), kind=kind, goal=goal, url=url, ask_all=ask_all, started_at=_now())
        self.runs[run.id] = run
        return run

    def mode(self, ask_all: bool) -> ApprovalMode:
        """The person may ask for more cards on one run, never fewer than the program was started with."""

        return "all" if ask_all or self.settings.approvals == "all" else "payments"

    def _address(self, url: str) -> str:
        url = url.strip()
        url = url if "://" in url else f"https://{url}"
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or any(c.isspace() for c in url):
            raise Refused("Give the site's address, such as https://example.com.")
        return url

    def start(self, goal: str, url: str, *, ask_all: bool = False) -> str:
        goal = goal.strip()
        if not goal or len(goal) > 2000:
            raise Refused("Say what Hydra should do, in at most 2000 characters.")
        if not url.strip():
            raise Refused("Give the site's address.")
        url = self._address(url)
        model = self.settings.models(goal)
        if model is None:
            raise Refused("No model is configured. Set HYDRA_LLM_BASE_URL and HYDRA_LLM_API_KEY, then start "
                          "Hydra again.", 409)
        run = self._new("run", view.safe_goal(goal), url, ask_all)
        run.allow = _allow([url, *_addresses(goal)], [])
        run.task = asyncio.ensure_future(self._drive(run, model, self.sessions, self.mode(ask_all),
                                                     lambda hydra: hydra.run(goal, url)))
        self.bump()
        return run.id

    async def resume(self, pause_id: str) -> str:
        """Continue a run a card stopped, from this session or an earlier one; the card is shown again."""

        if pause_id in self.cards and not self.cards[pause_id].reply.done():
            return self.cards[pause_id].run
        found = await api.paused(pause_id, store_path=self.path)
        if found is None:
            raise Refused("There is no such card in this store.", 404)
        record, target = found
        if record.expires_at <= _now():
            raise Refused("This card has expired; nothing was sent. Start the goal again.", 410)
        for going in self.runs.values():
            if going.task_id == record.task and going.state != "done":
                return going.id  # asked twice: the same run goes on
        task = await self.store.get_task(record.task)
        if task is None:
            raise Refused("The run behind this card is gone.", 404)
        model = self.settings.models(task.goal)
        if model is None:
            raise Refused("No model is configured. Set HYDRA_LLM_BASE_URL and HYDRA_LLM_API_KEY.", 409)
        outside = record.card.asked_by.outside
        run = self._new("resume", view.safe_goal(task.goal), target or "", outside)
        run.task_id, run.asked_by = task.id, record.card.asked_by.caller if outside else ""
        # As ``hydra resume``: a caller's run gets none of your sign-ins, opens nothing you did not, and asks
        # for every change.
        sessions = SignIns(Vault()) if outside else self.sessions
        run.allow = _allow([target, *([] if outside else _addresses(task.goal))], [])
        run.task = asyncio.ensure_future(self._drive(run, model, sessions, "all" if outside else self.mode(False),
                                                     lambda hydra: hydra.resume(pause_id)))
        self.bump()
        return run.id

    async def _drive(self, run: Run, model: ModelProvider, sessions: SignIns, approvals: ApprovalMode,
                     call: Callable[[api.Hydra], Awaitable[RunResult]]) -> None:
        try:
            async with api.Hydra(model, store_path=self.path, allow=run.allow, person=DeskPerson(self, run),
                                 on_event=self._on_event(run), sessions=sessions, approvals=approvals) as hydra:
                run.hydra = hydra
                result = await call(hydra)
                found = await self._result(hydra.store, result)
                found["requests"] = hydra.timings.requests
                found["seconds"] = round(hydra.timings.seconds.get("total", 0.0), 1)
            run.result = found  # shown as finished only once the run is closed
        except asyncio.CancelledError:
            run.error = "Stopped."
            raise
        except Exception as error:  # the person's screen says what failed; never a traceback
            logger.exception("the run failed")
            run.error = view.shown(redact_text(f"{type(error).__name__}: {error}"), 500)
        finally:
            run.hydra, run.state = None, "done"
            for pause_id, card in list(self.cards.items()):
                if card.run == run.id:
                    del self.cards[pause_id]
            self.bump()

    async def stop(self, run_id: str) -> None:
        run = self.runs.get(run_id)
        if run is None or run.state == "done":
            raise Refused("That run is not going.", 409)
        if run.state == "stopping":
            return
        run.state = "stopping"
        self._event(run, {"at": _now().isoformat(), "kind": "note", "text": "stopping: nothing more is sent"})
        if run.hydra is not None and run.task_id is not None:
            await run.hydra.cancel(run.task_id)  # the kernel stops it at the next step
            for card in list(self.cards.values()):
                if card.run == run.id:
                    self._decline(card)
        elif run.task is not None:
            run.task.cancel()

    async def _result(self, store: SqliteStore, result: RunResult) -> dict[str, Any]:
        values = []
        data = result.model_dump(mode="json", by_alias=True)
        for value, dumped in zip(result.answer.values if result.answer else (),
                                 (data.get("answer") or {}).get("values", [])):
            record = await store.get_evidence(value.evidence)
            url = record.source.url if record and record.source.url else ""
            values.append({"name": view.value_name(value.name or "answer"), "value": view.preview(dumped["value"]),
                           "url": view.shown(url, 500), "read_at": value.read_at.isoformat(),
                           "fresh_until": value.fresh_until.isoformat() if value.fresh_until else None,
                           "freshness": value.status.value if value.status else ""})
        pauses = [] if result.status.value not in ("needs_confirmation", "needs_clarification", "needs_auth") \
            else [{"id": p.id, "title": view.shown(p.card.title), "label": view.REASONS.get(p.card.reason, "")}
                  for p in result.pauses]
        stopped = any(c.kind.value == "cancelled" for c in result.causes)
        return {
            "status": "stopped" if stopped else result.status.value,
            "text": view.shown(result.answer.text, 4000) if result.answer else "",
            "values": values,
            "causes": [{"kind": c.kind.value.replace("_", " "),
                        "detail": "" if c.detail == c.kind.value else view.shown(c.detail, 500)}
                       for c in result.causes],
            "cost": {"model_calls": result.cost.model_calls, "input_tokens": result.cost.input_tokens,
                     "output_tokens": result.cost.output_tokens},
            "pauses": pauses,
        }

    async def detail(self, run_id: str) -> dict[str, Any]:
        """One run, live or from the store: plan, activity, values with their sources, and the result."""

        run = self.runs.get(run_id)
        if run is not None:
            found = self._summary(run)
            found.update(events=list(run.events), error=run.error, result=run.result)
            if run.collection is not None:
                found["collection"] = self._collection_view(run.collection)
            task_id = run.task_id
        else:
            task = await self.store.get_task(run_id)
            if task is None:
                raise Refused("There is no such run.", 404)
            stored = await self.store.get_result(task.id)
            result = await self._result(self.store, stored) if stored else None
            found = {"id": task.id, "kind": "stored", "goal": view.safe_goal(task.goal), "url": "",
                     "state": "done", "status": result["status"] if result else "interrupted",
                     "started_at": task.created_at.isoformat(), "task": task.id,
                     "asked_by": task.asked_by.caller if task.asked_by.outside else "",
                     "events": [], "error": "", "result": result}
            task_id = task.id
        found["plan"], found["values_read"] = [], []
        if task_id:
            nodes = await self.store.task_nodes(task_id)
            programs = [node.plan for node in nodes if node.plan is not None]
            if programs:
                program = programs[-1]
                commands = {}
                for call in program.calls():
                    command = await self.store.get_capability(call.cap)
                    if command is not None:
                        commands[call.cap] = command
                found["plan"] = view.plan_lines(program, commands)
            evidence = await self.store.evidence_for_task(task_id)
            ran = {e.capability for e in evidence if e.capability}
            for line in found["plan"]:
                if line.get("capability"):
                    line["ran"] = line["capability"] in ran
            found["values_read"] = [v for v in map(view.evidence_view, evidence[-60:]) if v]
        return found

    async def history(self) -> list[dict[str, Any]]:
        """Past runs, newest first, and the cards still open for you in this store."""

        live = {run.task_id for run in self.runs.values()}
        open_cards = {p.task: p for p in await self.store.open_pauses() if p.expires_at > _now()}
        found = []
        for task in await self.store.tasks(60):
            if task.id in live:
                continue
            result = await self.store.get_result(task.id)
            pause = open_cards.get(task.id)
            answer = result.answer.text if result and result.answer else ""
            found.append({"id": task.id, "goal": view.safe_goal(task.goal), "answer": view.shown(answer, 200),
                          "status": result.status.value if result else "interrupted",
                          "started_at": task.created_at.isoformat(),
                          "asked_by": task.asked_by.caller if task.asked_by.outside else "",
                          "pause": pause.id if pause else None,
                          "pause_label": view.REASONS.get(pause.card.reason, "") if pause else ""})
        return found

    # -- watches ---------------------------------------------------------------

    async def watches(self) -> list[dict[str, Any]]:
        found = []
        for entry in await watch.listing(self.store):
            last = entry["last"]
            changes = []
            for kind, items in ((last or {}).get("changes") or {}).items():
                changes += [{"kind": kind, "name": view.value_name(i["name"]), "value": view.preview(i["value"]),
                             "was": view.preview(i["was"]) if "was" in i else None,
                             "source": view.shown(i["source"], 500)} for i in items[:50]]
            found.append({"id": entry["id"], "what": view.safe_goal(entry["what"]), "url": view.shown(entry["url"], 500),
                          "collection": entry["collection"], "every_s": entry["every_s"],
                          "next_due": entry["next_due"], "runs": entry["runs"],
                          "checking": self.watch_checks.get(entry["id"]) == "running",
                          "last": None if last is None else {
                              "at": last["at"], "status": last["status"], "detail": view.shown(last["detail"], 500),
                              "first": last["first"], "changes": changes}})
        return found

    async def add_watch(self, what: str, url: str, every: str, *, collection: bool = False) -> str:
        url = self._address(url)
        try:
            added = await watch.add(self.store, self.clock.now(), what, url, every, collection=collection)
        except ValueError as error:
            raise Refused(str(error)) from None
        self.bump()
        return str(added["id"])

    async def remove_watch(self, watch_id: str) -> None:
        if not await watch.remove(self.store, watch_id):
            raise Refused("There is no such watch.", 404)
        self.watch_checks.pop(watch_id, None)
        self.bump()

    def check_watch(self, watch_id: str) -> None:
        if self.watch_checks.get(watch_id) == "running":
            raise Refused("That watch is being checked already.", 409)
        self.watch_checks[watch_id] = "running"
        self.bump()
        self._spawn(self._check(watch_id))

    async def _check(self, watch_id: str) -> None:
        try:
            kept = await self.store.get_routine("watch:" + watch_id)
            model = self.settings.models(kept["what"] if kept else "") or api.scripted_model("")
            run = await watch.run_watch(self.store, watch_id, model=model, clock=self.clock, sessions=self.sessions)
            self.watch_checks.pop(watch_id, None)
            if run is None:
                logger.info("watch %s was removed", watch_id)
        except Exception as error:  # the type only; the schedule goes on
            logger.warning("watch check failed: %s", type(error).__name__)
            self.watch_checks[watch_id] = type(error).__name__
        finally:
            if self.watch_checks.get(watch_id) == "running":
                del self.watch_checks[watch_id]
            self.bump()

    async def _watch_loop(self) -> None:
        """Due watches run while the screen is open, as under ``hydra watch``; they can never write."""

        while True:
            try:
                for entry in await watch.listing(self.store):
                    due = datetime.fromisoformat(entry["next_due"])
                    if due <= self.clock.now() and self.watch_checks.get(entry["id"]) != "running":
                        self.watch_checks[entry["id"]] = "running"
                        self.bump()
                        await self._check(entry["id"])
            except Exception as error:  # noqa: BLE001 - one bad poll must not end the schedule
                logger.warning("checking watches failed: %s", type(error).__name__)
            await asyncio.sleep(_WATCH_POLL_S)

    # -- collections -----------------------------------------------------------

    def start_collect(self, what: str, url: str, limit: int | None = None) -> str:
        what = what.strip()
        if not what or len(what) > 2000:
            raise Refused("Say what to collect, such as: books with title and price.")
        if limit is not None and limit < 1:
            raise Refused("The limit is at least 1.")
        url = self._address(url)
        run = self._new("collect", view.safe_goal(what), url, False)
        run.allow = _allow([url], [])
        run.task = asyncio.ensure_future(self._collect(run, what, url, limit))
        self.bump()
        return run.id

    async def _collect(self, run: Run, what: str, url: str, limit: int | None) -> None:
        # As ``hydra collect``: it reads only, and a wall stops it with the reason.
        model = self.settings.models(what) or api.scripted_model("")
        try:
            async with api.Hydra(model, store_path=self.path, allow=run.allow, sessions=self.sessions,
                                 on_event=self._on_event(run)) as hydra:
                found = await collect(hydra, what, url, limit=limit)
            run.collection = found
        except asyncio.CancelledError:
            run.error = "Stopped."
            raise
        except Exception as error:
            logger.exception("collecting failed")
            run.error = view.shown(redact_text(f"{type(error).__name__}: {error}"), 500)
        finally:
            run.state = "done"
            self.bump()

    def _collection_view(self, found: Collection) -> dict[str, Any]:
        return {
            "status": found.status, "reason": view.shown(found.reason, 500), "count": len(found.rows),
            "fields": [view.shown(f) for f in found.fields],
            "rows": [{"values": [view.shown(row["values"].get(f), 300) if row["values"].get(f) is not None else ""
                                 for f in found.fields],
                      "sources": [view.shown(row["sources"].get(f, ""), 500) for f in found.fields]}
                     for row in found.rows[:_ROWS_SHOWN]],
            "changes": {k: len(v) for k, v in found.changes.items()} if found.changes is not None else None,
            "requests": found.requests, "model_calls": found.model_calls, "seconds": found.seconds,
        }

    async def collections(self) -> list[dict[str, Any]]:
        entries = await self.store.list_records("collection:")
        entries.sort(key=lambda e: str(e["at"]), reverse=True)
        return [{"job": e["job"], "what": view.shown(e["what"]), "url": view.shown(e["url"], 500),
                 "status": e["status"], "reason": view.shown(e["reason"]), "count": e["count"], "at": e["at"]}
                for e in entries]

    async def _rows(self, job: str) -> tuple[dict[str, Any], Collection]:
        """A kept collection read back from the row store, as it was last collected."""

        entry = await self.store.get_routine("collection:" + job)
        if entry is None:
            raise Refused("There is no such collection.", 404)
        rows = []
        for record in await self.store.row_records(entry["site"], table=entry["table"]):
            values = dict(record.values)
            key = values.pop("_key", None)
            rows.append({"key": key.value if key else "", "sources": {},
                         "values": {n: thaw_json(v.value) for n, v in values.items()},
                         "read_at": {n: v.read_at.isoformat() for n, v in values.items()}})
        found = Collection(entry["status"], entry["reason"], "", list(entry["fields"]), rows, None, "", 0, 0, 0, 0.0)
        return entry, found

    async def collection(self, job: str) -> dict[str, Any]:
        entry, found = await self._rows(job)
        shown = self._collection_view(found)
        shown.update(what=view.shown(entry["what"]), url=view.shown(entry["url"], 500), at=entry["at"], job=job)
        for row, kept in zip(shown["rows"], found.rows):
            row["read_at"] = next(iter(kept["read_at"].values()), "")
        return shown

    async def export(self, job: str, kind: str) -> dict[str, str]:
        if kind not in ("csv", "json"):
            raise Refused("Export as csv or json.")
        _, found = await self._rows(job)
        return {"filename": f"collection-{job}.{kind}", "text": to_csv(found) if kind == "csv" else to_json(found)}

    # -- commands --------------------------------------------------------------

    async def commands(self) -> list[dict[str, Any]]:
        now = self.clock.now()
        found = []
        for site in sorted(await self.store.sites()):
            known = sorted(await self.store.capabilities_for_site(site), key=lambda c: c.name)
            if known:
                found.append({"site": view.shown(site), "commands": [view.command_view(c, now) for c in known]})
        return found

