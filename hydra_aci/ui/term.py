"""``hydra tui``: the same desk as ``hydra ui``, in a terminal.

Keyboard only by nature; nothing is said by colour alone (``NO_COLOR`` turns
colour off). As with ``hydra run``, nothing typed here approves: a program can
type into a terminal, so a yes is taken on the approval page the person's
browser opens. A "no", an answer to a question, and opening the sign-in window
are typed. Screen lines that did not change are not redrawn.

Text from sites and models has its control characters spelled out
(:func:`hydra_aci.ui.view.shown`), so it cannot move the cursor or redraw a card.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sys
import textwrap
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from .desk import Desk, Refused

__all__ = ["Screen", "Tui", "render"]

TABS = (("ask", "New goal"), ("history", "Runs"), ("watches", "Watches"), ("collections", "Collections"),
        ("commands", "Commands"))
# Marks any terminal font can draw, beside the word: nothing is said by colour or shape alone.
_STATUS = {"running": "~ working", "stopping": "~ stopping", "waiting": "! needs you", "verified": "+ verified",
           "complete": "+ complete", "done": "+ done", "partial": "! partly done", "unsure": "! unsure",
           "needs_confirmation": "! needs your yes", "needs_auth": "! needs sign-in",
           "needs_clarification": "! needs an answer", "blocked": "x blocked", "failed": "x failed",
           "error": "x error", "interrupted": "! interrupted", "stopped": "! stopped"}
_STYLES = {"title": "\x1b[1m", "dim": "\x1b[2m", "warn": "\x1b[1;33m", "bad": "\x1b[1;31m", "ok": "\x1b[32m",
           "accent": "\x1b[1;34m", "picked": "\x1b[7m"}

Line = tuple[str, str]  # (text, style)


def status_words(status: str) -> str:
    return _STATUS.get(status, "! " + status.replace("_", " "))


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 0 if unicodedata.combining(c) else 1 for c in text)


def clip(text: str, width: int) -> str:
    text = text.replace("\n", " ").replace("\t", " ")
    if _width(text) <= width:
        return text
    used, out = 0, []
    for c in text:
        used += _width(c)
        if used > width - 1:
            break
        out.append(c)
    return "".join(out) + "…"


def _wrap(text: str, width: int, indent: str = "") -> list[str]:
    lines: list[str] = []
    for part in text.split("\n"):
        lines += textwrap.wrap(part, width, initial_indent=indent, subsequent_indent=indent + "  ",
                               break_long_words=True, break_on_hyphens=False) or [indent]
    return lines


def _every(seconds: int) -> str:
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if seconds % size == 0:
            return f"{seconds // size} {unit}"
    return f"{seconds} s"


def _clock(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%H:%M") if iso else ""


def _when(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%d %b %H:%M") if iso else ""


@dataclass
class Screen:
    """What the terminal shows: the tab, the open item, the selection and any line being typed."""

    tab: str = "ask"
    open_id: str = ""  # a run or a collection
    selected: int = 0
    card: int = 0
    scroll: int = 0
    prompt: str = ""  # the label of the line being typed
    typed: str = ""
    message: str = ""
    help: bool = False


@dataclass
class Model:
    """The desk's data the screen is drawn from."""

    state: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    watches: list[dict[str, Any]] = field(default_factory=list)
    collections: list[dict[str, Any]] = field(default_factory=list)
    commands: list[dict[str, Any]] = field(default_factory=list)


def rows(screen: Screen, model: Model) -> list[tuple[str, Any]]:
    """What can be selected on this tab: ``(kind, item)`` in screen order."""

    if screen.open_id:
        return []
    live = model.state.get("runs", [])
    if screen.tab == "ask":
        return [("run", r) for r in live]
    if screen.tab == "history":
        return ([("pause", r) for r in model.history if r["pause"]] + [("run", r) for r in live]
                + [("run", r) for r in model.history if not r["pause"]])
    if screen.tab == "watches":
        return [("watch", w) for w in model.watches]
    if screen.tab == "collections":
        return [("collection", c) for c in model.collections]
    return [("command", c) for site in model.commands for c in site["commands"]]


def _card_lines(card: dict[str, Any], number: int, total: int, width: int, room: int) -> list[Line]:
    """The card in at most ``room`` lines: what to press is always shown, and a cut says so."""
    out: list[Line] = [(f"== NEEDS YOU ({number} of {total}) · {card['label']} · {card['site']} · open until "
                        f"{_clock(card['expires_at'])}", "warn")]
    if card["asked_by"]:
        out.append((f"  Asked by {card['asked_by']}, not by you", "bad"))
    out += [(line, "title") for line in _wrap(card["title"], width, "  ")]
    for text in (card["action"], card["question"]):
        if text:
            out += [(line, "") for line in _wrap(text, width, "  ")]
    for line in card["lines"]:
        was = f" (was {line['previous']})" if line["previous"] is not None else ""
        source = f"  [from {line['source']}]" if line["source"] else ""
        out += [(part, "") for part in _wrap(f"{line['label']}: {line['value']}{was}{source}", width, "    ")]
    said, out = out, []
    if card["kind"] == "approve":
        out.append(("  Nothing typed here can approve. Press o to approve or decline on the page in your browser,", ""))
        out.append(("  or d: don't do it (nothing is sent).", ""))
    elif card["kind"] == "question":
        if card["options"]:
            out.append(("  Choices: " + ", ".join(card["options"]), ""))
        out.append(("  t: type your answer · d: don't answer", ""))
    elif card["kind"] == "site":
        out.append((f"  w: open {card['site']} in a window to sign in or pass the check there · d: not now", ""))
    else:
        out.append(("  This step cannot be answered here. d: dismiss (nothing is sent).", ""))
    if card["note"] == "approval page open":
        out.append(("  … waiting for your answer on the page in your browser", "accent"))
    elif card["note"] == "window open":
        out.append(("  … the window is open: finish there", "accent"))
    if card["error"]:
        out += [(line, "bad") for line in _wrap("x " + card["error"], width, "  ")]
    if len(said) + len(out) > room:
        keep = max(1, room - len(out) - 1)
        more = "o shows the whole card in your browser" if card["kind"] == "approve" else "make the window taller"
        said = said[:keep] + [(f"  … {len(said) - keep} more lines: {more}", "warn")]
    return said + out


def _detail_lines(run: dict[str, Any], width: int) -> list[Line]:
    if not run:
        return [("Loading…", "dim")]
    out: list[Line] = []
    out += [(line, "title") for line in _wrap(run["goal"], width)]
    out.append((f"{status_words(run['status'])}  {run['url']}  {_when(run['started_at'])}"
                + (f"  asked by {run['asked_by']}" if run["asked_by"] else ""), ""))
    if run["error"]:
        out += [(line, "bad") for line in _wrap("x " + run["error"], width)]
    result = run.get("result")
    if result:
        out.append(("", ""))
        out.append(("Answer", "accent"))
        if result["text"]:
            out += [(line, "title") for line in _wrap(result["text"], width, "  ")]
        for value in result["values"]:
            holds = ("may be out of date" if value["freshness"] == "stale" else
                     f"holds until {_clock(value['fresh_until'])}" if value["fresh_until"] else "read once")
            out += [(line, "") for line in _wrap(
                f"{value['name']} = {value['value']}  (read {_clock(value['read_at'])} from "
                f"{value['url'] or 'your words'}, {holds})", width, "  ")]
        for cause in result["causes"]:
            out += [(line, "warn") for line in _wrap(f"! {cause['kind']}: {cause['detail']}", width, "  ")]
        if result["pauses"]:
            out.append(("  Waiting for you: press r to see the card again.", "warn"))
        cost = result["cost"]
        out.append((f"  {cost['model_calls']} model calls, {cost['input_tokens'] + cost['output_tokens']} tokens", "dim"))
    found = run.get("collection")
    if found:
        out.append(("", ""))
        out.append((f"Collected {found['count']} records ({found['status']}) {found['reason']}", "accent"))
        out += _table(found["fields"], [r["values"] for r in found["rows"]], width)
    if run.get("plan"):
        out.append(("", ""))
        out.append(("Plan", "accent"))
        for number, step in enumerate(run["plan"], 1):
            ran = "  (ran)" if step.get("ran") else ""
            effect = f"  [{step['effect']}]" if step.get("effect") else ""
            out += [(line, "") for line in
                    _wrap(f"{number}. {step['kind']}: {step['text']}{effect}{ran}", width, "  " * (step["depth"] + 1))]
    if run.get("values_read"):
        out.append(("", ""))
        out.append(("Values read", "accent"))
        for value in run["values_read"]:
            holds = f"holds until {_clock(value['holds_until'])}" if value["holds_until"] else "read once"
            read = f"read {_clock(value['read_at'])}" + (f" from {value['url']}" if value["url"] else "")
            out += [(line, "") for line in _wrap(f"{value['what']}: {value['preview']}  ({read}, {holds})", width, "  ")]
    if run.get("events"):
        out.append(("", ""))
        out.append(("Activity", "accent"))
        for event in run["events"]:
            out += [(line, "dim" if event["kind"] == "note" else "") for line in
                    _wrap(f"{_clock(event['at'])} {event['text']}", width, "  ")]
    return out


def _table(fields: list[str], found: list[list[str]], width: int) -> list[Line]:
    if not fields:
        return []
    each = max(8, (width - 2) // len(fields) - 2)
    def row(cells: list[str]) -> str:
        return "  " + "  ".join(clip(c, each).ljust(each) for c in cells)
    return [(row(fields), "title")] + [(row(cells), "") for cells in found]


def _body(screen: Screen, model: Model, width: int) -> tuple[list[Line], int]:
    """The tab's lines and the line of the selected item."""

    if screen.open_id:
        if screen.tab == "collections":
            found = model.detail
            if not found:
                return [("Loading…", "dim")], 0
            lines: list[Line] = [(found.get("what", ""), "title"),
                                 (f"{found['count']} records · {found['status']} · {found.get('url', '')}", "")]
            return lines + _table(found["fields"], [r["values"] for r in found["rows"]], width), 0
        return _detail_lines(model.detail, width), 0
    items = rows(screen, model)
    out: list[Line] = []
    at = 0
    if screen.tab == "ask":
        out.append(("What should Hydra do?  Press n and say it, then give the site.", "title"))
        if not items:
            out += [("", ""), ("  Nothing has run yet.", "dim"),
                    ("  Hydra shows its plan and every value with where it came from.", "dim"),
                    ("  It stops for you before money moves and before a new command's first use.", "dim"),
                    ("  Free steps that can be undone, like a basket add, go ahead.", "dim")]
        else:
            out.append(("", ""))
            out.append(("This session", "accent"))
    empty = {"history": "No runs yet.", "watches": "No watches. Press a to add one.",
             "collections": "No collections yet. Press a to collect records.",
             "commands": "No commands yet: Hydra keeps the ones it learns."}
    if screen.tab == "watches":
        out.append(("Watches only read. They run while this screen or `hydra watch` is running.", "dim"))
    if not items and screen.tab in empty:
        out.append(("  " + empty[screen.tab], "dim"))
    site = None
    for index, (kind, item) in enumerate(items):
        marker = "> " if index == screen.selected else "  "
        style = "picked" if index == screen.selected else ""
        if index == screen.selected:
            at = len(out)
        if kind == "command":
            owner = next(s["site"] for s in model.commands if item in s["commands"])
            if owner != site:
                site = owner
                out.append((owner, "accent"))
            effect = item["effect"] if item["changes"] else "reads"
            out.append((clip(f"{marker}{item['name']}({', '.join(item['params'])})  [{effect}] "
                             f"{item['state'] if item['usable'] else 'retired'} · {item['source']}", width), style))
        elif kind == "pause":
            out.append((clip(f"{marker}! waiting for you: {item['pause_label']} · {item['goal']}", width), style or "warn"))
        elif kind == "run":
            out.append((clip(f"{marker}{status_words(item['status'])}  {item['goal']}", width), style))
        elif kind == "watch":
            last = item["last"]
            state = "… checking" if item["checking"] else status_words(last["status"]) if last else "not checked yet"
            out.append((clip(f"{marker}{state}  {item['what']}  {item['url']}", width), style))
            out.append((clip(f"      every {_every(item['every_s'])} · next {_when(item['next_due'])}", width), "dim"))
            if last and last["changes"]:
                for change in last["changes"][:5]:
                    was = f" (was {change['was']})" if change["was"] is not None else ""
                    out.append((clip(f"      {change['kind']}: {change['name']} = {change['value']}{was}", width), ""))
            elif last and not last["first"]:
                out.append(("      nothing changed", "dim"))
        else:
            out.append((clip(f"{marker}{status_words(item['status'])}  {item['what']}  "
                             f"({item['count']} records, {item['url']})", width), style))
    return out, at


HELP = [
    "Keys", "  1-5  the tabs        arrows or k j  move        Enter  open        b or Esc  back",
    "  n    new goal        a  add a watch or collection", "  c    check a watch now    x  remove a watch",
    "  s    stop the open run    r  see a stopped run's card again    e  export the open collection",
    "  Cards: o approve in your browser · d don't · t answer · w sign-in window · Tab next card",
    "  q    quit",
    "  Nothing typed here approves anything. `hydra run` is the line-by-line form for screen readers.",
]


def render(screen: Screen, model: Model, width: int, height: int) -> list[Line]:
    """The whole screen as ``height`` lines of at most ``width`` columns."""

    state = model.state
    mode = "every change" if state.get("approvals") == "all" else "payments and first uses"
    model_name = "scripted plan" if state.get("scripted") else state.get("model") or "no model configured"
    tabs = "  ".join(f"[{i} {name}]" if key == screen.tab else f" {i} {name} " for i, (key, name) in
                     enumerate(TABS, 1))
    header: list[Line] = [(f"Hydra · asks before {mode} · {model_name}", "title"), (tabs, "accent"),
                          ("-" * width, "dim")]
    footer: list[Line] = [("-" * width, "dim")]
    if screen.prompt:
        footer.append((f"{screen.prompt}: {screen.typed}_  (Enter to accept, Esc to cancel)", "accent"))
    else:
        footer.append((screen.message or "? keys · q quit", "warn" if screen.message else "dim"))
    room = max(1, height - len(header) - len(footer))
    cards = state.get("cards", [])
    top: list[Line] = []
    if cards and not screen.help:
        index = screen.card % len(cards)
        top = _card_lines(cards[index], index + 1, len(cards), width, room - 1)
        top.append(("", ""))
    body, at = ([(line, "") for line in HELP], 0) if screen.help else _body(screen, model, width)
    space = max(0, room - len(top))
    if screen.open_id:
        screen.scroll = max(0, min(screen.scroll, max(0, len(body) - space)))
        start = screen.scroll
    else:
        start = max(0, min(at - space + 3, len(body) - space))
    shown_body = body[start:start + space]
    lines = header + top + shown_body
    lines += [("", "")] * (height - len(lines) - len(footer))
    return [(clip(text, width), style) for text, style in (lines + footer)[:height]]


class Tui:
    """Reads keys and draws the desk until the person quits."""

    def __init__(self, desk: Desk, *, out: TextIO | None = None, size: Callable[[], tuple[int, int]] | None = None,
                 color: bool | None = None) -> None:
        self.desk = desk
        self.out = out or sys.stdout
        self.size = size or (lambda: tuple(shutil.get_terminal_size((80, 24))))  # type: ignore[assignment, return-value]
        self.color = color if color is not None else not os.environ.get("NO_COLOR")
        self.screen = Screen()
        self.model = Model()
        self.done = False
        self._drawn: list[str] = []
        self._drawn_size = (0, 0)
        self._form: list[str] = []
        self._then: Callable[[str], Awaitable[None]] | None = None
        self._seen_cards: set[str] = set()

    # -- data ---------------------------------------------------------------

    async def refresh(self) -> None:
        self.model.state = self.desk.snapshot()
        screen, model = self.screen, self.model
        new = {c["pause"] for c in model.state["cards"]} - self._seen_cards
        if new:
            self._seen_cards |= new
            self.out.write("\a")  # the terminal's bell: a card needs you
        try:
            if screen.open_id and screen.tab == "collections":
                model.detail = await self.desk.collection(screen.open_id)
            elif screen.open_id:
                model.detail = await self.desk.detail(screen.open_id)
            elif screen.tab == "history":
                model.history = await self.desk.history()
            elif screen.tab == "watches":
                model.watches = await self.desk.watches()
            elif screen.tab == "collections":
                model.collections = await self.desk.collections()
            elif screen.tab == "commands":
                model.commands = await self.desk.commands()
        except Refused as refused:
            screen.message, screen.open_id = str(refused), ""
        count = len(rows(screen, model))
        screen.selected = max(0, min(screen.selected, count - 1))

    def draw(self) -> None:
        width, height = self.size()
        lines = render(self.screen, self.model, max(20, width - 1), max(8, height))
        out = []
        if (width, height) != self._drawn_size:
            self._drawn, self._drawn_size = [], (width, height)
            out.append("\x1b[2J")
        for number, (text, style) in enumerate(lines):
            line = f"{_STYLES[style]}{text}\x1b[0m" if self.color and style in _STYLES else text
            if number >= len(self._drawn) or self._drawn[number] != line:
                out.append(f"\x1b[{number + 1};1H{line}\x1b[K")
        self._drawn = [f"{_STYLES[s]}{t}\x1b[0m" if self.color and s in _STYLES else t for t, s in lines]
        if out:
            self.out.write("".join(out))
        self.out.flush()

    # -- keys ---------------------------------------------------------------

    def _ask(self, label: str, then: Callable[[str], Awaitable[None]]) -> None:
        self.screen.prompt, self.screen.typed, self._then = label, "", then

    async def key(self, key: str) -> None:
        screen = self.screen
        if screen.prompt:
            await self._typing(key)
            return
        screen.message = ""
        try:
            await self._command(key)
        except Refused as refused:
            screen.message = str(refused)

    async def _typing(self, key: str) -> None:
        screen = self.screen
        if key == "esc":
            screen.prompt, screen.typed, self._then = "", "", None
        elif key == "enter":
            then, typed = self._then, screen.typed
            screen.prompt, screen.typed, self._then = "", "", None
            if then is not None:
                try:
                    await then(typed)
                except Refused as refused:
                    screen.message = str(refused)
        elif key == "backspace":
            screen.typed = screen.typed[:-1]
        elif len(key) == 1 and key.isprintable() and len(screen.typed) < 2000:
            screen.typed += key

    def _card(self) -> dict[str, Any] | None:
        cards = self.model.state.get("cards", [])
        return cards[self.screen.card % len(cards)] if cards else None

    async def _command(self, key: str) -> None:
        screen = self.screen
        card = self._card()
        items = rows(screen, self.model)
        picked = items[screen.selected] if items else None
        if screen.help:
            screen.help = False
        elif key == "?":
            screen.help = True
        elif key == "q":
            running = any(r["state"] != "done" for r in self.model.state.get("runs", []))
            if running:
                self._ask("Runs are still going and will stop. Quit? y/n", self._quit)
            else:
                self.done = True
        elif key == "tab" and card:
            screen.card += 1
        elif key == "o" and card and card["kind"] == "approve":
            where = await self.desk.approve_in_browser(card["pause"], card["version"], card["digest"])
            screen.message = f"The card is open {where}. Answer it there."
        elif key == "d" and card:
            self.desk.answer(card["pause"], card["version"], card["digest"], "decline")
        elif key == "w" and card and card["kind"] == "site":
            await self.desk.sign_in(card["pause"], card["version"], card["digest"])
        elif key == "t" and card and card["kind"] == "question":
            async def answer(text: str, card: dict[str, Any] | None = card) -> None:
                assert card is not None
                if text.strip():
                    self.desk.answer(card["pause"], card["version"], card["digest"], "value", text)

            self._ask(card["question"] or "Your answer", answer)
        elif len(key) == 1 and key in "12345":
            screen.tab, screen.open_id, screen.selected = TABS[int(key) - 1][0], "", 0
            self.model.detail = {}
        elif key in ("up", "k"):
            if screen.open_id:
                screen.scroll -= 3
            else:
                screen.selected -= 1
        elif key in ("down", "j"):
            if screen.open_id:
                screen.scroll += 3
            else:
                screen.selected += 1
        elif key in ("b", "esc"):
            screen.open_id, self.model.detail, screen.scroll = "", {}, 0
        elif key == "n":
            screen.tab, screen.open_id = "ask", ""
            self._goal_form()
        elif key == "enter" and picked:
            kind, item = picked
            if kind == "run":
                self._open(item["id"])
            elif kind == "collection":
                screen.open_id, screen.scroll, self.model.detail = item["job"], 0, {}
            elif kind == "pause":
                self._open(await self.desk.resume(item["pause"]))
        elif key == "r" and screen.open_id:
            result = self.model.detail.get("result") or {}
            if result.get("pauses"):
                self._open(await self.desk.resume(result["pauses"][0]["id"]))
        elif key == "s" and screen.open_id and screen.tab != "collections":
            run_id = screen.open_id

            async def stop(text: str) -> None:
                if text.strip().lower() == "y":
                    await self.desk.stop(run_id)

            self._ask("Stop this run? Nothing more is sent. y/n", stop)
        elif key == "a" and screen.tab == "watches":
            self._watch_form()
        elif key == "a" and screen.tab == "collections":
            self._collect_form()
        elif key == "c" and picked and picked[0] == "watch":
            self.desk.check_watch(picked[1]["id"])
        elif key == "x" and picked and picked[0] == "watch":
            watch_id = str(picked[1]["id"])

            async def remove(text: str) -> None:
                if text.strip().lower() == "y":
                    await self.desk.remove_watch(watch_id)

            self._ask("Remove this watch and its results? y/n", remove)
        elif key == "e" and screen.open_id and screen.tab == "collections":
            job = screen.open_id

            async def export(path: str) -> None:
                path = path.strip()
                if not path.lower().endswith((".csv", ".json")):
                    raise Refused("Give a .csv or .json file name.")
                file = await self.desk.export(job, path.rsplit(".", 1)[1].lower())
                try:
                    with open(path, "x", encoding="utf-8") as out:  # never over a file that is there
                        out.write(file["text"])
                except OSError as error:
                    raise Refused(f"Could not write {path}: {type(error).__name__}.") from None
                self.screen.message = f"Written to {Path(path).resolve()}"

            self._ask("Export to file", export)

    async def _quit(self, text: str) -> None:
        self.done = text.strip().lower() == "y"

    def _open(self, run_id: str) -> None:
        self.screen.tab, self.screen.open_id, self.screen.scroll, self.model.detail = "history", run_id, 0, {}

    def _goal_form(self) -> None:
        async def goal(text: str) -> None:
            if not text.strip():
                return

            async def site(url: str) -> None:
                self._open(self.desk.start(text, url))

            self._ask("On which site", site)

        self._ask("What should Hydra do", goal)

    def _watch_form(self) -> None:
        async def what(words: str) -> None:
            async def site(url: str) -> None:
                async def every(interval: str) -> None:
                    await self.desk.add_watch(words, url, interval.strip() or "1h")
                    self.screen.message = "Watch added."

                self._ask("How often (90s, 15m, 1h, 2d; empty: 1h)", every)

            self._ask("Site", site)

        self._ask("What should Hydra check", what)

    def _collect_form(self) -> None:
        async def what(words: str) -> None:
            async def site(url: str) -> None:
                self._open(self.desk.start_collect(words, url))

            self._ask("Site", site)

        self._ask("Which records, with which fields", what)

    # -- the loop --------------------------------------------------------------

    async def run(self, keys: asyncio.Queue[str]) -> None:
        """Draw, then act on each key or change on the desk until the person quits."""

        revision = 0
        pending_key: asyncio.Task[str] | None = None
        while not self.done:
            revision = self.desk.revision
            await self.refresh()
            self.draw()
            pending_key = pending_key or asyncio.ensure_future(keys.get())
            changed = asyncio.ensure_future(self.desk.changed(revision, 1.0))
            done, _ = await asyncio.wait({pending_key, changed}, return_when=asyncio.FIRST_COMPLETED)
            if pending_key in done:  # one key, then the data again: the next key acts on what it shows
                await self.key(pending_key.result())
                pending_key = None
            changed.cancel()
        if pending_key is not None:
            pending_key.cancel()


def decode_keys(data: str) -> list[str]:
    """Terminal input as key names: arrows, Enter, Esc, Backspace, Tab, else the character."""

    names = {"\x1b[A": "up", "\x1b[B": "down", "\x1bOA": "up", "\x1bOB": "down"}
    keys: list[str] = []
    i = 0
    while i < len(data):
        if data[i] == "\x1b":
            if data[i:i + 3] in names:
                keys.append(names[data[i:i + 3]])
                i += 3
                continue
            if data[i:i + 2] in ("\x1b[", "\x1bO"):  # another sequence: skip it whole
                i += 2
                while i < len(data) and not data[i].isalpha() and data[i] != "~":
                    i += 1
                i += 1
                continue
            keys.append("esc")
        else:
            keys.append({"\r": "enter", "\n": "enter", "\x7f": "backspace", "\x08": "backspace",
                         "\t": "tab"}.get(data[i], data[i]))
        i += 1
    return keys


async def run_terminal(desk: Desk) -> int:
    """The full-screen terminal UI on this process's terminal (POSIX)."""

    if sys.platform == "win32":  # no termios there; a platform check, so type checkers on Windows agree
        print("error: hydra tui needs a Unix terminal; use hydra ui or hydra run", file=sys.stderr)
        return 2
    import termios
    import tty
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("error: hydra tui needs a terminal; use hydra run in scripts", file=sys.stderr)
        return 2
    loop = asyncio.get_running_loop()
    keys: asyncio.Queue[str] = asyncio.Queue()
    fd = sys.stdin.fileno()

    def read() -> None:
        data = os.read(fd, 4096).decode("utf-8", "replace")
        if not data:
            keys.put_nowait("q")
        for key in decode_keys(data):
            keys.put_nowait(key)

    saved = termios.tcgetattr(fd)
    sys.stdout.write("\x1b[?1049h\x1b[?25l")
    try:
        tty.setcbreak(fd)  # Ctrl-C still stops
        loop.add_reader(fd, read)
        await Tui(desk).run(keys)
    finally:
        with contextlib.suppress(Exception):
            loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
    return 0
