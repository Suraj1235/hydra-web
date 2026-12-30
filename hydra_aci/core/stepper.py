"""The step-by-step agent that takes over when the fast path fails, or checks what it read.

Why: a plan written before any page is seen takes the wrong row, column or page on a site
nobody has worked on. Here the model sees each page (its text and numbered elements) and
names one action at a time, so it can look for what was asked. It gets no new rights: the
page's request gate holds every change, each one is shown to the person and sent once, a
change that was sent is never sent again, and an answer is taken only when a page or the
goal states each of its values, or code computed it from figures they state.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import operator
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit

from .completion import confirmed_writes, unfilled, unmet_actions
from .contents import checked
from .decide.dates import find_dates
from .decide.intent import goal_intent
from .execute.base import body_leaves
from .listed import HOW, Listed
from .model.providers import ModelError
from .replay import compares, element_key, places, shape, taken
from .ports import (ActRequest, BoundArg, CapturedRequest, ElementCandidate, EventType, Page, Snapshot, StepRequest)
from .resolve.forms import _CONTINUE, _REVIEW_STEP
from .safety import GuardedRequest
from .safety.gate import is_antiforgery_name
from .safety.payload import Unreadable, read_body
from .schema import (ActionSummary, BudgetExhaustedError, Capability, CardLine, EffectEntry, EffectState, Evidence,
                      FreshnessClass, HumanStep, KernelUnit, Observation, PageState, ParamRef, PauseCard, PauseKind,
                      PauseReason, PauseState, Rung, SideEffect, SourcePolicy, SourceRef, TaskState, TimedValue,
                      Verb, WallKind, WallRecord, WriteOutcome, WriteState, RunStatus, StatusReport, jsonable, origin_of,
                      site_key)
from .surfaces.answer import typed_answer
from .truth.kinds import as_date, as_time, short_enough, times_in
from .write.forms import _DOUBT, _REFERENCE, _SUCCESS
from .write.quote import Quote, amounts, find_total
from .write.variants import check_variants
from .spine.ask import answer_for, open_card
from .spine.context import approve, checkpoint, emit, identity_of, keep_evidence, page_for, site_url
from .spine.forms import commit_capability, is_secret_field
from .spine.interfaces import Meter, SpineConfig, SpineDeps
from .spine.spine import Spine
from .spine.pauses import Pauses
from .spine.planning import bound_run
from .spine.recovery import Commands
from .spine.state import Cancelled, Claimed, RunState, Stop, Suspended
from .spine.unit_price import converted
from .spine.values import digest
from .spine.writes import Writes, approval_of

logger = logging.getLogger("hydra_aci.core.spine.stepper")

MAX_STEPS = 30
MAX_REFUSED = 3  # answers the check refuses, or replies that name no action
STEPS_AFTER_NO_SEND = 6  # after a "no" or an unconfirmed send, nothing more goes: a few steps to read what is asked
_KEPT_ACTS = frozenset({"click", "type", "select", "check", "goto", "back"})
_WENT = frozenset({"ok", "opened", "ok, Enter pressed"})
_NOTHING = ("error", "not opened", "not typed", "nothing to do", "not needed", "waited")
MAX_ELEMENTS = 150
TEXT_CHARS = 9_000
HISTORY = 20
_WRITES = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_UNSETTLED = frozenset({EffectState.ATTEMPTING, EffectState.UNCONFIRMED, EffectState.MISMATCH})
_AMBIGUOUS = frozenset({408, 409, 425, 429})
_NUMBERS = re.compile(r"(?<![\w.])\d{1,3}(?:[,'’ ]\d{3})+(?:\.\d+)?(?![\d])|\d+(?:\.\d+)?")
_COMMA_DECIMAL = re.compile(r"(?<![\d.,])(\d+),(\d{1,2})(?![\d.,])")
_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_SCALES = (1.0, 10.0, 100.0, 1000.0)  # "per 100 L", "ml per litre"
_IDENTIFYING = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|(?:\d[ ()./-]?){5,}")
_DATE_LIKE = re.compile(r"\d{4}-\d\d-\d\d|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}")
_TOTAL_FIELD = re.compile(r"(?i)(?:^|[.\[\]'\"])(?:grand_?|order_?)?total(?:_?amount|_?price)?[\]'\"]*$")
_TO_PAY = re.compile(r"(?i)\b(?:amount )?to pay(?: now)?(?=\s*:)")
_BASKET = frozenset({"basket", "cart", "trolley", "warenkorb", "panier", "carrito", "carrello"})


@dataclass(frozen=True)
class Outcome:
    """How stepping ended. ``answer`` holds only values that passed the check."""

    status: str  # "answered", "gave_up" or "unavailable" (the model or the page could not go on)
    answer: Mapping[str, Any] = field(default_factory=dict)
    computed: Mapping[str, str] = field(default_factory=dict)
    reason: str = ""
    url: str = ""


@dataclass(frozen=True)
class _Seen:
    url: str
    title: str
    state: PageState
    text: str
    elements: tuple[ElementCandidate, ...]
    lines: tuple[str, ...]  # how each element is shown to the model
    full: str = ""  # the page's text before it is cut for the model


def _folded(text: Any) -> str:
    return " ".join(str(text).split()).casefold()


def numbers_in(text: str) -> set[float]:
    found = {float(re.sub(r"[,'’ ]", "", n)) for n in _NUMBERS.findall(text)}
    found |= {float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)}
    return found | {float(f"{a}.{b}") for a, b in _COMMA_DECIMAL.findall(text)}


def computed_value(expression: str, stated: set[float]) -> float | None:
    """The value of an arithmetic expression over figures a page or the goal states; else None."""

    used: list[float] = []

    def walk(node: ast.AST) -> float:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            figure = float(node.value)
            used.append(figure)
            if figure not in stated and figure not in _SCALES:
                raise ValueError("a figure nothing states")
            return figure
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            return float(_OPERATORS[type(node.op)](walk(node.left), walk(node.right)))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -walk(node.operand)
        raise ValueError("only + - * / and figures")

    if len(expression) > 400:
        return None
    try:
        value = walk(ast.parse(expression.replace(",", "").strip(), mode="eval").body)
    except (ValueError, SyntaxError, ZeroDivisionError, RecursionError):
        return None
    # twelve figures: the float noise goes (0.1 + 0.2) and a small unit price stays (0.085)
    return float(f"{value:.12g}") if any(u in stated for u in used) else None


def stated_dates(seen: str, today: date) -> set[str]:
    out = set(re.findall(r"\d{4}-\d\d-\d\d", seen))
    for line in seen.splitlines():
        if re.search(r"\d|today|tomorrow|yesterday|day\b", line, re.IGNORECASE):
            for mention in find_dates(line[:400], today):
                out.add(mention.value.isoformat())
                if mention.end_value:
                    out.add(mention.end_value.isoformat())
    return out


def checked_value(name: str, kind: str, value: Any, expression: str | None, seen: str,
                  today: date) -> tuple[Any, str]:
    """The value of one answer field as it may be reported, and why not when it may not."""

    if kind == "boolean":
        lowered = str(value).strip().lower()
        if lowered in ("true", "false", "yes", "no"):
            return lowered in ("true", "yes"), ""
        return None, f"{name} must be true or false"
    if kind in ("number", "integer"):
        if expression:
            result = computed_value(str(expression), numbers_in(seen) | converted(seen))
            if result is None:
                return None, f"{name}: the arithmetic uses figures you did not see, or is not arithmetic"
            return int(result) if result.is_integer() else result, ""
        if isinstance(value, bool) or not re.fullmatch(r"\s*-?[\d,'’ ]+(?:\.\d+)?\s*", str(value)):
            return None, f"{name} must be a number"
        number = float(re.sub(r"[,'’ ]", "", str(value)))
        # a small whole number can be a count of what was seen ("three times a day", four rows)
        if abs(number) not in numbers_in(seen) and not (number.is_integer() and 0 <= number <= 31):
            return None, f'{name}={value} is on no page you saw; give the arithmetic in "computed" if you worked it out'
        return int(number) if number.is_integer() else number, ""
    if kind == "date":
        found = as_date(value, today)
        if found is None:
            return None, f"{name} must be one date, as YYYY-MM-DD"
        if found not in stated_dates(seen, today):
            return None, f"{name}={found}: no page you saw states that date"
        return found, ""
    if kind == "time":
        moment = as_time(value)
        if moment is None:
            return None, f"{name} must be one time, as HH:MM"
        if moment not in times_in(seen):
            return None, f"{name}={moment}: no page you saw states that time"
        return moment, ""
    if kind == "array":
        if not isinstance(value, list):
            return None, f"{name} must be a list"
        shown = _folded(seen)
        figures = numbers_in(seen)
        for entry in value:
            for cell in (entry.values() if isinstance(entry, Mapping) else [entry]):
                if isinstance(cell, str) and _folded(cell) not in shown and not _words_seen(cell, shown):
                    return None, f"{name}: {cell!r} is on no page you saw"
                if isinstance(cell, (int, float)) and not isinstance(cell, bool) and abs(cell) not in figures \
                        and not (float(cell).is_integer() and 0 <= cell <= 31):
                    return None, f"{name}: {cell} is on no page you saw"
        return value, ""
    text = str(value).strip() if value is not None else ""
    if not text:
        return None, f"{name} is empty"
    if not short_enough(name, text):
        return None, f"{name} must hold only that value, not a paragraph"
    shown = _folded(seen)
    if name != "answer" and len(text) <= 160 and _folded(text) not in shown and not _words_seen(text, shown):
        return None, f"{name}={text!r} is on no page you saw"
    return text, ""


def _words_seen(text: str, shown: str) -> bool:
    words = re.findall(r"\w+", _folded(text))
    return bool(words) and all(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", shown) for w in words)


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def basket_add(effect: SideEffect, label: str, url: str) -> bool:
    """A step that puts something in a basket: it can be taken out again and moves no money.

    Reversible alone does not say so: it is also the class of every change no word list knows.
    """

    words = set(_words(f"{label} {urlsplit(url).path}"))
    if words & {"addtocart", "addtobasket"}:
        words |= {"add", "cart"}
    return effect is SideEffect.REVERSIBLE and "add" in words and bool(words & _BASKET)


def basket_line(basket: str, source: str, earlier: str) -> str | None:
    """The line of a basket page that shows the thing whose page the button was pressed on.

    The thing is that page's one main heading; its line must give a figure of its own (how many,
    or the price) and must not have stood in the basket before.
    """

    def headings(text: str) -> list[str]:
        return [line.strip()[2:] for line in text.splitlines() if line.strip().startswith("# ")]

    shared = {tuple(_words(h)) for h in headings(basket)}
    named = [_words(h) for h in headings(source) if tuple(_words(h)) not in shared]
    if len(named) != 1 or len(named[0]) < 2:
        return None
    name = f" {' '.join(named[0])} "
    for line in basket.splitlines():
        spoken = f" {' '.join(_words(line))} "
        if name in spoken and not line.strip().startswith("#") and re.search(r"\d", spoken.replace(name, " ", 1)) \
                and line.strip() not in earlier:
            return line.strip()
    return None


def card_total(source: str, fields: Mapping[str, Any], ticked: bool) -> tuple[float, str] | None:
    """The total the person is shown: the page's total line, else what the request itself states.

    A ticked box may add to what is sent, so then only the page's own "to pay" line counts; with no
    box ticked the request's total is taken, when the page states that amount.
    """

    if found := find_total(source):
        return found
    if ticked:
        return find_total(_TO_PAY.sub("total", source))
    for path, value in fields.items():
        if _TOTAL_FIELD.search(path) and re.fullmatch(r"\d+(\.\d{1,2})?", str(value)):
            currencies = {c for stated, c in amounts(source) if abs(stated - float(value)) < 0.005}
            if len(currencies) == 1:
                return float(value), currencies.pop()
    return None


def invented(value: str, known: str) -> str | None:
    """A phone number, postcode, account or address in ``value`` that neither the task nor a page holds."""

    shown = _folded(known)
    digits = re.sub(r"[ ()./-]", "", shown)
    for found in _IDENTIFYING.findall(_DATE_LIKE.sub(" ", value)) + _IDENTIFYING.findall(value):
        if "@" in found:
            if _folded(found) not in shown:
                return found
        elif not _DATE_LIKE.search(found) and re.sub(r"[ ()./-]", "", found) not in digits:
            return found.strip()
    return None


class Stepper:
    def __init__(self, deps: SpineDeps, config: SpineConfig, state: RunState, commands: Commands, writes: Writes,
                 pauses: Pauses) -> None:
        self.deps, self.config, self.state = deps, config, state
        self.commands, self.writes, self.pauses = commands, writes, pauses
        saved = state.journal.get("stepper") or {}
        self.history: list[str] = list(saved.get("history", []))
        self.memory: list[str] = list(saved.get("memory", []))
        self.pages_seen: list[str] = list(saved.get("seen", []))
        self.listed = Listed(saved.get("listed", []))
        self.read_only = False
        self._elements: tuple[ElementCandidate, ...] = ()
        self._before: tuple[str, frozenset[tuple[str, str]]] = ("", frozenset())
        self._rows: Mapping[str, str] = {}
        self._walls = 0
        self._route: list[dict[str, Any]] | None = None  # the way to the answer, kept when it can be taken again
        self._texts: list[str] = []  # the page seen after each step of the route

    # --- what is known ---------------------------------------------------------------

    @property
    def today(self) -> date:
        return getattr(self.state.inputs, "today", None) or self.deps.clock.now().astimezone().date()

    def _known(self) -> str:
        """Everything a value may come from: the person's words and what the pages showed."""

        today = self.today
        stated = f"{self.state.goal}\n{self.state.options.notes}\n{today.isoformat()} " \
                 f"{(today + timedelta(days=1)).isoformat()}"
        return "\n".join([stated, *self.pages_seen])

    def _task(self, fields: Sequence[tuple[str, str]]) -> str:
        lines = [self.state.options.notes, self.state.goal]
        if fields:
            lines.append("Answer with these fields: " + ", ".join(f"{n} ({t})" for n, t in fields) + ".")
        elif not self.state.options.notes:
            lines.append('Answer as {"answer": "..."}, or {} when the task only asks you to do something.')
        return "\n".join(line for line in lines if line)

    # --- the loop --------------------------------------------------------------------

    async def run(self, node_id: str, meter: Meter, *, fields: Sequence[tuple[str, str]], read_only: bool,
                  start: str | None, proposed: Mapping[str, Any] | None = None) -> Outcome:
        state = self.state
        self.read_only = read_only
        assert state.site is not None
        page = await page_for(self.deps, state, state.site, identity_of(state, None))
        if page is None:
            return Outcome("unavailable", reason="there is no page to work on")
        if start and await page.url() != start:
            await page.goto(start)
        opened = start or await page.url()
        # a page of one record (digits in its address) may be another record next time: no route starts there
        if not self.history and not state.writes and (opened == state.target or not re.search(r"\d", urlsplit(opened).path)):
            self._route = [{"act": "open", "url": opened}]
        notes: list[str] = []
        if proposed is not None:  # not shown until the model has its own reading: it would only agree
            notes.append("Look at the site and reply done with the right answer.")
        elif state.dropped or state.writes:
            earlier = [*state.dropped, *(f"a change was {w.state.value}: {w.detail}" for w in state.writes.values())]
            notes.append("A faster method stopped: " + "; ".join(dict.fromkeys(earlier))[:600])
        refused = 0
        nagged = compared = False
        last = MAX_STEPS
        for step in range(len(self.history) + 1, MAX_STEPS + 1):
            if any(w.state is WriteState.DECLINED or w.state is WriteState.UNCONFIRMED
                   and not self._undoable(w.intent_id) for w in state.writes.values()):
                last = min(last, step + STEPS_AFTER_NO_SEND)
            if step > last:
                break
            if len(self.history) > 4 and len({h.split(". ", 1)[-1] for h in self.history[-5:]}) == 1:
                return Outcome("unavailable", reason="the same step changed nothing five times")
            if await self.deps.kernel.state_of(KernelUnit.TASK, state.task.id) == TaskState.CANCELLED:
                raise Cancelled()
            if meter.remaining_seconds() <= 0:
                return Outcome("unavailable", reason="out of time")
            looked = await self._look(page, node_id, meter)
            if looked[1] is None:
                return Outcome("unavailable", reason=looked[2])
            page, seen = looked[0], looked[1]
            if not self._on_task(seen.url):  # a redirect left the task's sites: that page is never shown to the model
                self.history.append(f"{step}. the page left for a site the task does not name; went back")
                await page.goto(state.target or site_url(state, state.site))
                continue
            self._mark(seen)
            try:
                state.lane_steps += 1
                bound_run(state)
                meter.charge_model_call("choose", step=f"step[{step}]")
                shown = (f"URL: {seen.url}\nTITLE: {seen.title}\nTEXT:\n{seen.text}\n\nELEMENTS:\n"
                         + ("\n".join(seen.lines) or "(none)"))
                reply = await self.deps.model.step(StepRequest(  # type: ignore[attr-defined]
                    task=self._task(fields), page=shown, history=tuple(self.history[-HISTORY:]),
                    memory=tuple(self.memory[-12:]), notes=tuple(notes)), today=self.today)
            except BudgetExhaustedError as spent:
                return Outcome("unavailable", reason=str(spent))
            except ModelError as error:
                logger.warning("the step call failed: %s", error)
                return Outcome("unavailable", reason="the model did not answer")
            state.add_usage(reply.usage)
            notes = []
            action = dict(reply.action)
            name = str(action.get("action"))
            if action.get("memory"):
                self.memory.append(str(action["memory"])[:1000])
            await emit(self.deps, state, EventType.STEP, f"step {step}: {name}", node=node_id, decision="step")
            if name == "give_up":
                return Outcome("gave_up", reason=str(action.get("reason") or "not found")[:300], url=seen.url)
            if name == "done":
                answer, computed, problems = self._checked(action, fields)
                missing = [] if nagged or self.read_only else unmet_actions(state.goal, confirmed_writes(state))
                if missing:  # asked once: a condition in the goal may say not to act
                    nagged = True
                    problems.append(f"{'; '.join(missing)}. If the task says to act, do it now; if its condition "
                                    "says not to, reply done again")
                if not problems and proposed is not None and not compared and answer != dict(proposed):
                    compared = True  # two readings differ: one more look decides between them
                    self.history.append(f"{step}. done -> {json.dumps(answer, default=str)}"[:500])
                    notes.append("A second method read " + json.dumps(proposed, ensure_ascii=False, default=str)
                                 + " and you read " + json.dumps(answer, ensure_ascii=False, default=str)
                                 + ". One is wrong. Compare each with the page and the task's exact words, look at "
                                   "more of the site if needed, and reply done with the right answer.")
                    continue
                if not problems:
                    self._keep(fields, answer, computed)
                    return Outcome("answered", answer, computed, url=seen.url)
                refused += 1
                self.history.append(f"{step}. done -> not accepted: {'; '.join(problems)}"[:500])
                if refused > MAX_REFUSED:
                    return Outcome("gave_up", answer, computed, reason="; ".join(problems)[:300], url=seen.url)
                notes.append("Your answer was not accepted: " + "; ".join(problems))
                continue
            key = self._key_of(action)
            try:
                label, outcome = await self._act(page, seen, action, node_id, meter)
            except (Suspended, Cancelled):
                self._save()
                raise
            except Exception as error:  # a browser error is told to the model, never taken as success
                logger.warning("step %s failed: %s", name, type(error).__name__)
                label, outcome = name, f"error: {str(error).splitlines()[0][:160] if str(error) else error!r}"
            self._step_taken(name, action, key, outcome)
            line = f"{step}. {label} -> {outcome} (now at {await page.url()})"
            self.history.append(line[:600])
            if len(self.history) > 1 and self.history[-2].split(". ", 1)[-1] == line.split(". ", 1)[-1]:
                notes.append("You have now done the same thing twice in a row. Do something different.")
            self._save()
        return Outcome("unavailable", reason=f"used its {last} steps")

    async def _look(self, page: Page, node_id: str, meter: Meter) -> tuple[Page, _Seen | None, str]:
        """The page as it is now, once any wall on it is passed; None and why when a wall stays."""

        state = self.state
        assert state.site is not None
        while True:
            seen = await self._observe(page)
            if seen.state not in (PageState.LOGIN, PageState.WALL):
                return page, seen, ""
            self._walls += 1
            kind = WallKind.SIGN_IN if seen.state is PageState.LOGIN else WallKind.INTERACTIVE_CHECK
            if self._walls > 2:
                return page, None, f"the site's {kind.value} wall did not clear"
            await self.commands.wall(state, f"step-wall[{self._walls}]", node_id, meter, "the step-by-step agent",
                                     WallRecord(site=state.site, kind=kind, url=seen.url, at=self.deps.clock.now()))
            # signed in now: the goal's own link again, not the sign-in page the site sent us to
            signing = re.search(r"log-?in|sign-?in|session|auth", urlsplit(seen.url).path, re.IGNORECASE)
            page = await self._reopen(page, site_url(state, state.site) if signing else seen.url)

    # --- the way, kept to be taken again ------------------------------------------------

    def _mark(self, seen: _Seen) -> None:
        if self._route is not None:
            self._route[-1]["page"] = shape(seen.full, self.today)
            self._texts[len(self._route) - 1:] = [seen.full]

    def _keys(self) -> list[list[str]]:
        return [element_key(e.descriptor.role, e.descriptor.name or "", self._rows.get(e.handle, ""),
                            e.descriptor.target or "") for e in self._elements]

    def _key_of(self, action: Mapping[str, Any]) -> list[str] | None:
        """What names the element an action uses, when no other element of the page answers to it."""

        try:
            number = int(action["index"])
        except (KeyError, TypeError, ValueError):
            return None
        keys = self._keys()
        if not 1 <= number <= len(keys) or keys.count(keys[number - 1]) != 1:
            return None
        return keys[number - 1]

    def _step_taken(self, name: str, action: Mapping[str, Any], key: list[str] | None, outcome: str) -> None:
        if self._route is None or name not in _KEPT_ACTS or outcome.startswith(_NOTHING):
            return
        url = str(action.get("url") or "")
        lost = outcome not in _WENT or (name == "goto" and re.search(r"\d", urlsplit(url).path) is not None) \
            or (name not in ("goto", "back") and key is None)
        if lost:  # a change, a failure, or a step that could mean something else next time
            self._route = None
            return
        kept = {k: action[k] for k in ("text", "value", "checked", "submit", "url") if k in action}
        self._route.append({"act": name, "key": key, **kept})

    def _keep(self, fields: Sequence[tuple[str, str]], answer: Mapping[str, Any],
              computed: Mapping[str, str]) -> None:
        """Keep the way and each value's place, when a later visit can find them again with no model."""

        if self._route is None or computed or self.state.writes or compares(self.state.goal) or not fields \
                or any(kind in ("array", "boolean") for _, kind in fields):
            return
        found = places(self._texts, fields, answer, self.today)
        if found is not None:
            self.state.trail = {"steps": self._route, "fields": found}
        else:
            logger.info("the way is not kept: a value has no single place on the pages seen")

    async def replay(self, trail: Mapping[str, Any], node_id: str, meter: Meter) -> Outcome:
        """Take a kept way again and read each value where it was; "gave_up" as soon as anything differs."""

        state = self.state
        self.read_only = True
        assert state.site is not None
        page = await page_for(self.deps, state, state.site, identity_of(state, None))
        if page is None:
            return Outcome("unavailable", reason="there is no page to work on")
        url = str(trail["steps"][0]["url"])
        if not self._on_task(url):
            return Outcome("gave_up", reason="the way starts on another site")
        if await page.url() != url:
            await page.goto(url)
        texts: list[str] = []
        seen: _Seen | None = None
        for number, step in enumerate(trail["steps"]):
            if await self.deps.kernel.state_of(KernelUnit.TASK, state.task.id) == TaskState.CANCELLED:
                raise Cancelled()
            if seen is not None:
                action = {"action": step["act"], **{k: v for k, v in step.items() if k not in ("act", "key", "page")}}
                if step["key"] is not None:
                    keys = self._keys()
                    if keys.count(step["key"]) != 1:
                        return Outcome("gave_up", reason="an element on the way is not there, or not alone")
                    action["index"] = keys.index(step["key"]) + 1
                label, outcome = await self._act(page, seen, action, node_id, meter)
                await emit(self.deps, state, EventType.STEP, f"again: {label}", node=node_id, decision="step")
                if outcome not in _WENT:
                    return Outcome("gave_up", reason="a step on the way did not go as before")
            page, found, why = await self._look(page, node_id, meter)
            if found is None:
                return Outcome("unavailable", reason=why)
            seen = found
            if not self._on_task(seen.url) or shape(seen.full, self.today) != step["page"]:
                return Outcome("gave_up", reason=f"page {number + 1} of the way reads differently")
            texts.append(seen.full)
        answer: dict[str, Any] = {}
        for name, at in trail["fields"].items():
            value, why = checked_value(name, at["kind"], taken(texts, at, self.today), None, self._known(),
                                       self.today)
            if why or value is None:
                return Outcome("gave_up", reason=why or f"{name} is not where it was")
            answer[name] = value
        assert seen is not None
        return Outcome("answered", answer, url=seen.url)

    async def _reopen(self, page: Page, url: str) -> Page:
        """A new page of the site, under the person's session if the wall was a sign-in."""

        state = self.state
        assert state.site is not None
        state.pages = {key: p for key, p in state.pages.items() if p is not page}
        await page.close()
        found = await page_for(self.deps, state, state.site, identity_of(state, None))
        assert found is not None
        await found.goto(url)
        return found

    def _save(self) -> None:
        self.state.journal.record("stepper", kind="stepper", history=self.history[-HISTORY:],
                                  memory=self.memory[-12:], seen=[t[:4000] for t in self.pages_seen[-8:]],
                                  listed=self.listed.entries[-40:])

    def _undoable(self, intent_id: str) -> bool:
        return self.state.journal.get(f"undoable:{intent_id}") is not None

    def _checked(self, action: Mapping[str, Any], fields: Sequence[tuple[str, str]]) \
            -> tuple[dict[str, Any], dict[str, str], list[str]]:
        given = action.get("answer")
        computed = action.get("computed") if isinstance(action.get("computed"), Mapping) else {}
        assert isinstance(computed, Mapping)
        if not fields:
            if isinstance(given, Mapping):
                return {str(k): v for k, v in given.items()}, {}, []
            return ({"answer": str(given)} if given else {}), {}, []
        if not isinstance(given, Mapping):
            return {}, {}, ["answer must be a JSON object with the asked fields"]
        answer: dict[str, Any] = {}
        problems: list[str] = []
        used: dict[str, str] = {}
        seen = self._known()
        for name, kind in fields:
            expression = computed.get(name)
            if given.get(name) is None and not expression:
                problems.append(f"the answer has no {name}")
                continue
            if kind in ("number", "integer") and isinstance(expression, Mapping):
                value, expression, why = self.listed.total(expression)
                why = why and f"{name}: {why}"
            elif kind in ("number", "integer") and expression and self.listed.hand_sum_of_rows(str(expression)):
                value, why = None, f"{name}: you added listed rows by hand; {HOW}"
            else:
                value, why = checked_value(name, kind, given.get(name), str(expression) if expression else None,
                                           seen, self.today)
                if why and expression and self.listed.entries:
                    why += f". For a total over listed rows, {HOW}"
            if why:
                problems.append(why)
                continue
            answer[name] = value
            if expression:
                used[name] = str(expression)
        return answer, used, problems

    # --- seeing ----------------------------------------------------------------------

    async def _observe(self, page: Page) -> _Seen:
        await page.settle()
        snapshot = await page.snapshot()
        text = snapshot.text
        read = getattr(page, "read_text", None)
        if read is not None:
            text = await read(max_chars=TEXT_CHARS * 2) or text
        elements = await self._listed(page, snapshot)
        self._elements = elements
        context = getattr(page, "record_texts", None)
        rows: Mapping[str, str] = {}
        if context is not None:
            rows = await context([e.handle for e in elements if e.descriptor.role in ("button", "link")])
        self._rows = rows
        url, before = self._before
        lines: list[str] = []
        values: list[str] = []
        for index, element in enumerate(elements, 1):
            d = element.descriptor
            parts = [f'[{index}] {d.role} "{(d.name or "")[:90]}"']
            value = element.value
            if is_secret_field(element):
                value = "(hidden)" if value else ""
            if value:
                parts.append(f'value="{str(value)[:80]}"')
                values.append(str(value))
            if d.target:
                parts.append(f'href="{d.target[:90]}"')
            if d.role in ("combobox", "listbox") and (select := getattr(page, "select_options", None)) is not None:
                options = [label for _, label in await select(element.handle)]
                if options:
                    parts.append("options=" + json.dumps(options[:30], ensure_ascii=False))
                    values += options
            row = " ".join(rows.get(element.handle, "").split())
            if row and row != d.name:
                parts.append(f'in "{row[:140]}"')
            if not element.enabled:
                parts.append("(disabled)")
            if url == snapshot.url and (d.role, d.name or "") not in before:
                parts.append("(new)")
            lines.append(" ".join(parts))
        self._before = (snapshot.url, frozenset((e.descriptor.role, e.descriptor.name or "") for e in elements))
        stated = "\n".join([snapshot.url, snapshot.title, text, *(e.descriptor.name or "" for e in elements),
                            *values])
        if not self.pages_seen or self.pages_seen[-1] != stated:
            self.pages_seen.append(stated)
        full = text
        self.listed.see(snapshot.url, full,
                        [urljoin(snapshot.url, e.descriptor.target) for e in elements
                         if e.descriptor.role == "link" and e.descriptor.target],
                        [e.descriptor.name or "" for e in elements if e.descriptor.role == "button"],
                        len(full) >= TEXT_CHARS * 2)
        if len(text) > TEXT_CHARS:
            text = text[:TEXT_CHARS] + "\n(the rest of the page is cut off; use a filter or a next-page link)"
        return _Seen(snapshot.url, snapshot.title, snapshot.state, text, elements, tuple(lines), full)

    @staticmethod
    async def _listed(page: Page, snapshot: Snapshot) -> tuple[ElementCandidate, ...]:
        """Every visible control of the page, not only those on screen."""

        items = getattr(page, "items", None)
        if items is None:
            return tuple(e for e in snapshot.elements if e.visible)[:MAX_ELEMENTS]
        found = await items(viewport=False, structural=False)
        return tuple(
            ElementCandidate(handle=i.handle, descriptor=i.descriptor, visible=True,
                             enabled=bool(i.state.get("enabled", True)),
                             value=(("checked" if i.state.get("checked") else "unchecked")
                                    if "checked" in i.state else i.state.get("value")))
            for i in found if i.interactive and i.state.get("visible", True))[:MAX_ELEMENTS]

    # --- acting ----------------------------------------------------------------------

    def _element(self, index: Any) -> ElementCandidate:
        number = int(index)
        if not 1 <= number <= len(self._elements):
            raise ValueError(f"there is no element {number}")
        return self._elements[number - 1]

    async def _act(self, page: Page, seen: _Seen, action: Mapping[str, Any], node_id: str,
                   meter: Meter) -> tuple[str, str]:
        name = str(action.get("action"))
        if name == "wait":
            await asyncio.sleep(min(float(action.get("seconds") or 2), 5.0))
            return "wait", "waited"
        if name == "ask_person":
            return "ask_person", "not needed: press the button, and Hydra asks the person before anything is sent"
        if name == "scroll":
            return "scroll", "not needed: the text and elements cover the whole page"
        meter.charge_step()
        before = {r.id for r in await page.captured_requests()}
        if name == "goto":
            target = urljoin(seen.url, str(action.get("url") or ""))
            if not self._on_task(target):
                return f"goto {target[:200]}", "not opened: the task does not name that site"
            await page.goto(target)
            return f"goto {target[:200]}", await self._held(page, before, None, "", node_id, meter) or "opened"
        if name == "back":
            report = await page.act(HumanStep(verb=Verb.BACK), None)
            return "back", "ok" if report.performed else report.detail[:200]
        element = self._element(action.get("index"))
        d = element.descriptor
        label = f'{name} [{action.get("index")}] {d.role} "{(d.name or "")[:80]}"'
        if d.target and not self._on_task(urljoin(seen.url, d.target)):  # a link or a form of another site
            return label, "not opened: it leaves for a site the task does not name"
        if name == "click":
            return label, await self._press(page, element, before, node_id, meter)
        if name == "type":
            if is_secret_field(element):
                return label, "not typed: Hydra signs in itself; never type a password or code"
            text = str(action.get("text", ""))
            label = f"{label} {text[:80]!r}"
            if foreign := invented(text, self._known()):
                return label, (f"not typed: {foreign!r} is neither in the task nor on any page you saw. "
                               "Never invent a value; find it, or give_up and name what is missing")
            step = HumanStep(verb=Verb.TYPE, target=d, value=ParamRef(name="value"))
            report = await page.act(step, element.handle, value=text)
            if not report.performed:
                return label, report.detail[:200]
            if action.get("submit") and (enter := getattr(page, "press_enter", None)) is not None:
                await enter(element.handle)
                await page.settle()
                return label, await self._held(page, before, element, "Enter", node_id, meter) or "ok, Enter pressed"
            return label, "ok"
        if name in ("select", "check"):
            if name == "select":
                wanted = str(action.get("value", ""))
            else:
                wanted = "true" if action.get("checked", True) not in (False, "false") else "false"
                if d.role in ("checkbox", "radio", "switch") and element.value == (
                        "checked" if wanted == "true" else "unchecked"):
                    return label, "nothing to do: it is already " + str(element.value)
            label = f"{label} {wanted[:80]!r}"
            report = await page.act(HumanStep(verb=Verb.CHOOSE, target=d, value=ParamRef(name="value")),
                                    element.handle, value=wanted)
            await page.settle()
            held = await self._held(page, before, element, d.name or "", node_id, meter)
            return label, held or ("ok" if report.performed else report.detail[:200])
        return name, "unknown action"

    def _on_task(self, url: str) -> bool:
        """A site the person's words name. Page text and links can name any other, which is never opened (SAF-44):
        following one would let a page steer this agent, or carry what it has read to someone else."""

        state = self.state
        named = (state.target or "", site_url(state, state.site or ""), *state.others)
        return urlsplit(url).scheme in ("http", "https") and site_key(url) in {site_key(u) for u in named if u}

    async def _press(self, page: Page, element: ElementCandidate, before: set[str], node_id: str,
                     meter: Meter) -> str:
        d = element.descriptor
        if not self.read_only and hasattr(page, "allow_dialog"):
            page.allow_dialog = True  # "are you sure?": the gate still holds whatever the yes would send
        try:
            report = await page.act(HumanStep(verb=Verb.CLICK, target=d), element.handle)
            await page.settle()
        finally:
            if hasattr(page, "allow_dialog"):
                page.allow_dialog = False
        held = await self._held(page, before, element, d.name or "", node_id, meter)
        if held:
            return held
        return "ok" if report.performed else report.detail[:200]

    async def _held(self, page: Page, before: set[str], element: ElementCandidate | None, label: str,
                    node_id: str, meter: Meter) -> str:
        """What became of a change the last act tried to send; "" when it tried none."""

        new = [r for r in await page.captured_requests() if r.id not in before and r.held]
        documents = [r for r in new if r.resource_type == "document"]
        here = urlsplit(await page.url()).netloc
        changes = documents or [r for r in new if r.method.upper() in _WRITES and urlsplit(r.url).netloc == here
                                and r.resource_type not in ("ping", "beacon", "websocket")]
        if not changes:
            return ""
        if element is None:
            return "not sent: that address would change something; use the page's own button"
        return await self._change(page, element, label, changes[0], node_id, meter)

    # --- a change --------------------------------------------------------------------

    async def _change(self, page: Page, element: ElementCandidate, label: str, request: CapturedRequest,
                      node_id: str, meter: Meter) -> str:
        """The held request of a press: refused, or shown to the person and sent once by pressing again."""

        state, d = self.state, element.descriptor
        method, url = request.method.upper(), request.url
        try:
            body = read_body(request.request_headers, request.request_body)
        except Unreadable as error:
            return f"not sent: what it would send cannot be shown ({error})"
        leaves = body_leaves(body) if body not in (None, {}, b"", "") else {}
        fields = {path: v for path, v in leaves.items()
                  if not is_antiforgery_name(re.split(r"[.\[\]'\"]+", path.rstrip("]'\""))[-1])}
        if not self._on_task(url):
            return "not sent: it would go to another site"
        effect = self.deps.classifier.classify(method=method, url=url, label=d.name, role=d.role)
        named = self.deps.classifier.classify(label=d.name, role=d.role)
        words = re.findall(r"[a-z]+", (label or "").lower())
        segments = [s for s in urlsplit(url).path.split("/") if s]
        if state.gate is None:
            return "not sent: there is no commit gate"
        guarded = GuardedRequest(method=method, url_pattern=url, body_fields=fields)
        if (words and segments and (words[0] in _CONTINUE or "summary" in words)
                and set(re.findall(r"[a-z]+", segments[-1].lower())) & _REVIEW_STEP
                and named.rank <= SideEffect.REVERSIBLE.rank):
            # a step to the form's review page, as the form writer takes it: armed for exactly these fields
            step = f"review_{self.deps.ids.new_id('intent')}"
            sent = await self._send(page, element, step, guarded)
            state.gate.clear(step)
            return "the review page" if sent is not None else "not sent: the page changed"
        total = card_total(await self._page_text(page), fields,
                           any(e.descriptor.role in ("checkbox", "switch") and e.value == "checked"
                               for e in self._elements))
        capability = commit_capability(state.site or "", d, effect, inputs={}, layout=await page.layout(),
                                       identity=page.identity)
        if refusal := await self._refusal(capability, method, url, fields, total):
            return f"not sent: {refusal}"
        if lacking := self._lacking(capability, fields):
            return f"not sent: the text does not hold {', '.join(lacking)}; write it in full first"
        return await self._offer(page, element, request, guarded, fields, capability, total, node_id, meter)

    async def _page_text(self, page: Page) -> str:
        read = getattr(page, "read_text", None)
        return (await read(max_chars=TEXT_CHARS) if read is not None else "") or (await page.snapshot()).text

    def _signature(self, method: str, url: str, fields: Mapping[str, Any]) -> str:
        return digest([method, urlsplit(url).path, {k: str(v) for k, v in fields.items()}])

    async def _refusal(self, capability: Capability, method: str, url: str, fields: Mapping[str, Any],
                       total: tuple[float, str] | None) -> str | None:
        """Why this change may not even be offered."""

        state, effect = self.state, capability.side_effect
        if self.read_only or state.options.read_only:
            return "this run only reads"
        if any(e.state in _UNSETTLED and not self._undoable(e.intent_id)
               for e in await self.deps.store.effects(state.task.id)):
            return "a change sent earlier is not confirmed; check it on the site, and send nothing more"
        if any(w.state is WriteState.DECLINED for w in state.writes.values()):
            return "the person said no; send nothing"
        intent = goal_intent(state.goal)
        # A request worded in a way no list knows still reaches the person, who decides; a question
        # or a "do not" never leads to a payment or a removal.
        if effect in intent.forbidden or (intent.read_only and effect in (SideEffect.FINANCIAL,
                                                                          SideEffect.DESTRUCTIVE)):
            return "the task does not ask for that change"
        confirmed = confirmed_writes(state)
        missing = unmet_actions(state.goal, confirmed)
        if confirmed and (not missing or effect.rank >= SideEffect.SEND.rank
                          and len(unmet_actions(state.goal, [*confirmed, capability])) == len(missing)):
            return ("what that button does was already done, and nothing still asked needs it; never send it again. "
                    "If the task asks nothing else, reply done now")
        if state.journal.get(f"sent:step:{self._signature(method, url, fields)}"):
            return "that was already sent once"
        limit = getattr(state.inputs.get("max_price"), "value", state.inputs.get("max_price"))
        if total is not None and isinstance(limit, (int, float)) and total[0] > limit:
            return f"the total {total[1]} {total[0]:.2f} is above the limit of {limit:g} the task states"
        args = {path.removeprefix("$."): BoundArg(value, SourcePolicy.PAGE_OPTION) for path, value in fields.items()}
        report = check_variants(state.goal, args, Quote(), today=self.today)
        if report.mismatches:
            return "; ".join(report.mismatches)
        return None

    def _lacking(self, capability: Capability, fields: Mapping[str, Any]) -> list[str]:
        """What the goal asks a note or message to hold and the one about to be sent does not (§14.6.3)."""

        args = {path.removeprefix("$."): BoundArg(v, SourcePolicy.PAGE_OPTION) for path, v in fields.items()}
        found = checked(self.state.goal, capability, {}, args, {}, self.state.inputs, [])
        if found is None:
            return []
        _, kind, missing = found
        self.state.journal.record(f"content:step:{kind}", kind="content", what=kind, missing=list(missing))
        return list(missing)

    async def _send(self, page: Page, element: ElementCandidate, intent: str,
                    guarded: GuardedRequest) -> list[CapturedRequest] | None:
        """Arm the gate for exactly this request and press again; None when the element is gone."""

        assert self.state.gate is not None
        handle = (await page.resolve(element.descriptor, write=True)).handle
        if handle is None:
            return None
        before = {r.id for r in await page.captured_requests()}
        self.state.gate.expect(intent, [guarded])
        if hasattr(page, "allow_dialog"):
            page.allow_dialog = True  # the person approved exactly this send
        if element.descriptor.role in ("textbox", "searchbox", "spinbutton") \
                and (enter := getattr(page, "press_enter", None)) is not None:
            await enter(handle)
        else:
            await page.act(HumanStep(verb=Verb.CLICK, target=element.descriptor), handle)
        await page.settle()
        if hasattr(page, "allow_dialog"):
            page.allow_dialog = False
        return [r for r in await page.captured_requests()
                if r.id not in before and not r.held and r.method.upper() == guarded.method]

    async def _offer(self, page: Page, element: ElementCandidate, request: CapturedRequest,
                     guarded: GuardedRequest, fields: Mapping[str, Any], capability: Capability,
                     total: tuple[float, str] | None, node_id: str, meter: Meter) -> str:
        state, deps, d, effect = self.state, self.deps, element.descriptor, capability.side_effect
        assert state.site is not None and state.gate is not None
        signature = self._signature(guarded.method, request.url, fields)
        tries = 0
        while (state.journal.get(f"stepwrite:{signature}:{tries}") or {}).get("stage") == "done":
            tries += 1  # refused by the site before: a new press is asked about anew
        key = f"stepwrite:{signature}:{tries}"
        state.commands[capability.id] = capability
        parts = urlsplit(request.url)
        origin = origin_of(request.url)
        state.write_origins.add(origin)
        approve(deps, state, (capability.id,))
        entry = state.journal.get(key) or {}
        intent_id = str(entry.get("intent_id") or deps.ids.new_id("intent"))
        now = deps.clock.now()
        sends = {path.removeprefix("$."): jsonable(v) for path, v in fields.items()}
        source = await self._page_text(page)
        excerpt = " ".join(source.split())[:600]
        shown = Evidence(
            id=deps.ids.new_id("ev"), node=node_id, step=state.next_step(), at=now, read_at=now, rung=Rung.L1,
            capability=capability.id,
            action=ActionSummary(verb="read", description="what pressing the button would send (held)"),
            observed=Observation(kind="value", value={"method": guarded.method, "sends": sends, "page": excerpt}),
            source=SourceRef(url=request.url))
        await keep_evidence(deps, state, (shown,))
        bound: tuple[TimedValue, ...] = ()
        if total is not None:
            bound = (TimedValue(name="total", value={"amount": total[0], "currency": total[1]},
                                class_=FreshnessClass.WRITE_BOUND, read_at=now, evidence=shown.id),)
        by_class = PauseKind.for_side_effect(effect)
        lines = [CardLine(label="press", value=(d.name or d.role)[:200]),
                 CardLine(label="sends", value=f"{guarded.method} {parts.path}"),
                 *(CardLine(label=name[:100], value=value) for name, value in sends.items()),
                 *([CardLine(label="total", value=f"{total[1]} {total[0]:.2f}")] if total else []),
                 CardLine(label="on the page", value=excerpt)]
        verb_key = capability.op_key
        card = PauseCard(reason=PauseReason(by_class.value) if by_class else PauseReason.UNVALIDATED_ACT,
                         title=f"{d.name or 'Send'} on {state.site}"[:200], site=state.site, side_effect=effect,
                         operation=verb_key, capability=capability.id, intent_id=intent_id, lines=tuple(lines),
                         bound=bound, asked_by=state.options.asked_by)
        account = self.writes.account(state, capability)
        if not await self.writes.lease(state, node_id, meter, account):
            return "not sent: the account is in use by another task"
        pause_id = await open_card(self.pauses, state, key, node_id, card)
        state.journal.record(key, kind="write", stage="paused", pause_id=pause_id, intent_id=intent_id,
                             capability=capability.id)
        self._save()
        answered = await answer_for(deps, self.config, self.pauses, state, meter, pause_id)
        record, resolution = answered.record, answered.resolution

        async def finished(done: WriteState, detail: str, evidence: str | None = None) -> str:
            state.writes[key] = WriteOutcome(state=done, intent_id=intent_id, detail=detail)
            state.journal.record(key, kind="write", stage="done", write_state=done.value, intent_id=intent_id,
                                 detail=detail, evidence=evidence, capability=capability.id)
            await emit(deps, state, EventType.STEP, f"{d.name or 'send'}: {done.value} ({detail})", node=node_id,
                       write=done.value)
            await checkpoint(deps, state, node_id, key)
            return f"{done.value}: {detail}"

        if resolution.state is not PauseState.APPROVED or resolution.answer is None:
            why = "the person said no" if resolution.state is PauseState.DECLINED else "not approved"
            return await finished(WriteState.DECLINED, why)
        approval = approval_of(record, resolution.answer, verb_key, intent_id, bound)
        final = deps.policy.check_act(ActRequest(
            task_id=state.task.id, side_effect=effect, target_origin=origin, asked_by=state.options.asked_by,
            capability_id=capability.id, approval=approval, read_origins=frozenset(state.read_origins),
            write_origins=frozenset(state.write_origins)))
        if final.outcome != "allow":
            return await finished(WriteState.FAILED, f"refused at commit: {final.reason}; nothing was sent")
        ledger = EffectEntry(site=state.site, intent_id=intent_id, operation=verb_key, at=deps.clock.now(),
                             cannot_undo=True)
        await deps.store.put_effect(state.task.id, ledger)
        state.journal.record(key, kind="write", stage="committing", intent_id=intent_id, capability=capability.id)
        await checkpoint(deps, state, node_id, key)
        replies = await self._send(page, element, intent_id, guarded)
        left = bool(getattr(state.gate, "sent", lambda _: False)(intent_id))
        state.gate.clear(intent_id)
        if left:
            state.journal.record(f"sent:step:{signature}", kind="sent", intent_id=intent_id)
        status = next((r.status for r in reversed(replies or []) if r.status is not None), None)
        said = await self._page_text(page)
        answered_ok = status is not None and 200 <= status < 400 and not _DOUBT.search(said[:3000])
        if not left:
            done, detail = WriteState.FAILED, "nothing was sent"
        elif status is not None and 400 <= status < 500 and status not in _AMBIGUOUS:
            done, detail = WriteState.FAILED, f"the site refused it ({status})"
        elif answered_ok and (_SUCCESS.search(said) or set(_REFERENCE.findall(said)) - set(_REFERENCE.findall(excerpt))):
            done, detail = WriteState.CONFIRMED, "sent once; the site's reply confirms it"
        else:
            done, detail = WriteState.UNCONFIRMED, "sent, but the reply does not show whether it happened"
            if basket_add(effect, d.name or "", request.url):
                if answered_ok and (held := await self._in_basket(page, source)) is not None:
                    done, detail, said = WriteState.CONFIRMED, "sent once; the basket holds it", held
                else:  # it can be taken out again, and an order shows the person what the basket holds
                    state.journal.record(f"undoable:{intent_id}", kind="undoable")
                    detail += "; look at the basket before you go on"
        after = Evidence(
            id=deps.ids.new_id("ev"), node=node_id, step=state.next_step(), at=deps.clock.now(),
            read_at=deps.clock.now(), rung=Rung.L1, capability=capability.id,
            action=ActionSummary(verb="confirm", description=f"what {d.name or 'the button'} answered"),
            observed=Observation(kind="response", value={"shown": " ".join(said.split())[:2000]}, status=status),
            source=SourceRef(url=await page.url()))
        await keep_evidence(deps, state, (after,))
        effect_state = {WriteState.CONFIRMED: EffectState.CONFIRMED,
                        WriteState.UNCONFIRMED: EffectState.UNCONFIRMED}.get(done, EffectState.FAILED)
        await deps.store.put_effect(state.task.id, ledger.evolve(
            state=effect_state, read_back=after.id if effect_state is EffectState.CONFIRMED else None))
        await state.tree.set(node_id, evidence=(*state.tree.nodes[node_id].evidence, after.id))
        return await finished(done, detail, after.id)


    async def _in_basket(self, page: Page, source: str) -> str | None:
        """The basket page's text when it now shows the thing added; the basket is opened if need be."""

        def basket(url: str) -> bool:
            # the basket itself, never "/cart/clear" or "/empty-cart": opening it must change nothing
            last = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
            words = set(_words(re.sub(r"\.(php|aspx?|html?)$", "", last)))
            return self._on_task(url) and bool(words & _BASKET) and words <= _BASKET | {"shopping", "view", "my"}

        here = await page.url()
        if not basket(here):
            link = next((urljoin(here, e.descriptor.target) for e in self._elements
                         if e.descriptor.role == "link" and e.descriptor.target
                         and basket(urljoin(here, e.descriptor.target))), None)
            if link is None or urlsplit(link).query:
                return None
            await page.goto(link)
            await page.settle()
            here = await page.url()
        text = await self._page_text(page)
        earlier = "\n".join(seen for seen in self.pages_seen if seen.split("\n", 1)[0] == here)
        return text if basket_line(text, source, earlier) is not None else None


# --- when the step-by-step agent takes over -------------------------------------------


async def take_over(spine: Spine, state: RunState, report: StatusReport, values: list[TimedValue], text: str) -> bool:
    """Do the task step by step when the fast path did not, or check its answer; True: judge anew."""

    if state.stepped or state.dry_run or state.report is not None or state.journal.get("direct") is not None \
            or not (spine.deps.browser is not None and state.site is not None) or not getattr(spine.deps.model, "supports_steps", False):
        return False
    if report.status is RunStatus.BLOCKED or state.rate_limited_until:
        return False
    # the person's no, or their limit, ends the changing; what the goal asks to be told can still be read
    refused = any(w.state is WriteState.DECLINED or "your limit" in w.detail for w in state.writes.values())
    fields = list(state.options.answer_fields)
    verify = report.status is RunStatus.VERIFIED
    if verify and (state.from_routine or not fields or state.writes
                   or any(kind == "array" for _, kind in fields) or _typed_by_the_site(state, values)):
        return False  # a saved routine stays free of model calls; a change is confirmed by the site
    if refused and not fields:
        return False  # nothing more may be sent and nothing is asked to be told: a step would change nothing
    if not unfilled(fields, values, text) and any(w.state is WriteState.UNCONFIRMED for w in state.writes.values()):
        return False  # sent once and not confirmed: stepping can send nothing and confirm nothing
    state.stepped = True
    proposed = typed_answer(values, {"properties": {n: {"type": t} for n, t in fields}}, text) if verify else None
    start = _read_from(state, values) if verify else (None if state.writes else state.target)
    read_only = verify or refused or state.options.read_only or state.together
    await emit(spine.deps, state, EventType.STEP, "checking the answer on the site" if verify
               else "going on step by step", node=state.root, decision="step")
    stepper = Stepper(spine.deps, spine.config, state, spine.commands, spine.writes, spine.pauses)
    try:
        outcome = await stepper.run(state.root, state.meter, fields=fields, read_only=read_only, start=start,
                                    proposed=proposed)
        asked = state.journal.get("look_first")
        if asked and outcome.status != "answered" and not state.writes:
            # it was not on the site either: now the person is asked what the plan needed
            await spine._clarify(state, state.root, state.meter, f"{outcome.reason}. {asked['question']}"[:2000])
            stepper = Stepper(spine.deps, spine.config, state, spine.commands, spine.writes, spine.pauses)
            outcome = await stepper.run(state.root, state.meter, fields=fields, read_only=read_only, start=None)
    except Stop as stop:  # no answer to the question
        state.dropped.append(str(stop))
        return True
    except (Suspended, Cancelled):
        raise
    except Exception as error:  # reported, never taken as success
        logger.exception("stepping through %s failed", state.task.id)
        state.dropped.append(f"step by step failed: {type(error).__name__}")
        return True
    if outcome.status == "unavailable":
        if verify:
            if not _added_up(state, values):
                return False  # the check could not be made: the answer stands as it was
            # code added every row it was given; whether those are the rows asked for is what was to be checked
            state.dropped.append("the total could not be checked against the site's rows")
            return True
        state.dropped.append(f"step by step stopped: {outcome.reason}")
        return True
    if verify and outcome.status == "answered" and dict(outcome.answer) == proposed:
        return False
    await _replace(spine, state, outcome, fields)
    if outcome.status != "answered":
        state.dropped.append(("the answer did not hold against the page: " if verify else "step by step: ")
                             + outcome.reason)
    return True

def _added_up(state: RunState, values: Sequence[TimedValue]) -> bool:
    records = [state.evidence.get(v.evidence) for v in values]
    return any(r is not None and r.action.verb == "compute" and r.action.description.startswith("sum of")
               for r in records)


def _typed_by_the_site(state: RunState, values: Sequence[TimedValue]) -> bool:
    """Every value is a field of a reply from an interface the site declares: not a reading of a page."""

    records = [state.evidence.get(v.evidence) for v in values if not (v.name or "").startswith("goal.")]
    commands = [state.commands.get(r.capability or "") if r is not None else None for r in records]
    return bool(commands) and all(c is not None and c.source.is_published for c in commands)


async def replay_trail(spine: Spine, state: RunState, trail: Mapping[str, Any]) -> bool:
    """A repeat of a read: the kept way, no model call. False: something differs, so do the task as usual."""

    if spine.deps.browser is None or state.site is None:
        return False
    spine._read_inputs(state)  # the run's date is in them: dates are read against it
    stepper = Stepper(spine.deps, spine.config, state, spine.commands, spine.writes, spine.pauses)
    try:
        outcome = await stepper.replay(trail, state.root, state.meter)
    except (Suspended, Cancelled):
        raise
    except Exception as error:  # any surprise ends the replay, never the run
        logger.warning("repeating the way failed: %s", type(error).__name__)
        outcome = Outcome("unavailable", reason=type(error).__name__)
    if outcome.status != "answered":
        logger.info("the way no longer holds: %s", outcome.reason)
        for page in state.pages.values():
            await page.close()
        state.pages.clear()  # the usual path starts from the person's link again
        return False
    state.stepped = state.from_routine = True
    state.trail = dict(trail)
    await _replace(spine, state, outcome, state.options.answer_fields)
    return True


async def _replace(spine: Spine, state: RunState, outcome: Outcome, fields: Sequence[tuple[str, str]]) -> None:
    """The stepping answer takes the place of whatever the fast path read."""

    now = spine.deps.clock.now()
    record = Evidence(
        id=spine.deps.ids.new_id("ev"), node=state.root, step=state.next_step(), at=now, read_at=now, rung=Rung.L1,
        action=ActionSummary(verb="read", description="found step by step, each value checked against the pages"),
        observed=Observation(kind="value", value=jsonable({"answer": dict(outcome.answer),
                                                           "computed": dict(outcome.computed),
                                                           "goal": state.goal[:2000]})),
        source=SourceRef(url=outcome.url or None))
    await keep_evidence(spine.deps, state, (record,))
    state.answers = [Claimed(TimedValue(name=name, value=jsonable(value), class_=FreshnessClass.RARE_RECORD,
                                        read_at=now, evidence=record.id))
                     for name, value in outcome.answer.items() if value not in (None, "")]
    state.answer_template, state.env, state.program = None, {}, None
    state.value_seeking = bool(fields) or bool(state.answers)
    confirmed = any(w.state is WriteState.CONFIRMED for w in state.writes.values())
    state.writes = {key: w for key, w in state.writes.items() if w.state is not WriteState.FAILED
                    or (key.startswith("stepwrite:") and not confirmed)}  # unsent attempts it superseded
    state.dropped, state.errors, state.exhausted, state.pending = [], [], [], []
    state.verdicts, state.left_out = {}, {}
    state.superseded = {n for n in state.tree.nodes if n != state.root}

def _read_from(state: RunState, values: Sequence[TimedValue]) -> str | None:
    """The page of this site the answer's values were read from, else the goal's own link."""

    for value in values:
        record = state.evidence.get(value.evidence)
        url = record.source.url if record is not None else None
        if url and url.startswith(("http://", "https://")) and site_key(url) == state.site:
            return url
    return state.target


__all__ = ["Outcome", "Stepper", "basket_add", "basket_line", "card_total", "checked_value", "computed_value", "invented",
           "replay_trail", "take_over"]
