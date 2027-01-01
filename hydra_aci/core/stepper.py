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
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urljoin, urlsplit

from .completion import confirmed_writes, unfilled, unmet_actions
from .contents import checked
from .decide.dates import find_dates
from .decide.intent import act_labels, goal_intent
from .execute.base import body_leaves
from .listed import HOW, Listed
from .model.providers import ModelError
from .net.egress import parse_retry_after
from .replay import compares, element_key, places, shape, taken
from .ports import (ActRequest, BoundArg, CapturedRequest, ElementCandidate, EventType, ExpectedRequest, Page,
                    Snapshot, StepRequest)
from .resolve.forms import _CONTINUE, _REVIEW_STEP
from .resolve.walls import retry_after
from .safety import GuardedRequest, ReadRequest
from .safety.gate import is_antiforgery_name
from .safety.payload import Unreadable, read_body
from .schema import (ActionSummary, BudgetExhaustedError, Capability, CardLine, EffectEntry, EffectState, Evidence,
                      FreshnessClass, HumanStep, IdentityMode, KernelUnit, Observation, PageState, ParamRef, PauseCard,
                      PauseKind,
                      PauseReason, PauseState, Rung, SideEffect, SourcePolicy, SourceRef, TaskState, TimedValue,
                      Verb, WallKind, WallRecord, WriteOutcome, WriteState, RunStatus, StatusReport, jsonable, origin_of,
                      site_key)
from .surfaces.answer import typed_answer
from .truth.kinds import as_date, as_time, short_enough, times_in
from .write.forms import _DOUBT, _REFERENCE, _SUCCESS
from .write.quote import Quote, amounts, find_total, parse_money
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
MAX_REPEATS = 3  # the same step on the same page, however far apart, before the model is told
MAX_REFUSED = 3  # answers the check refuses, or replies that name no action
SCRIPT_CHARS = 6_000  # of a read script's result the model is shown
SCRIPT_CODE_CHARS = 6_000
RATE_TRIES = 3  # a page that answers 429 is asked again this often
RATE_WAIT_S = 10.0  # when it names no time: this, then twice, then three times as long
RATE_WAIT_MAX_S = 90.0  # a longer wait is the person's to decide on, not ours to sit out
MAX_DECLINES = 2  # a second "no" ends the changing, whatever is said with it
_SAID_WHY = ("the person said no: ", "you declined: ", "answered with a value")  # a "no" that says what is wrong
STEPS_AFTER_NO_SEND = 6  # after a "no" or an unconfirmed send, nothing more goes: a few steps to read what is asked
_KEPT_ACTS = frozenset({"click", "type", "select", "check", "goto", "back"})
_WENT = frozenset({"ok", "opened", "ok, Enter pressed"})
_NOTHING = ("error", "not opened", "not typed", "nothing to do", "not needed", "waited")
MAX_ELEMENTS = 200  # shown to the model each turn; "find" shows any of the rest
KEPT_ELEMENTS = 600
TEXT_CHARS = 12_000  # of the page's text shown each turn; "more" and "find" show the rest
READ_CHARS = 80_000
FOUND_CHARS = 5_000
MAX_DOUBTS = 2  # times a check may send an answer back before it is reported as not verified
PAGE_RETRIES = 2
HISTORY = 20
_WRITES = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_UNSETTLED = frozenset({EffectState.ATTEMPTING, EffectState.UNCONFIRMED, EffectState.MISMATCH})
#: A button that only shows what something would cost or look like, when it posts to a review page.
_LOOK = frozenset("see show view check calculate preview compare".split())
_SLOT_WORDS = re.compile(r"\b(?:book|booking|reserve|reservation|hold)\b", re.IGNORECASE)
_AMBIGUOUS = frozenset({408, 409, 425, 429})
_NUMBERS = re.compile(r"(?<![\w.])\d{1,3}(?:[,'’ ]\d{3})+(?:\.\d+)?(?![\d])|\d+(?:\.\d+)?")
_COMMA_DECIMAL = re.compile(r"(?<![\d.,])(\d+),(\d{1,2})(?![\d.,])")
_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_SCALES = (1.0, 10.0, 100.0, 1000.0)  # "per 100 L", "ml per litre"
_MONTHS = "january february march april may june july august september october november december".split()
_SUM_LABEL = re.compile(r"(?i)\b(?:total|sum|to pay|due|balance|delivery|shipping|fee|price|goods|amount)\b")
_CALENDAR = frozenset([*_MONTHS, *"monday tuesday wednesday thursday friday saturday sunday".split()])
_IDENTIFYING = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|(?:\d[ ()./-]?){5,}")
_DATE_LIKE = re.compile(r"\d{4}-\d\d(?:-\d\d)?|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}")
_TOTAL_FIELD = re.compile(r"(?i)(?:^|[.\[\]'\"])(?:grand_?|order_?)?total(?:_?amount|_?price)?[\]'\"]*$")
_TO_PAY = re.compile(r"(?i)\b(?:amount )?to pay(?: now)?(?=\s*:)")
# "Refundable deposit, charged now to Visa ending 4242: CHF 30.00": what this press takes.
_CHARGED_NOW = re.compile(r"(?i)\b(?:charged|due|payable) (?:now|today)\b")
# A page's own record of what the visitor did, by where it goes or by its field names.
_ANALYTICS_PATH = re.compile(r"/(?:eventing|telemetry|analytics|metrics|beacon|rum|logging|log[-_]?events?|tp2|envelope)"
                             r"(?:/|$)", re.IGNORECASE)
_ANALYTICS_FIELD = re.compile(r"(?:^|[.\['])(?:event_?name|anonymous_?id|distinct_?id|stable_?id|sdk_?version)\b",
                              re.IGNORECASE)
_EXTRA = re.compile(r"(?i)\b(?:newsletter|offers|marketing|promotions?|donat\w*|protection|insurance|warranty)\b")
_EACH = re.compile(r"(?i)\b(CHF|EUR|USD|GBP|[$\u20ac\u00a3])\s?(\d[\d'\u2019]*(?:\.\d{1,2})?)\s*"
                   r"(?:per|each|a|/)\s*(?:ticket|person|seat|place|night|item|pack|bottle)?\b")
_COUNT_FIELD = re.compile(r"(?i)^(?:\$\.)?(?:qty|quantity|tickets|seats|places|persons|people|guests|nights|count)$")
_BUTTON_PAYS = re.compile(r"(?i)(?:\b(?:pay|send|buy for|charge|transfer)\b\D{0,12}?|\((?=[^()]*\)\s*$))"
                          r"((?:CHF|EUR|USD|GBP|[$\u20ac\u00a3])\s?\d[\d'\u2019,]*(?:\.\d{1,2})?)")
_AMOUNT_FIELD = re.compile(r"(?i)^(?:\$\.)?(?:amount|amount_chf|chf)$")
# A page that asks to look things over before the last button ("Step 3 of 3: check and send").
_CHECK_PAGE = re.compile(r"(?i)\bplease (?:check|review|confirm)\b|\bstep \d+ of \d+\b|"
                         r"\bcheck (?:your|the) (?:details|order|booking|answers)\b|\bcheck and (?:send|submit|confirm|pay)\b")
# "Renew every loan", "cancel both": the verb just before the word, to be matched with the pressed button.
_EVERY = re.compile(r"(?i)\b([a-z]+)(?:\s+(?:me|us|my|the|of|these|those)){0,2}\s+(?:every|each|both|all)\b")
_SURE = re.compile(r"(?i)\bare you sure\b|\bplease confirm\b|\bconfirm (?:that )?you want\b")
# "Move from 4 May 10:00 to 6 May 09:00? [Yes, move it]": the reply to a form asks before doing it.
_YES = re.compile(r"(?i)\s*(?:yes\b|confirm\b)")
_PAYS = re.compile(r"(?i)\b(?:pay|buy|order|checkout|check out|purchase)\b")
_BASKET = frozenset({"basket", "cart", "trolley", "warenkorb", "panier", "carrito", "carrello"})
_WRAPPER = re.compile(
    r'^(?:list|listitem|navigation|main|group|generic|region|banner|contentinfo|complementary|presentation|none|'
    r'article|section|toolbar|menubar|menu|tablist|figure|search)(?: "[^"]*")?(?: \{[^}]*\})?:?$')
_CONSENT_BUTTON = re.compile(
    r"^\W*(?:accept|agree|allow|reject|decline|refuse|deny|got it|ok(?:ay)?|i (?:agree|accept|understand)|"
    r"yes, i |continue|close|dismiss|(?:strictly )?(?:necessary|essential)|only |save (?:my )?(?:preferences|settings|choices)|"
    r"confirm (?:my )?choices|alle akzeptieren|akzeptieren|zustimmen|ablehnen|tout accepter|accepter|refuser|aceptar|rechazar)"
    r"\b.{0,40}$", re.IGNORECASE)
_CONSENT_ABOUT = re.compile(r"cookie|consent|gdpr|privacy (?:choices|preferences|settings)|tracking", re.IGNORECASE)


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


# A button that only shows what a form's fields choose, never one that sends a change.
_FILTER_BUTTON = re.compile(r"(?i)^(?!.*\b(?:pay|buy|book|reserve|hold|order|add|send|submit|confirm|check ?out|sign|apply for)\b)"
                            r".*\b(?:show|search|find|filter|view|see|list|apply|go|check)\b")
_NAMED_URL = re.compile(r"https?://[^\s<>\"')\]]+")
_CHOICE = re.compile(r"(?i)\b(?:or|either|whichever|instead|rather than|otherwise)\b")
_FIELD_VALUE = re.compile(r'value="[^"\n]*"')  # how the page's text shows what a form field holds


def _short(text: str, limit: int) -> str:
    """``text`` for a line of the step agent's view; a cut one says so, or it reads as typed only in part."""

    return text if len(text) <= limit else f"{text[:limit]}\u2026 ({len(text)} characters in all)"


def _but_fields(text: str) -> str:
    """A page's text without the values its form fields hold."""

    return _FIELD_VALUE.sub("", text)


# "two nights", "both of us": a count written in words states that number.
_NUMBER_WORDS = {word: number for number, word in enumerate(
    "two three four five six seven eight nine ten eleven twelve".split(), start=2)} | {"both": 2, "twice": 2}


# "2 nights", "three tickets": how many of something the task asks for.
_COUNTED = re.compile(r"\b(\d{1,3}|" + "|".join(_NUMBER_WORDS) + r")\s+(?:[a-z-]+\s+){0,2}?"
                      r"(?:nights?|days?|weeks?|months?|hours?|people|persons?|adults?|children|kids|tickets?|passes|"
                      r"seats?|places|items?|units?|bags?|boxes|copies|sessions?|lessons?|entries)\b", re.IGNORECASE)


def stated_counts(goal: str) -> set[float]:
    return {float(_NUMBER_WORDS.get(n.lower(), n)) for n in _COUNTED.findall(goal)}


def numbers_in(text: str) -> set[float]:
    found = {float(re.sub(r"[,'’ ]", "", n)) for n in _NUMBERS.findall(text)}
    found |= {float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)}
    found |= {float(_NUMBER_WORDS[w]) for w in re.findall(r"[a-z]+", text.lower()) if w in _NUMBER_WORDS}
    return found | {float(f"{a}.{b}") for a, b in _COMMA_DECIMAL.findall(text)}


def same_reading(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether two readings of the site say the same. Free text is compared by its figures, or by one holding the
    other's words; answer fields must be equal."""

    if set(one) != {"answer"} or set(other) != {"answer"}:
        return dict(one) == dict(other)
    first, second = _folded(one["answer"]), _folded(other["answer"])
    if numbers_in(first) or numbers_in(second):
        return numbers_in(first) == numbers_in(second)
    return first in second or second in first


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
            stated = numbers_in(seen) | converted(seen)
            result = computed_value(str(expression), stated)
            if result is None:
                if unseen := sorted(numbers_in(str(expression)) - stated - set(_SCALES)):
                    return None, (f"{name}: {unseen[0]:g} in the arithmetic is on no page you saw; work it out inside "
                                  "the expression from figures shown (15% of 180 is 180 * 15 / 100)")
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
                if isinstance(cell, str) and _folded(cell) not in shown and not _words_seen(cell, shown) \
                        and not _stated_moment(cell, seen, today):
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


def _stated_moment(text: str, seen: str, today: date) -> bool:
    """A date or a time written one way in the answer and another on the page is the same one."""

    if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
        return text in stated_dates(seen, today)
    if re.fullmatch(r"\d\d?:\d\d", text):
        moment = as_time(text)
        return moment is not None and moment in times_in(seen)
    return False


def _words_seen(text: str, shown: str) -> bool:
    words = re.findall(r"\w+", _folded(text))
    return bool(words) and all(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", shown) for w in words)


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def act_words(label: str) -> set[str]:
    """What an act's name says it does: "renewLoan" and a "Renew" button both say renew."""

    spread = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", label)
    # "submit-send-request": the first word of a learned command says only that it was pressed
    return set(_words(spread)) - {"submit", "press", "click", "a", "an", "the", "and", "or", "to", "for", "of", "my",
                                  "your", "now"}


def basket_add(effect: SideEffect, label: str, url: str) -> bool:
    """A step that puts something in a basket: it can be taken out again and moves no money.

    Reversible alone does not say so: it is also the class of every change no word list knows.
    """

    words = set(_words(f"{label} {urlsplit(url).path}"))
    if words & {"addtocart", "addtobasket"}:
        words |= {"add", "cart"}
    return effect is SideEffect.REVERSIBLE and "add" in words and bool(words & _BASKET)


def button_total(label: str, source: str) -> tuple[float, str] | None:
    """The amount the pressed button says it pays ("Change room and pay CHF 76.00"), when the page states it."""

    found = _BUTTON_PAYS.search(label)
    money = parse_money(found[1]) if found else None
    return money if money is not None and money in amounts(source) else None


def amount_total(source: str, fields: Mapping[str, Any]) -> tuple[float, str] | None:
    """The request states one amount and the page states the same one: that is what is paid."""

    stated = [str(value) for path, value in fields.items() if _AMOUNT_FIELD.match(path)]
    if len(stated) != 1 or not re.fullmatch(r"\d+(\.\d{1,2})?", stated[0]):
        return None
    currencies = {c for figure, c in amounts(source) if abs(figure - float(stated[0])) < 0.005}
    return (float(stated[0]), currencies.pop()) if len(currencies) == 1 else None


def unit_total(source: str, fields: Mapping[str, Any]) -> tuple[float, str] | None:
    """The page states one price per unit and the request one count: what they come to."""

    prices = {(float(re.sub(r"['\u2019]", "", amount)), currency.upper()) for currency, amount in _EACH.findall(source)}
    counts = [str(value) for path, value in fields.items() if _COUNT_FIELD.match(path)]
    if len(prices) != 1 or len(counts) != 1 or not counts[0].isdigit() or not 1 <= int(counts[0]) <= 100:
        return None
    price, currency = prices.pop()
    return round(price * int(counts[0]), 2), {"$": "USD", "\u20ac": "EUR", "\u00a3": "GBP"}.get(currency, currency)


def basket_step_in(effect: SideEffect, label: str, url: str) -> bool:
    """A change to what a basket holds, which pays nothing: the basket's total on the page is not its price."""

    path = urlsplit(url).path
    return effect is SideEffect.REVERSIBLE and bool(set(_words(path)) & _BASKET) and not _PAYS.search(f"{label} {path}")


def basket_line(basket: str, source: str, earlier: str, row: str = "") -> str | None:
    """The line of a basket page that shows the thing the button was pressed for.

    The thing is that page's one main heading, or, on a list, the first cell of the basket's line stands in
    the pressed button's own row. Its line must give a figure of its own (how many, or the price) and must
    not have stood in the basket before.
    """

    def headings(text: str) -> list[str]:
        return [line.strip()[2:] for line in text.splitlines() if line.strip().startswith("# ")]

    shared = {tuple(_words(h)) for h in headings(basket)}
    named = [_words(h) for h in headings(source) if tuple(_words(h)) not in shared]
    if len(named) == 1 and len(named[0]) >= 2:
        name = f" {' '.join(named[0])} "
        for line in basket.splitlines():
            spoken = f" {' '.join(_words(line))} "
            if name in spoken and not line.strip().startswith("#") \
                    and re.search(r"\d", spoken.replace(name, " ", 1)) and line.strip() not in earlier:
                return line.strip()
    pressed = f" {' '.join(_words(row))} "
    for line in basket.splitlines():
        first, _, rest = line.strip().partition("|")
        words = _words(first)
        if len(words) >= 2 and f" {' '.join(words)} " in pressed and re.search(r"\d", rest) \
                and line.strip() not in earlier:
            return line.strip()
    return None


def charged_now(source: str) -> tuple[float, str] | None:
    """The one amount the page says is charged now, when it says so once."""

    found: set[tuple[float, str]] = set()
    for line in source.splitlines():
        if match := _CHARGED_NOW.search(line):
            stated = set(amounts(line[match.end():].split(". ", 1)[0]))
            if len(stated) == 1:
                found |= stated
    return found.pop() if len(found) == 1 else None


def card_total(source: str, fields: Mapping[str, Any], ticked: bool) -> tuple[float, str] | None:
    """The total the person is shown: the page's total line, else what the request itself states.

    A ticked box may add to what is sent, so then only the page's own "to pay" line counts; with no
    box ticked the request's total is taken, when the page states that amount.
    """

    if found := charged_now(source) or find_total(source):
        return found
    if ticked:
        return find_total(_TO_PAY.sub("total", source))
    for path, value in fields.items():
        if _TOTAL_FIELD.search(path) and re.fullmatch(r"\d+(\.\d{1,2})?", str(value)):
            currencies = {c for stated, c in amounts(source) if abs(stated - float(value)) < 0.005}
            if len(currencies) == 1:
                return float(value), currencies.pop()
    return None


def consent_button(name: str, around: str, page: str) -> bool:
    """A button of a cookie or consent banner: it says accept, reject or close, and the banner is about that."""

    name = " ".join(name.split())
    return bool(_CONSENT_BUTTON.match(name)) and any(_CONSENT_ABOUT.search(t) for t in (name, around, page))


def repeats(history: Sequence[str]) -> int:
    """How often the last step was taken before on the same page; element numbers move and are not compared."""

    steps = [re.sub(r" \[\d+\]", "", line.split(". ", 1)[-1]) for line in history]
    if not steps or steps[-1].startswith(("more ", "wait ", "find ")):  # reading on is not going in circles
        return 0
    return steps.count(steps[-1])


def nothing_more_goes(writes: Mapping[str, WriteOutcome]) -> bool:
    """The person's "no" ends the changing. A "no" that says why lets one corrected change be offered, on a new
    card; a plain "no", or a second one, lets nothing more be offered."""

    declined = [w for w in writes.values() if w.state is WriteState.DECLINED]
    return len(declined) >= MAX_DECLINES or any(not w.detail.startswith(_SAID_WHY) for w in declined)


def things_named(source: str) -> list[str]:
    """What the page a change was sent from is about: its headings, and what its priced lines name."""

    found: list[str] = []
    for line in source.splitlines():
        words = line.strip()
        if words.startswith("# "):
            found.append(words[2:])
        elif (money := re.search(r"(?:CHF|EUR|USD|GBP|[$€£])\s*\d", words)) is not None:
            found.append(re.sub(r"^\W*\d+\s*[×x]\s*", "", words[:money.start()]))
    return list(dict.fromkeys(name.strip(" ,:;–-·|")[:120] for name in found
                              if len(name.strip(" ,:;–-·|")) >= 8 and not _SUM_LABEL.search(name)))[:12]


def marks_of_the_change(line: str, sends: Sequence[str], total: float | None, today: date, goal: str,
                        about: Sequence[str] = ()) -> int:
    """How many things in a line of a page point at the change just sent: a reference code, today's date, what it
    cost, the heading of the page it was sent from (the thing bought or booked), and each value sent that the task's own person details do not explain (an old booking of theirs has
    their name and email too). An old entry of a list rarely has two."""

    def written(day: date) -> str:
        month = _MONTHS[day.month - 1][:3]
        return rf"\b(?:{day.day} {month}\w*|{month}\w* {day.day}|{day.isoformat()})\b"

    text, marks = line.casefold(), int(_REFERENCE.search(line) is not None)
    marks += re.search(written(today), text) is not None
    marks += total is not None and any(abs(figure - total) < 0.005 for figure, _ in amounts(line))
    marks += any(len(heading) >= 4 and heading.casefold() in text for heading in about)
    for value in sends:
        said = value.casefold().strip()
        if found := re.fullmatch(r"((?:19|20)\d\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])", said):
            marks += re.search(written(date(int(found[1]), int(found[2]), int(found[3]))), text) is not None
            continue
        personal = "@" in said or _IDENTIFYING.fullmatch(said) is not None \
            or value[:1].isupper() and " " in value.strip() and said in goal.casefold()  # their name, as they gave it
        marks += len(said) >= 4 and said in text and not personal
    return marks


def row_total(row: str) -> tuple[float, str] | None:
    """The one price the pressed button's own row states ("Office Sack ... CHF 95.00 a month  Subscribe")."""

    found = set(amounts(row))
    return found.pop() if len(found) == 1 else None


def telling_words(answer: Mapping[str, Any], asked: str = "", computed: Mapping[str, str] | None = None) -> list[str]:
    """The words of an answer that point at where it was read: its figures, names and longer words.

    A worked-out answer was read as the figures it was worked out from. What the task itself says, a year and a
    month stand all over a page, so they are used only when nothing else is left.
    """

    text = " ".join(str(v) for v in [*answer.values(), *(computed or {}).values()])
    sizes = re.findall(r"[$€£]\d[\d,.]*\d|\d+(?:\.\d+)?(?:[KMGT]B|%)", text)  # "$9", "2GB": telling where "2" is not
    for month, day in re.findall(r"\b(?:19|20)\d\d-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b", text):
        name, short = _MONTHS[int(month) - 1], _MONTHS[int(month) - 1][:3]  # a page writes "27 Mar", not "-03-27"
        sizes += [f"{int(day)} {short}", f"{short} {int(day)}", f"{int(day)} {name}", f"{name} {int(day)}"]
    figures = re.findall(r"\d[\d,.]*\d", text)  # without units: a page may write 84.14% where the answer says 84%
    names = re.findall(r"[A-Z][\w'+-]*(?: [A-Z0-9][\w'+-]*)+", text)
    words = re.findall(r"[^\W\d_]{6,}", text)
    found = list(dict.fromkeys([*sizes[:8], *figures[:8], *names[:8], *words[:16]]))
    told = [w for w in found if w.lower() not in _CALENDAR and not re.fullmatch(r"(?:19|20)\d\d", w)
            and not re.search(rf"(?<!\w){re.escape(w)}(?!\w)", asked, re.IGNORECASE)]
    return told or found


def compact(text: str) -> str:
    """A page's text for the model: without the lines that only name a wrapper, and shallow indents."""

    kept: list[str] = []
    for line in text.splitlines():
        words = line.strip()
        if words and not _WRAPPER.match(words):
            kept.append(" " * min((len(line) - len(line.lstrip())) // 2, 4) + words)
    return "\n".join(kept)


def lines_with(text: str, query: str, limit: int = FOUND_CHARS) -> str:
    """The lines of ``text`` that hold the words of ``query`` (each with its neighbours), best first."""

    words = [w for w in re.findall(r"\w+", query.casefold()) if len(w) > 1] or [query.casefold().strip()]
    lines = [line for line in text.splitlines() if line.strip()]
    scored = [(sum(w in line.casefold() for w in words), at) for at, line in enumerate(lines)]
    taken: set[int] = set()
    size = 0
    for score, at in sorted((s for s in scored if s[0]), key=lambda s: (-s[0], s[1])):
        for near in range(max(0, at - 1), min(len(lines), at + 3)):
            if near not in taken and size < limit:
                taken.add(near)
                size += len(lines[near]) + 1
    return "\n".join(lines[at] for at in sorted(taken))[:limit]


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
        self._script_out = str(saved.get("script", ""))  # what the last read script returned
        self.read_only = False
        self._elements: tuple[ElementCandidate, ...] = ()
        self._next = 0  # where the text not yet shown begins
        self._before: tuple[str, frozenset[tuple[str, str]]] = ("", frozenset())
        self._rows: Mapping[str, str] = {}
        self._walls: Counter[str] = Counter()  # walls met, by site
        self._limited: Counter[str] = Counter()  # rate limits met, by site
        self._served = ""  # the last page a site gave, to go back to when another is refused
        self._unmade = False  # a change was tried while only reading, on a task not known to be only a question
        self._opener: ElementCandidate | None = None  # the last press that sent nothing: it may have opened the next
        self._went_on: set[str] = set()  # sign-in pages passed by their own "next" address
        self._find = ""  # what the next look searches the page for
        self._from = 0  # where in the page's text the next look starts
        self._route: list[dict[str, Any]] | None = None  # the way to the answer, kept when it can be taken again
        self._unsure: Outcome | None = None  # the last answer the check sent back, told if no better one comes
        self._partial = ""  # what the check says the answer itself leaves unfound
        self._texts: list[str] = []  # the page seen after each step of the route
        # A walk begun again after a restart is a new attempt: its calls are not the earlier walk's calls.
        self._walk_id = uuid.uuid4().hex[:8]
        # typed and not applied: page -> field, value, value before, page text, the filter button that applies it
        self._typed: dict[str, tuple[str, str, str, str, str]] = {}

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
        """Step until the task is answered. A run that ends with nothing tells the answer the check sent back,
        as not confirmed: the steps spent looking for better are no reason to drop what was read."""

        self._unsure = None
        outcome = await self._walk(node_id, meter, fields=fields, read_only=read_only, start=start, proposed=proposed)
        if outcome.status == "answered" or outcome.answer or self._unsure is None:
            return outcome
        return self._unsure

    async def _walk(self, node_id: str, meter: Meter, *, fields: Sequence[tuple[str, str]], read_only: bool,
                    start: str | None, proposed: Mapping[str, Any] | None) -> Outcome:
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
        if done := [e for e in state.journal.entries() if e.get("kind") == "did"]:
            notes.append("Changes already made in this run, never make them again: "
                         + "; ".join(f"{e['what']}: {e['state']}" for e in done)[:900])
        refused = doubted = stuck = stale = 0
        nagged = compared = pushed = False
        last = MAX_STEPS
        for step in range(len(self.history) + 1, MAX_STEPS + 1):
            if nothing_more_goes(state.writes) or any(w.state is WriteState.UNCONFIRMED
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
            try:
                looked = await self._look(page, node_id, meter)
            except (Suspended, Cancelled, BudgetExhaustedError):
                raise
            except Exception as error:  # a page that stopped answering is opened again, not the end of the task
                stuck += 1
                if stuck > PAGE_RETRIES:
                    raise
                logger.warning("the page did not answer (%s); opening it again", type(error).__name__)
                self.history.append(f"{step}. the page stopped responding and was opened again")
                page = await self._reopen(page, opened or state.target or site_url(state, state.site))
                continue
            if looked[1] is None:
                return Outcome("unavailable", reason=looked[2])
            page, seen = looked[0], looked[1]
            if not self._on_task(seen.url):  # a redirect left the task's sites: that page is never shown to the model
                self.history.append(f"{step}. the page left for a site the task does not name; went back")
                await page.goto(state.target or site_url(state, state.site))
                continue
            opened = seen.url
            self._mark(seen)
            self._applied(seen)
            for _, entry in self._unsettled_changes()[:1]:
                notes.append(f"A change sent earlier is not confirmed yet: {entry.get('what')}. Find where the site lists "
                             "it (orders, bookings, messages, your account) and reply {\"action\": \"confirm\", "
                             "\"line\": \"<the line of that page which shows it>\"}. Never send it again; if the site "
                             "does not list it, say so in your answer.")
            if (held := self._typed.get(seen.url)) and held[4]:  # said while the page is open, when it can be acted on
                notes.append(f"You changed {held[0]!r} but the results on this page are still those from before: "
                             f"press {held[4]!r} once the fields are set, then read them.")
            if step == last - 2:
                notes.append("Only two more steps are left: reply done now with what the pages showed, and say in "
                             "the answer what they did not show.")
            try:
                state.lane_steps += 1
                bound_run(state)
                meter.charge_model_call("choose", step=f"step[{step}]@{self._walk_id}")
                shown = (f"URL: {seen.url}\nTITLE: {seen.title}\nTEXT:\n{seen.text}\n\nELEMENTS:\n"
                         + ("\n".join(seen.lines) or "(none)")
                         + (f"\n\nSCRIPT RESULT (your last script):\n{self._script_out}" if self._script_out else ""))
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
            if name == "confirm":
                said = await self._confirm_by_page(seen, str(action.get("line") or ""), node_id)
                self.history.append(f"{step}. confirm -> {said}"[:500])
                self._save()
                continue
            if name == "give_up":
                if len(self.history) < 2 and not pushed:  # once: most pages have not been looked at yet
                    pushed = True
                    self.history.append(f"{step}. give_up -> not yet")
                    notes.append("Look further before giving up: open the site's other pages and any other site the "
                                 "task names. Give up only when the value or the control is really not there.")
                    continue
                return Outcome("gave_up", reason=str(action.get("reason") or "not found")[:300], url=seen.url)
            if name == "done":
                if self._unapplied() and stale < 2:
                    stale += 1  # a filter that needs its button still shows the old results
                    said = "; ".join(f"{field!r} now says {value!r}" + (f", and said {before!r} when the page showed "
                                     "its results" if before else "") for field, value, before, _, _ in self._unapplied())
                    self.history.append(f"{step}. done -> not yet: {said[:300]}")
                    notes.append(f"{said}. You never applied it, so what you read is for the old value. Go back to that "
                                 "page, press the button of that form (or Enter in the field), and answer from the new "
                                 "results. Reply done again only if that field does not choose what the page shows.")
                    continue
                answer, computed, problems = self._checked(action, fields)
                logger.info("step %d: done %s %s", step, json.dumps(answer, default=str)[:600], "; ".join(problems)[:400])
                missing = [] if nagged or self.read_only else unmet_actions(state.goal, confirmed_writes(state))
                if missing:  # asked once: a condition in the goal may say not to act
                    nagged = True
                    problems.append(f"{'; '.join(missing)}. If the task says to act, do it now; if its condition "
                                    "says not to, or the task only asks for an answer, reply done again with the "
                                    "same answer")
                if not problems and proposed is not None and not compared and not same_reading(answer, proposed):
                    compared = True  # two readings differ: one more look decides between them
                    self.history.append(f"{step}. done -> {json.dumps(answer, default=str)}"[:500])
                    notes.append("A second method read " + json.dumps(proposed, ensure_ascii=False, default=str)
                                 + " and you read " + json.dumps(answer, ensure_ascii=False, default=str)
                                 + ". If they do not say the same, one is wrong: compare each with the page and the "
                                   "task's exact words, look at more of the site if needed, and reply done with the "
                                   "right answer.")
                    continue
                if not problems:
                    doubt = await self._doubt(fields, answer, seen, meter, step)
                    if doubt:
                        self._unsure = Outcome("gave_up", answer, computed, url=seen.url,
                                               reason=f"not confirmed by the pages: {doubt}"[:300])
                    if doubt and doubted < MAX_DOUBTS:
                        doubted += 1
                        self.history.append(f"{step}. done -> the check did not accept it: {doubt}"[:500])
                        notes.append("A check of your answer against the pages did not accept it: " + doubt
                                     + " Look further (find, more, another page, a filter or a sort), then reply done. "
                                       "If the site really does not show it, say so in the answer.")
                        continue
                    if doubt:  # reported, never as verified
                        await self._show(page, answer, computed)
                        assert self._unsure is not None
                        return self._unsure
                    await self._show(page, answer, computed)
                    if self._unmade:  # the site offered a change the task may want: never called done
                        return Outcome("gave_up", answer, computed, url=seen.url,
                                       reason="the site offers a change the task may ask for, and it was not made")
                    if unapplied := self._unapplied():  # still unapplied: told, and never called verified
                        fields_typed = ", ".join(repr(field) for field, *_ in unapplied)
                        return Outcome("gave_up", answer, computed, url=seen.url,
                                       reason=f"read without applying what was typed in {fields_typed}"[:300])
                    if self._partial:  # true as far as it goes: told, and not called verified
                        return Outcome("gave_up", answer, computed, url=seen.url,
                                       reason=f"not all that was asked was found: {self._partial}"[:300])
                    self._keep(fields, answer, computed)
                    return Outcome("answered", answer, computed, url=seen.url)
                refused += 1
                self.history.append(f"{step}. done -> not accepted: {'; '.join(problems)}"[:500])
                if refused > MAX_REFUSED:
                    return Outcome("gave_up", answer, computed, reason="; ".join(problems)[:300], url=seen.url)
                notes.append("Your answer was not accepted: " + "; ".join(problems))
                continue
            key = self._key_of(action)
            if name == "script" and sum(h.split(". ", 1)[-1].startswith("script ->") for h in self.history[-3:]) >= 3:
                notes.append("You have run three scripts in a row. Use what they returned, or use the page itself "
                             "(click, type, select, goto).")
            try:
                label, outcome = await self._act(page, seen, action, node_id, meter)
            except (Suspended, Cancelled):
                self._save()
                raise
            except Exception as error:  # a browser error is told to the model, never taken as success
                logger.warning("step %s failed: %s", name, type(error).__name__)
                label, outcome = name, f"error: {str(error).splitlines()[0][:160] if str(error) else error!r}"
            self._step_taken(name, action, key, outcome)
            self._note_typed(name, action, seen, outcome, await page.url())
            line = f"{step}. {label} -> {outcome} (now at {await page.url()})"
            logger.info("%s", line[:600])
            self.history.append(line[:600])
            if len(self.history) > 1 and self.history[-2].split(". ", 1)[-1] == line.split(". ", 1)[-1]:
                notes.append("You have now done the same thing twice in a row. Do something different.")
            elif repeats(self.history) >= MAX_REPEATS:
                notes.append(f"You have done {label[:100]!r} on this page {repeats(self.history)} times, between other "
                             "steps. If it shows nothing new, stop: use what the pages already showed, take another "
                             "way, or reply done and say what they did not show.")
            self._save()
        return Outcome("unavailable", reason=f"used its {last} steps")

    async def _show(self, page: Page, answer: Mapping[str, Any], computed: Mapping[str, str]) -> None:
        """Leave the page at what the answer was read from, for the person who looks."""

        call = getattr(page, "call_main", None)
        if call is None or not (words := telling_words(answer, self.state.goal, computed)):
            return
        try:
            await call("showText", words)
        except Exception as error:  # noqa: BLE001 - showing it is a courtesy, never a failure
            logger.debug("could not scroll to the answer: %s", type(error).__name__)

    async def _doubt(self, fields: Sequence[tuple[str, str]], answer: Mapping[str, Any], seen: _Seen, meter: Meter,
                     step: int) -> str:
        """A second look at what was read, before it is reported as verified: what is wrong with it, or "".

        A change the site confirmed needs none; a model that cannot check leaves the answer as it was.
        An answer that holds but says part of what was asked was not found sets ``_partial``.
        """

        self._partial = ""
        review = getattr(self.deps.model, "review", None)
        if review is None or self.state.writes or not answer:
            return ""
        earlier = [compact(p)[:4000] for p in self.pages_seen[:-1] if p.split("\n", 1)[0] != seen.url][-4:]
        shown = "\n\n".join([*(f"AN EARLIER PAGE:\n{p}" for p in earlier),
                             f"THE PAGE NOW\nURL: {seen.url}\nTITLE: {seen.title}\n{compact(seen.full)[:TEXT_CHARS]}"])
        if found := lines_with(compact(seen.full)[TEXT_CHARS:], f"{self.state.goal} {json.dumps(answer, default=str)}"):
            shown += "\nMORE LINES OF IT:\n" + found
        if self._script_out:
            shown += "\nWHAT THE AGENT'S LAST SCRIPT READ:\n" + self._script_out[:3000]
        try:
            self.state.lane_steps += 1  # a call of this lane, inside the run's bound like a step
            bound_run(self.state)
            meter.charge_model_call("choose", step=f"check[{step}]@{self._walk_id}")
            said = json.dumps(answer, ensure_ascii=False, default=str)[:4000]
            # reviewed only when nothing was sent (above): whether something was booked or sent is Hydra's to say
            reply = await review(StepRequest(task=self._task(fields), page=shown, history=tuple(self.history[-HISTORY:]),
                                             notes=(f"{said}\n(Hydra itself also tells the person that it booked and "
                                                    "sent nothing in this run.)",)), today=self.today)
        except (BudgetExhaustedError, ModelError) as error:
            logger.info("the answer was not checked: %s", type(error).__name__)
            return ""
        if reply is None:
            return ""
        self.state.add_usage(reply.usage)
        if reply.action.get("supported") is not False:
            if reply.action.get("complete") is False:
                self._partial = str(reply.action.get("reason") or "the answer says part was not found")[:300]
            return ""
        logger.info("step %d: the check did not accept it: %s", step, str(reply.action.get("reason"))[:400])
        return str(reply.action.get("reason") or "the pages do not show it")[:300]

    async def _look(self, page: Page, node_id: str, meter: Meter) -> tuple[Page, _Seen | None, str]:
        """The page as it is now, once any wall on it is passed; None and why when a wall stays."""

        state = self.state
        assert state.site is not None
        while True:
            seen = await self._observe(page)
            if seen.state not in (PageState.LOGIN, PageState.WALL):
                self._went_on.clear()  # past it: the same sign-in page may be passed the same way again
                self._served = seen.url
                return page, seen, ""
            if seen.state is PageState.WALL and (capture := getattr(page, "capture", None)) is not None \
                    and capture.document_status == 429:
                # a rate limit is waited out and the page asked for again, never passed around
                there = site_key(seen.url)
                self._limited[there] += 1
                wait = parse_retry_after(capture.document_retry_after, self.deps.clock.now())
                if self._limited[there] > RATE_TRIES or (wait or 0) > RATE_WAIT_MAX_S:
                    return page, None, f"{there} is limiting requests; try again later"
                wait = RATE_WAIT_S * self._limited[there] if wait is None else wait
                logger.info("%s limits requests; waiting %.0f s", there, wait)
                await emit(self.deps, state, EventType.WAIT, f"waiting {wait:.0f}s: {there} limits requests", node=node_id)
                await self.deps.clock.sleep(wait)
                await page.goto(seen.url)
                continue
            if seen.state is PageState.WALL and (refused := getattr(page, "refused", None)) and await refused():
                # §14.8, alternates first: the same content may be in a feed, a list or a search of the site
                there = site_key(seen.url)
                self._walls[there] += 1
                if not self._served or self._walls[there] > 2:
                    return page, None, f"{there} refused the page"
                logger.info("%s was refused; looking elsewhere on the site", seen.url)
                self.history.append(f"{seen.url} was refused (HTTP 403): the site does not serve it, so do not open "
                                    "it again; look for the same content elsewhere on the site, such as a feed, a "
                                    "list or a search")
                await page.goto(self._served)
                continue
            kind = WallKind.SIGN_IN if seen.state is PageState.LOGIN else WallKind.INTERACTIVE_CHECK
            there = site_key(seen.url)  # the step agent goes from site to site: the wall is on this one
            if kind is WallKind.SIGN_IN and (onward := self._onward(seen.url)):
                await page.goto(onward)  # signed in already: the page the sign-in page leads to
                continue
            self._walls[there] += 1
            if self._walls[there] > 2:
                return page, None, f"the site's {kind.value} wall did not clear"
            await self.commands.wall(state, f"step-wall[{there}:{self._walls[there]}]", node_id, meter,
                                     "the step-by-step agent",
                                     WallRecord(site=there, kind=kind, url=seen.url, at=self.deps.clock.now()))
            if kind is WallKind.SIGN_IN:
                self._forget_basket(there)
            # signed in now: the goal's own link again, not the sign-in page the site sent us to
            signing = re.search(r"log-?in|sign-?in|session|auth", urlsplit(seen.url).path, re.IGNORECASE)
            page = await self._reopen(page, site_url(state, there) if signing else seen.url)

    # --- the way, kept to be taken again ------------------------------------------------

    def _note_typed(self, name: str, action: Mapping[str, Any], seen: _Seen, outcome: str, now: str) -> None:
        """Keep track of a value put in a field and not yet applied by a button, Enter or a new address."""

        if name in ("click", "goto"):
            element = None
            if name == "click":
                try:
                    element = self._element(action.get("index"))
                except (KeyError, TypeError, ValueError):
                    return
            if element is not None and element.descriptor.role == "button":
                self._typed.clear()
                return
            for url, (_, value, *_) in list(self._typed.items()):
                if value and value in unquote_plus(now):  # the address carries it: applied
                    del self._typed[url]
            return
        if name not in ("type", "select") or outcome != "ok" or action.get("submit") or now != seen.url:
            if outcome.startswith("ok, Enter") or (name in ("type", "select") and now != seen.url):
                self._typed.clear()
            return
        element = self._element(action.get("index"))
        value = str(action.get("text" if name == "type" else "value", ""))
        earlier = self._typed.get(seen.url)
        before = earlier[2] if earlier and earlier[0] == element.descriptor.name else str(element.value or "")
        button = next((e.descriptor.name or "" for e in seen.elements if e.descriptor.role == "button"
                       and _FILTER_BUTTON.match(e.descriptor.name or "")), "")
        self._typed[seen.url] = (element.descriptor.name or element.descriptor.role, value[:80], before[:80],
                                 _but_fields(seen.full), button)

    def _unapplied(self) -> list[tuple[str, str, str, str, str]]:
        """What was typed and never applied: every such field on a question, else only those a filter applies
        (a form that sends a change may be filled and rightly left unsent)."""

        only_reading = self._asks_no_change()
        return [held for held in self._typed.values() if only_reading or held[4]]

    def _applied(self, seen: _Seen) -> None:
        """A page whose text changed since a field was typed filters as you type: nothing is left to apply."""

        held = self._typed.get(seen.url)
        if held is not None and held[3] != _but_fields(seen.full):
            del self._typed[seen.url]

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

    def _forget_basket(self, site: str) -> None:
        """Signing in may start a new session with an empty basket: what was put in one may be put in again."""

        for key in self.state.journal.keys():
            if key.startswith("sent:step:") and (entry := self.state.journal.get(key)) and entry.get("basket") == site:
                self.state.journal.record(key, void=True)

    def _onward(self, url: str) -> str | None:
        """Where a sign-in page leads, when the person is already signed in there. Once until a page gets past it,
        so a session the site no longer takes is asked for again instead."""

        signed_in = getattr(self.deps.browser, "signed_in", None)
        if url in self._went_on or signed_in is None or not signed_in(url):
            return None
        self._went_on.add(url)
        query = parse_qs(urlsplit(url).query)
        for name in ("next", "return", "returnto", "return_to", "redirect", "redirect_uri", "continue"):
            if values := query.get(name):
                target = urljoin(url, values[0])
                if site_key(target) == site_key(url) and self._on_task(target) \
                        and urlsplit(target).path != urlsplit(url).path:
                    return target
        return None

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
                                  listed=self.listed.entries[-40:], script=self._script_out)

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
        # arithmetic last: it may use what Hydra has added up for another field (a grand total over parts)
        for name, kind in sorted(fields, key=lambda f: isinstance(computed.get(f[0]), str)):
            expression = computed.get(name)
            if expression and kind in ("number", "integer") and (
                    self._stated_outright(given.get(name), expression, seen) or self._script_gave(given.get(name))):
                expression = None  # a page, or a script over the pages, states the figure: how it was also worked out
            if given.get(name) is None and not expression:
                problems.append(f"the answer has no {name}")
                continue
            if kind in ("number", "integer") and isinstance(expression, (Mapping, list)):
                value, expression, why = self._added(expression if isinstance(expression, list) else [expression], seen)
                why = why and f"{name}: {why}"
            elif kind in ("number", "integer") and expression \
                    and self.listed.hand_sum_of_rows(str(expression), stated_counts(self.state.goal)):
                value, why = None, f"{name}: you added listed rows by hand; {HOW}"
            else:
                value, why = checked_value(name, kind, given.get(name), str(expression) if expression else None,
                                           seen, self.today)
                if why and expression and self.listed.entries:
                    why += f". For a total over listed rows, {HOW}"
            if why:
                problems.append(why)
                continue
            if isinstance(expression, str) and isinstance(value, (int, float)) or name in computed:
                seen += f"\n{value}"
            answer[name] = value
            if expression:
                used[name] = str(expression)
        return answer, used, problems

    def _added(self, parts: Sequence[Any], seen: str) -> tuple[float | int | None, str, str]:
        """(the total, how it was made, why not): sums over tables' columns, which Hydra adds, plus arithmetic over
        figures that stand in no table."""

        specs = [p for p in parts if isinstance(p, Mapping)]
        sums = [p for p in parts if isinstance(p, str)]
        if not parts or len(specs) + len(sums) != len(parts):
            return None, "", HOW
        total: float = 0
        how: list[str] = []
        if specs:
            value, made, why = self.listed.total(specs)
            if value is None:
                return None, "", why
            total, how = value, [made]
        for expression in sums:
            if self.listed.hand_sum_of_rows(expression, stated_counts(self.state.goal)):
                return None, "", f"you added listed rows by hand in {expression[:60]!r}; {HOW}"
            figure = computed_value(expression, numbers_in(seen) | converted(seen))
            if figure is None:
                return None, "", f"{expression[:60]!r} uses figures you did not see, or is not arithmetic"
            total += figure
            how.append(expression)
        total = round(total, 6)
        return int(total) if total == int(total) else total, " + ".join(how), ""

    def _script_gave(self, value: Any) -> bool:
        """The figure is in what a read script returned, and is not one written in its code."""

        if value is None or isinstance(value, bool):
            return False
        try:
            number = float(re.sub(r"[,'\u2019 ]", "", str(value)))
        except ValueError:
            return False
        return any(abs(number) in numbers_in(page) for page in self.pages_seen if "\nSCRIPT RESULT\n" in page)

    @staticmethod
    def _stated_outright(value: Any, expression: Any, seen: str) -> bool:
        """The figure given stands on a page (not a mere small count), and the arithmetic offered comes to it."""

        if value is None or isinstance(value, bool) or isinstance(expression, (Mapping, list)):
            return False
        try:
            number = float(re.sub(r"[,'\u2019 ]", "", str(value)))
        except ValueError:
            return False
        worked = computed_value(str(expression), numbers_in(str(expression)))
        return worked is not None and abs(worked - number) < 0.005 and abs(number) in numbers_in(seen)

    # --- seeing ----------------------------------------------------------------------

    async def _observe(self, page: Page) -> _Seen:
        arrived = getattr(page, "arrived", None)
        if arrived is None or not arrived():  # a page just opened, nothing done on it since, was waited for
            await page.settle()
        snapshot = await page.snapshot()
        text = snapshot.text
        read = getattr(page, "read_text", None)
        if read is not None:
            text = await read(max_chars=READ_CHARS) or text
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
                parts.append(f'value="{_short(str(value), 80)}"')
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
        # a page off the task states nothing: it grounds no value and is shown to no model, the check included
        if self._on_task(snapshot.url) and (not self.pages_seen or self.pages_seen[-1] != stated):
            self.pages_seen.append(stated)
        full = text
        query, start = self._find, self._from
        self._find, self._from = "", 0
        hidden: list[str] = []
        if query and (words := re.findall(r"\w+", query.casefold())):
            hidden = [line for line in lines[MAX_ELEMENTS:] if all(w in line.casefold() for w in words)][:40]
        shown = lines[:MAX_ELEMENTS] + hidden
        if len(lines) > len(shown):
            shown.append(f"({len(lines) - len(shown)} more elements are not listed: use find to see them)")
        self.listed.see(snapshot.url, full,
                        [urljoin(snapshot.url, e.descriptor.target) for e in elements
                         if e.descriptor.role == "link" and e.descriptor.target],
                        [e.descriptor.name or "" for e in elements if e.descriptor.role == "button"],
                        len(full) >= READ_CHARS)
        view = compact(full)
        start = start if start < len(view) else 0
        text = view[start:start + TEXT_CHARS]
        if start:
            text = f"(this part starts at character {start} of {len(view)})\n{text}"
        if len(view) > start + TEXT_CHARS:
            self._next = start + TEXT_CHARS
            text += (f"\n(the page goes on for {len(view) - start - TEXT_CHARS} more characters: "
                     "use find, more, a filter or a next-page link)")
        else:
            self._next = 0
        if query:
            found = lines_with(view, query) or "(no line of this page holds those words)"
            text = f"LINES OF THIS PAGE WITH {query[:100]!r}:\n{found}\n\nTHE PAGE:\n{text[:6000]}"
        return _Seen(snapshot.url, snapshot.title, snapshot.state, text, elements, tuple(shown), full)

    @staticmethod
    async def _listed(page: Page, snapshot: Snapshot) -> tuple[ElementCandidate, ...]:
        """Every visible control of the page, not only those on screen."""

        items = getattr(page, "items", None)
        if items is None:
            return tuple(e for e in snapshot.elements if e.visible)[:KEPT_ELEMENTS]
        found = await items(viewport=False, structural=False)
        return tuple(
            ElementCandidate(handle=i.handle, descriptor=i.descriptor, visible=True,
                             enabled=bool(i.state.get("enabled", True)),
                             value=(("checked" if i.state.get("checked") else "unchecked")
                                    if "checked" in i.state else i.state.get("value")))
            for i in found if i.interactive and i.state.get("visible", True))[:KEPT_ELEMENTS]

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
        if name == "find":
            self._find = " ".join(str(action.get("text", "")).split())[:200]
            return f"find {self._find[:80]!r}", "the matching lines are shown with the page" if self._find \
                else "nothing to do: no words given"
        if name in ("more", "scroll"):
            self._from = self._next
            return "more", "the next part of the text is shown" if self._next else \
                "nothing to do: all of the page's text was already shown"
        if name == "script":
            meter.charge_step()
            return "script", await self._script(page, seen, str(action.get("code") or ""))
        meter.charge_step()
        before = {r.id for r in await page.captured_requests()}
        if name == "goto":
            target = urljoin(seen.url, str(action.get("url") or ""))
            if not self._on_task(target):
                return f"goto {target[:200]}", "not opened: the task does not name that site"
            loaded = await page.goto(target)
            held = await self._held(page, before, None, "", node_id, meter)
            if not held and loaded is not None and loaded.state is PageState.ERROR:
                return f"goto {target[:200]}", "not opened: the page did not load"
            return f"goto {target[:200]}", held or "opened"
        if name == "back":
            report = await page.act(HumanStep(verb=Verb.BACK), None)
            return "back", "ok" if report.performed else report.detail[:200]
        element = self._element(action.get("index"))
        d = element.descriptor
        label = f'{name} [{action.get("index")}] {d.role} "{(d.name or "")[:80]}"'
        if d.target and not self._on_task(urljoin(seen.url, d.target)):  # a link or a form of another site
            return label, "not opened: it leaves for a site the task does not name"
        if name == "click":
            pressed = await self._press(page, element, before, node_id, meter)
            return label, pressed + await self._slowed(page, before)
        if name == "type":
            if is_secret_field(element):
                return label, "not typed: Hydra signs in itself; never type a password or code"
            text = str(action.get("text", ""))
            label = f"{label} {_short(text, 80)!r}"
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
                held = await self._held(page, before, element, "Enter", node_id, meter, was=seen.url)
                return label, (held or "ok, Enter pressed") + await self._slowed(page, before)
            return label, "ok"
        if name in ("select", "check"):
            if name == "select":
                wanted = str(action.get("value", ""))
            else:
                wanted = "true" if action.get("checked", True) not in (False, "false") else "false"
                if d.role in ("checkbox", "radio", "switch") and element.value == (
                        "checked" if wanted == "true" else "unchecked"):
                    return label, "nothing to do: it is already " + str(element.value)
            label = f"{label} {_short(wanted, 80)!r}"
            report = await page.act(HumanStep(verb=Verb.CHOOSE, target=d, value=ParamRef(name="value")),
                                    element.handle, value=wanted)
            await page.settle()
            held = await self._held(page, before, element, d.name or "", node_id, meter, was=seen.url)
            return label, held or ("ok" if report.performed else report.detail[:200])
        return name, "unknown action"

    async def _script(self, page: Page, seen: _Seen, code: str) -> str:
        """Run the model's read script over the page. What it returns is read like page text, except the
        figures the model itself wrote into the code: those ground nothing."""

        run = getattr(page, "run_script", None)
        if run is None:
            return "error: this page cannot run scripts"
        if not code.strip() or len(code) > SCRIPT_CODE_CHARS:
            return f"not run: give the code, at most {SCRIPT_CODE_CHARS} characters"
        self._route = None  # what a script read is not taken again without the model
        try:
            out = await run(code)
        except (Suspended, Cancelled):
            raise
        except Exception as error:
            return f"error: {str(error).splitlines()[0][:200] if str(error) else type(error).__name__}"
        self._script_out = out[:SCRIPT_CHARS] + (" ... (cut: return less)" if len(out) > SCRIPT_CHARS else "")
        written = numbers_in(code)
        grounded = _NUMBERS.sub(lambda m: "?" if numbers_in(m.group()) & written else m.group(), self._script_out)
        self.pages_seen.append(f"{seen.url}\nSCRIPT RESULT\n{grounded}")
        # its start in the history: two scripts that found different things are not the same step taken twice
        return f"returned {_short(' '.join(self._script_out.split()), 90)!r}, shown below the page"

    @staticmethod
    async def _slowed(page: Page, before: set[str]) -> str:
        """When the site answered "too often": wait as long as it says (half a minute at most), then say so."""

        here = urlsplit(await page.url()).netloc
        for request in await page.captured_requests():
            if request.id not in before and request.status == 429 and urlsplit(request.url).netloc == here:
                wait = min(retry_after(request.response_headers) or 5.0, 30.0)
                await asyncio.sleep(wait)
                return f"; the site answered 429, asked too often: Hydra waited {wait:.0f} s, so do it again"
        return ""

    def _asks_no_change(self) -> bool:
        intent = goal_intent(self.state.goal)
        return self._only_reading() or not (intent.actions or intent.requested)

    def _only_reading(self) -> bool:
        return self.read_only or self.state.options.read_only or goal_intent(self.state.goal).read_only

    def _on_task(self, url: str) -> bool:
        """A site the person's words name. Page text and links can name any other, which is never opened (SAF-44):
        following one would let a page steer this agent, or carry what it has read to someone else."""

        state = self.state
        named = (state.target or "", site_url(state, state.site or ""), *state.others)
        return urlsplit(url).scheme in ("http", "https") and site_key(url) in {site_key(u) for u in named if u}

    async def _press(self, page: Page, element: ElementCandidate, before: set[str], node_id: str,
                     meter: Meter) -> str:
        d = element.descriptor
        was = await page.url()
        if not self.read_only and hasattr(page, "allow_dialog"):
            page.allow_dialog = True  # "are you sure?": the gate still holds whatever the yes would send
        try:
            report = await page.act(HumanStep(verb=Verb.CLICK, target=d), element.handle)
            await page.settle()
        finally:
            if hasattr(page, "allow_dialog"):
                page.allow_dialog = False
        held = await self._held(page, before, element, d.name or "", node_id, meter, was=was)
        if held:
            return held
        if not report.performed and "covered by" in report.detail and d.role == "link" and d.target:
            # a sticky bar over a link: its address is opened, as the click would have done
            target = urljoin(was, d.target)
            if self._on_task(target) and target.split("#", 1)[0] != was.split("#", 1)[0]:
                await page.goto(target)
                return await self._held(page, before, None, "", node_id, meter) or "ok"
        if report.performed:
            self._opener = element
        return "ok" if report.performed else report.detail[:200]

    async def _held(self, page: Page, before: set[str], element: ElementCandidate | None, label: str,
                    node_id: str, meter: Meter, *, was: str = "") -> str:
        """What became of a change the last act tried to send; "" when it tried none.

        ``was`` is the page's address before the act.
        """

        sent = [r for r in await page.captured_requests() if r.id not in before]
        new = [r for r in sent if r.held]
        documents = [r for r in new if r.resource_type == "document"]
        here = urlsplit(await page.url()).netloc
        changes = documents or [r for r in new if r.method.upper() in _WRITES and urlsplit(r.url).netloc == here
                                and r.resource_type not in ("ping", "beacon", "websocket")]
        if not documents and self._asks_no_change():  # analytics stay unsent, and no one is asked about them
            changes = [r for r in changes if not self._analytics(r)]
        if not documents and self._only_reading() and any(
                r.resource_type == "document" and not r.held and r.method.upper() == "GET" for r in sent):
            return ""  # the press went to a new page; what its scripts also tried to send (a bot check) stays unsent
        if not changes:
            return ""
        if element is None:
            return "not sent: that address would change something; use the page's own button"
        if not documents and self._asks_no_change() and self._background(element, changes[0], was, await page.url()):
            return ""  # it stays unsent: the press did what it was for, and no one is asked about it
        return await self._change(page, element, label, changes[0], node_id, meter)

    @staticmethod
    def _analytics(request: CapturedRequest) -> bool:
        if _ANALYTICS_PATH.search(urlsplit(request.url).path):
            return True
        try:
            body = read_body(request.request_headers, request.request_body)
        except Unreadable:
            return False
        return body not in (None, {}, b"", "") and any(map(_ANALYTICS_FIELD.search, body_leaves(body)))

    def _background(self, element: ElementCandidate, request: CapturedRequest, was: str, now: str) -> bool:
        """A script's own request beside a press on a question: a consent banner's record of the choice, or one
        that cannot even be shown while the press visibly moved the page on."""

        if consent_button(element.descriptor.name or "", self._rows.get(element.handle, ""),
                          self.pages_seen[-1] if self.pages_seen else ""):
            return True
        if not was or was == now:
            return False
        try:
            read_body(request.request_headers, request.request_body)
        except Unreadable:
            return True
        return False

    # --- reading a change back (§14.7: confirm) ---------------------------------------

    def _marks(self, source: str) -> list[str]:
        lines = {" ".join(line.split()) for text in [*self.pages_seen, source] for line in text.splitlines()}
        return sorted(digest(line)[:16] for line in lines if line)[:4000]

    def _unsettled_changes(self) -> list[tuple[str, Mapping[str, Any]]]:
        """Changes that left and are not known to have happened, by the journal (so a restart keeps them)."""

        journal, found = self.state.journal, list[tuple[str, Mapping[str, Any]]]()
        for key in journal.keys():
            entry = (journal.get(key) or {}) if key.startswith("stepwrite:") else {}
            if (entry.get("stage") == "committing" or entry.get("write_state") == WriteState.UNCONFIRMED.value) \
                    and not self._undoable(str(entry.get("intent_id"))):
                found.append((key, entry))
        return found

    async def _confirm_by_page(self, seen: _Seen, said: str, node_id: str) -> str:
        """The step agent shows where the site lists a change whose reply did not say it happened. The line must
        be on this page, must not have stood on any page before the send, and must name what was sent."""

        state, deps = self.state, self.deps
        words = " ".join(said.split()).casefold()
        lines = [" ".join(line.split()) for line in seen.full.splitlines()]
        line = next((text for text in lines if len(words) >= 8 and words in text.casefold()), None)
        if line is None:
            return "not confirmed: that line is not on this page"
        for key, entry in self._unsettled_changes():
            total = entry.get("total")
            if digest(line)[:16] in set(entry.get("before") or ()) or marks_of_the_change(
                    line, entry.get("sends") or (), float(total) if total is not None else None, self.today,
                    state.goal, entry.get("about") or ()) < 2:
                continue
            intent_id = str(entry.get("intent_id"))
            effect = next((e for e in await deps.store.effects(state.task.id) if e.intent_id == intent_id), None)
            if effect is None:
                continue
            record = Evidence(
                id=deps.ids.new_id("ev"), node=node_id, step=state.next_step(), at=deps.clock.now(),
                read_at=deps.clock.now(), rung=Rung.L1, capability=entry.get("capability"),
                action=ActionSummary(verb="confirm", description="the site lists the change"),
                observed=Observation(kind="value", value={"line": line[:500]}), source=SourceRef(url=seen.url))
            await keep_evidence(deps, state, (record,))
            await deps.store.put_effect(state.task.id, effect.evolve(state=EffectState.CONFIRMED, read_back=record.id))
            state.writes[key] = WriteOutcome(state=WriteState.CONFIRMED, intent_id=intent_id,
                                             detail="sent once; the site lists it")
            state.journal.record(key, write_state=WriteState.CONFIRMED.value, stage="done",
                                 detail="sent once; the site lists it", evidence=record.id)
            if signature := entry.get("signature"):
                state.journal.record(f"sent:step:{signature}", kind="sent", intent_id=intent_id, void=False, basket="")
            state.journal.record(f"did:{intent_id}", kind="did", state=WriteState.CONFIRMED.value,
                                 what=str(entry.get("what") or "a change"))
            await emit(deps, state, EventType.STEP, "confirmed: the site lists it", node=node_id,
                       write=WriteState.CONFIRMED.value)
            await checkpoint(deps, state, node_id, key)
            return "confirmed: the site lists it; go on with the rest of the task"
        return "not confirmed: that line stood there before the change, or does not name what was sent"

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
        if extra := self._ticked_extra():  # before a review step too: it would carry the choice on unseen
            return f"not sent: {extra!r} is ticked and the task did not ask for it; untick it, then press again"
        if self._search_by_post(page, element, method, url):
            step = f"search_{self.deps.ids.new_id('intent')}"
            sent = await self._send(page, element, step, ReadRequest(method=method, url_pattern=url, body_fields=fields))
            state.gate.clear(step)
            return "ok, searched" if sent is not None else "not sent: the page changed"
        # "Review order" posting to a review page is a step, as the form writer takes it; a "see" or "check"
        # button is one only when nothing in its words commits to anything.
        if (words and segments and set(re.findall(r"[a-z]+", segments[-1].lower())) & _REVIEW_STEP
                and (words[0] in _CONTINUE or "summary" in words
                     or words[0] in _LOOK and named.rank <= SideEffect.REVERSIBLE.rank)):
            # a step to the form's review page, as the form writer takes it: armed for exactly these fields
            step = f"review_{self.deps.ids.new_id('intent')}"
            sent = await self._send(page, element, step, guarded)
            state.gate.clear(step)
            return "the review page" if sent is not None else "not sent: the page changed"
        total = None
        # a removal pays nothing: the total on the page is what the thing cost, not the price of removing it
        if effect is not SideEffect.DESTRUCTIVE and not basket_step_in(effect, d.name or "", url):
            source = await self._page_text(page)
            ticked = any(e.descriptor.role in ("checkbox", "switch") and e.value == "checked" for e in self._elements)
            total = button_total(d.name or "", source) or card_total(source, fields, ticked) \
                or (None if ticked else unit_total(source, fields) or amount_total(source, fields)
                    or (row_total(self._rows.get(element.handle, "")) if effect is SideEffect.FINANCIAL else None))
        capability = commit_capability(site_key(url), d, effect, inputs={}, layout=await page.layout(),
                                       identity=page.identity)
        if refusal := await self._refusal(capability, method, url, fields, total):
            return f"not sent: {refusal}"
        if lacking := self._lacking(capability, fields):
            return f"not sent: the text does not hold {', '.join(lacking)}; write it in full first"
        return await self._offer(page, element, request, guarded, fields, capability, total, node_id, meter)

    def _search_by_post(self, page: Page, element: ElementCandidate, method: str, url: str) -> bool:
        """A search a site sends by POST reads: from a search box, to a search address, as the agent and in
        nobody's account, with nothing in its words that changes anything."""

        d = element.descriptor
        return (method == "POST" and getattr(page, "identity", None) is IdentityMode.AGENT
                and (d.role == "searchbox" or re.match(r"\s*search\b", d.name or "", re.IGNORECASE) is not None)
                and "search" in urlsplit(url).path.lower().split("/")
                and self.deps.classifier.classify(method=method, url=url, label=d.name, role=d.role,
                                                  declared=SideEffect.READ) is SideEffect.READ)

    async def _page_text(self, page: Page) -> str:
        read = getattr(page, "read_text", None)
        return (await read(max_chars=TEXT_CHARS) if read is not None else "") or (await page.snapshot()).text

    def _signature(self, method: str, url: str, fields: Mapping[str, Any]) -> str:
        return digest([method, site_key(url), urlsplit(url).path, {k: str(v) for k, v in fields.items()}])

    def _for_each(self, capability: Capability) -> bool:
        """The goal asks for every one with the verb this button says ("renew every loan", a "Renew" button)."""

        said = set(re.findall(r"[a-z]+", act_labels(capability).lower()))
        return any(verb.lower() in said for verb in _EVERY.findall(self.state.goal))

    def _asked_on_each_site(self, url: str, done: Sequence[Capability]) -> bool:
        """Whether the goal may ask the same act on this site too ("a van from A and an office at B"): it names
        this site and each one already written to, offers no choice between them, and compares nothing."""

        goal = self.state.goal
        named = {site_key(found.group()): found.start() for found in _NAMED_URL.finditer(goal)}
        here, written = site_key(url), {write.site for write in done}
        if here in written or here not in named or not written <= named.keys() or compares(goal):
            return False
        return not any(_CHOICE.search(goal[min(named[here], named[other]):max(named[here], named[other])])
                       for other in written)

    async def _refusal(self, capability: Capability, method: str, url: str, fields: Mapping[str, Any],
                       total: tuple[float, str] | None) -> str | None:
        """Why this change may not even be offered."""

        state, effect = self.state, capability.side_effect
        if self.read_only or state.options.read_only:
            self._unmade |= not goal_intent(state.goal).read_only
            return "this run only reads"
        if any(e.state in _UNSETTLED and not self._undoable(e.intent_id)
               for e in await self.deps.store.effects(state.task.id)):
            return "a change sent earlier is not confirmed; check it on the site, and send nothing more"
        if nothing_more_goes(state.writes):
            return "the person said no; send nothing"
        if state.journal.get(f"declined:step:{self._signature(method, url, fields)}"):
            return "the person already refused exactly that: change what they named, or send nothing"
        intent = goal_intent(state.goal)
        # A request worded in a way no list knows still reaches the person, who decides; a question
        # or a "do not" never leads to a payment or a removal.
        if effect in intent.forbidden or (intent.read_only and effect in (SideEffect.FINANCIAL,
                                                                          SideEffect.DESTRUCTIVE)):
            return "the task does not ask for that change"
        said = act_words(act_labels(capability))  # the same act again on the same site is a repeat, never shown
        if any(done.site == capability.site and said & act_words(act_labels(done))
               for done in self._done_before(capability, url)):
            return ("what that button does was already done, and nothing still asked needs it; never send it again. "
                    "If the task asks nothing else, reply done now")
        if (sent := state.journal.get(f"sent:step:{self._signature(method, url, fields)}")) and not sent.get("void"):
            return "that was already sent once"
        limit = getattr(state.inputs.get("max_price"), "value", state.inputs.get("max_price"))
        if total is not None and isinstance(limit, (int, float)) and total[0] > limit:
            return f"the total {total[1]} {total[0]:.2f} is above the limit of {limit:g} the task states"
        args = {path.removeprefix("$."): BoundArg(value, SourcePolicy.PAGE_OPTION) for path, value in fields.items()}
        report = check_variants(state.goal, args, Quote(), today=self.today)
        if report.mismatches:
            return "; ".join(report.mismatches)
        return None

    def _done_before(self, capability: Capability, url: str) -> list[Capability]:
        """The changes already made, when the task does not plainly ask for one more: such a change is always
        shown to the person, with what was done before on the card.

        A basket may need more than one change (add, then the quantity). The same act on the same site is
        refused; anything else ("buy each from whichever shop is cheaper") is the person's to judge.
        """

        state, effect = self.state, capability.side_effect
        intent = goal_intent(state.goal)
        confirmed = confirmed_writes(state)
        missing = unmet_actions(state.goal, confirmed)
        if confirmed and not basket_step_in(effect, act_labels(capability), url) \
                and (not missing or effect.rank >= SideEffect.SEND.rank
                     and len(unmet_actions(state.goal, [*confirmed, capability])) == len(missing)) \
                and not (self._asked_on_each_site(url, confirmed)
                         and (not intent.actions or len(unmet_actions(state.goal, [capability])) < len(intent.actions))) \
                and not (self._for_each(capability) and re.search(r"\d", urlsplit(url).path)):
            return list(confirmed)
        return []

    def _ticked_extra(self) -> str | None:
        """A ticked box for an extra (a newsletter, a donation, insurance) the task says nothing about."""

        goal = self.state.goal.casefold()
        for element in self._elements:
            d = element.descriptor
            if d.role in ("checkbox", "switch") and element.value == "checked" and (found := _EXTRA.search(d.name or "")) \
                    and found[0].casefold() not in goal:
                return (d.name or found[0])[:120]
        return None

    def _lacking(self, capability: Capability, fields: Mapping[str, Any]) -> list[str]:
        """What the goal asks a note or message to hold and the one about to be sent does not (§14.6.3)."""

        args = {path.removeprefix("$."): BoundArg(v, SourcePolicy.PAGE_OPTION) for path, v in fields.items()}
        found = checked(self.state.goal, capability, {}, args, {}, self.state.inputs, [])
        if found is None:
            return []
        _, kind, missing = found
        key = f"content:step:{kind}"
        told = int((self.state.journal.get(key) or {}).get("told", 0))
        self.state.journal.record(key, kind="content", what=kind, missing=list(missing), told=told + bool(missing))
        # The step agent reads pages, not records, so some of this code cannot check: asked twice, then the text
        # goes to the person as it is, and the run is not called verified.
        return list(missing) if told < 2 else []

    async def _send(self, page: Page, element: ElementCandidate, intent: str,
                    guarded: ExpectedRequest) -> list[CapturedRequest] | None:
        """Arm the gate for exactly this request and press again; None when the element is gone."""

        assert self.state.gate is not None
        handle = (await page.resolve(element.descriptor, write=True)).handle
        if handle is None and self._opener is not None:  # a box that closes itself on a press: opened again as before
            first = (await page.resolve(self._opener.descriptor)).handle
            if first is not None:
                await page.act(HumanStep(verb=Verb.CLICK, target=self._opener.descriptor), first)
                await page.settle()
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

    def _goes_ahead(self, capability: Capability, args: Mapping[str, BoundArg], card: PauseCard,
                    page_text: str) -> bool:
        """Whether this change goes without a card: the approval mode lets it through (only "payments" mode, only a
        step that can be undone and costs nothing) and the goal asks for changes. A slot is taken only when the goal
        says to book or hold one, so a page cannot talk the agent into one."""

        goal = self.state.goal
        if any(w.state is WriteState.DECLINED for w in self.state.writes.values()):
            return False  # after a "no", every further change is shown
        if goal_intent(goal).read_only or not self.deps.policy.waives(capability, validated=False, args=args,
                                                                       card=card, page=page_text):
            return False
        pressed = next(str(line.value) for line in card.lines if line.label == "press")
        return not _SLOT_WORDS.search(pressed) or _SLOT_WORDS.search(goal) is not None

    async def _offer(self, page: Page, element: ElementCandidate, request: CapturedRequest,
                     guarded: GuardedRequest, fields: Mapping[str, Any], capability: Capability,
                     total: tuple[float, str] | None, node_id: str, meter: Meter) -> str:
        state, deps, d, effect = self.state, self.deps, element.descriptor, capability.side_effect
        assert state.gate is not None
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
        repeats_done = self._done_before(capability, request.url)
        lines = [*([CardLine(label="already done in this run",
                             value="; ".join(f"{act_labels(c)} on {c.site}" for c in repeats_done)[:400])]
                   if repeats_done else []),
                 CardLine(label="press", value=(d.name or d.role)[:200]),
                 CardLine(label="sends", value=f"{guarded.method} {parts.path}"),
                 *(CardLine(label=name[:100], value=value) for name, value in sends.items()),
                 *([CardLine(label="total", value=f"{total[1]} {total[0]:.2f}")] if total else []),
                 CardLine(label="on the page", value=excerpt)]
        verb_key = capability.op_key
        card = PauseCard(reason=PauseReason(by_class.value) if by_class else PauseReason.UNVALIDATED_ACT,
                         title=f"{d.name or 'Send'} on {capability.site}"[:200], site=capability.site, side_effect=effect,
                         operation=verb_key, capability=capability.id, intent_id=intent_id, lines=tuple(lines),
                         bound=bound, asked_by=state.options.asked_by)
        args = {path.removeprefix("$."): BoundArg(v, SourcePolicy.PAGE_OPTION) for path, v in fields.items()}
        waived = not repeats_done and self._goes_ahead(capability, args, card, source)
        account = self.writes.account(state, capability)
        if not await self.writes.lease(state, node_id, meter, account):
            return "not sent: the account is in use by another task"

        async def finished(done: WriteState, detail: str, evidence: str | None = None) -> str:
            state.writes[key] = WriteOutcome(state=done, intent_id=intent_id, detail=detail)
            state.journal.record(key, kind="write", stage="done", write_state=done.value, intent_id=intent_id,
                                 detail=detail, evidence=evidence, capability=capability.id)
            await emit(deps, state, EventType.STEP, f"{d.name or 'send'}: {done.value} ({detail})", node=node_id,
                       write=done.value)
            if done in (WriteState.CONFIRMED, WriteState.UNCONFIRMED):  # told to a walk begun again: never again
                state.journal.record(f"did:{intent_id}", kind="did", state=done.value,
                                     what=f"{(d.name or 'send')[:80]} on {capability.site} "
                                          f"({', '.join(f'{k}={str(v)[:60]}' for k, v in sends.items())[:200]})")
            await checkpoint(deps, state, node_id, key)
            return f"{done.value}: {detail}"

        approval = None
        if waived:
            await emit(deps, state, EventType.STEP, f"{d.name or 'send'}: not asked, it can be undone and costs "
                       "nothing", node=node_id, decision="step")
        else:
            pause_id = await open_card(self.pauses, state, key, node_id, card)
            state.journal.record(key, kind="write", stage="paused", pause_id=pause_id, intent_id=intent_id,
                                 capability=capability.id)
            self._save()
            answered = await answer_for(deps, self.config, self.pauses, state, meter, pause_id)
            record, resolution = answered.record, answered.resolution
            if resolution.state is not PauseState.APPROVED or resolution.answer is None:
                why = "not approved"
                if resolution.state is PauseState.DECLINED:
                    said = resolution.answer.note if resolution.answer is not None else None
                    why = f"the person said no: {said}" if said else "the person said no"
                    state.journal.record(f"declined:step:{signature}", kind="declined", intent_id=intent_id)
                return await finished(WriteState.DECLINED, why)
            approval = approval_of(record, resolution.answer, verb_key, intent_id, bound)
        final = deps.policy.check_act(ActRequest(
            task_id=state.task.id, side_effect=effect, target_origin=origin, asked_by=state.options.asked_by,
            capability_id=capability.id, approval=approval, read_origins=frozenset(state.read_origins),
            write_origins=frozenset(state.write_origins)), waived=waived)
        if final.outcome != "allow":
            return await finished(WriteState.FAILED, f"refused at commit: {final.reason}; nothing was sent")
        ledger = EffectEntry(site=capability.site, intent_id=intent_id, operation=verb_key, at=deps.clock.now(),
                             cannot_undo=True)
        await deps.store.put_effect(state.task.id, ledger)
        state.journal.record(key, kind="write", stage="committing", intent_id=intent_id, capability=capability.id,
                             signature=signature, sends=[str(v)[:200] for v in sends.values()],
                             total=total[0] if total is not None else None,
                             about=things_named(source),
                             before=self._marks(source),  # the lines seen before: none of them shows it happened
                             what=f"{(d.name or 'send')[:80]} on {capability.site} "
                                  f"({', '.join(f'{k}={str(v)[:60]}' for k, v in sends.items())[:200]})")
        await checkpoint(deps, state, node_id, key)
        replies = await self._send(page, element, intent_id, guarded)
        left = bool(getattr(state.gate, "sent", lambda _: False)(intent_id))
        state.gate.clear(intent_id)
        asks_again = left and (await self._confirms_there(page, request.url) if guarded.method == "GET"
                               else await self._asks_to_confirm(page, request.url))
        step_on = left and not asks_again and await self._more_to_fill(page, guarded.method, d.name or "")
        if left and not asks_again and not step_on:
            state.journal.record(f"sent:step:{signature}", kind="sent", intent_id=intent_id, void=False,
                                 basket=site_key(request.url) if basket_step_in(effect, d.name or "", request.url) else "")
        status = next((r.status for r in reversed(replies or []) if r.status is not None), None)
        said = await self._page_text(page)
        answered_ok = status is not None and 200 <= status < 400 and not _DOUBT.search(said[:3000])
        if not left:
            done, detail = WriteState.FAILED, "nothing was sent"
        elif asks_again:
            done, detail = WriteState.FAILED, "that only opened a page that asks to confirm; press its button"
        elif step_on and status is not None and 200 <= status < 400:
            done, detail = WriteState.FAILED, "that was one step, not the end: fill in this page and go on"
        elif status is not None and 400 <= status < 500 and status not in _AMBIGUOUS:
            done, detail = WriteState.FAILED, f"the site refused it ({status})"
        elif answered_ok and (_SUCCESS.search(said) or set(_REFERENCE.findall(said)) - set(_REFERENCE.findall(excerpt))):
            done, detail = WriteState.CONFIRMED, "sent once; the site's reply confirms it"
        else:
            done, detail = WriteState.UNCONFIRMED, "sent, but the reply does not show whether it happened"
            if basket_add(effect, d.name or "", request.url):
                if answered_ok and (held := await self._in_basket(page, source, self._rows.get(element.handle, ""))) \
                        is not None:
                    done, detail, said = WriteState.CONFIRMED, "sent once; the basket holds it", held
                else:  # it can be taken out again, and an order shows the person what the basket holds
                    state.journal.record(f"undoable:{intent_id}", kind="undoable")
                    detail += "; look at the basket before you go on"
            elif basket_step_in(effect, d.name or "", request.url):  # a quantity or a line: undoable the same way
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


    async def _asks_to_confirm(self, page: Page, url: str) -> bool:
        """The reply to a form is a question with a button that does the thing: nothing is done until that button
        is pressed. Either "are you sure?" with a button that posts to a confirm address, or, on a reply that
        claims no success, a question with a "Yes" button that posts under the same address."""

        text = (await self._page_text(page))[:3000]
        sure = bool(_SURE.search(text))
        asked = "?" in text and not _SUCCESS.search(text)
        if not sure and not asked:
            return False
        here, sent = await page.url(), urlsplit(url).path
        parent = sent.rstrip("/").rsplit("/", 1)[0]
        for e in await self._listed(page, await page.snapshot()):
            if e.descriptor.role != "button" or not e.descriptor.target:
                continue
            path = urlsplit(urljoin(here, e.descriptor.target)).path
            name = e.descriptor.name or ""
            if path == sent:
                continue
            if sure and "confirm" in path or asked and parent and path.startswith(parent + "/") \
                    and _YES.match(name) and not _EXTRA.search(name):
                return True
        return False

    async def _more_to_fill(self, page: Page, method: str, name: str) -> bool:
        """The reply to a link, or to a "Next" or "Continue" button, is the next page of a form: it claims nothing
        done and has more to choose or type before a button."""

        words = re.findall(r"[a-z]+", name.lower())
        if method != "GET" and not (words and words[0] in _CONTINUE):
            return False
        if _SUCCESS.search((await self._page_text(page))[:3000]):
            return False
        roles = {e.descriptor.role for e in await self._listed(page, await page.snapshot())}
        return "button" in roles and (bool(roles & {"textbox", "combobox", "radio", "checkbox", "listbox", "spinbutton"})
                                      or _CHECK_PAGE.search((await self._page_text(page))[:3000]) is not None)

    async def _confirms_there(self, page: Page, url: str) -> bool:
        """A "delete" or "cancel" link that only showed a page whose own button sends the change."""

        here = await page.url()
        path = urlsplit(url).path
        if urlsplit(here).path != path:
            return False
        items = await self._listed(page, await page.snapshot())
        return any(e.descriptor.role == "button" and e.descriptor.target
                   and urlsplit(urljoin(here, e.descriptor.target)).path == path for e in items)

    async def _in_basket(self, page: Page, source: str, row: str = "") -> str | None:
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
        return text if basket_line(text, source, earlier, row) is not None else None


# --- when the step-by-step agent takes over -------------------------------------------


async def take_over(spine: Spine, state: RunState, report: StatusReport, values: list[TimedValue], text: str) -> bool:
    """Do the task step by step when the fast path did not, or check its answer; True: judge anew."""

    if state.stepped or state.dry_run or state.report is not None or state.journal.get("direct") is not None \
            or not (spine.deps.browser is not None and state.site is not None) or not getattr(spine.deps.model, "supports_steps", False):
        return False
    if report.status is RunStatus.BLOCKED or state.rate_limited_until:
        return False
    # the person's no, or their limit, ends the changing; what the goal asks to be told can still be read
    refused = nothing_more_goes(state.writes) or any("your limit" in w.detail for w in state.writes.values())
    fields = list(state.options.answer_fields)
    verify = report.status is RunStatus.VERIFIED
    if verify and (state.from_routine or state.writes or not (fields or text)
                   or any(kind == "array" for _, kind in fields) or _typed_by_the_site(state, values)):
        return False  # a saved routine stays free of model calls; a change is confirmed by the site
    if refused and not fields:
        return False  # nothing more may be sent and nothing is asked to be told: a step would change nothing
    if not unfilled(fields, values, text) and any(w.state is WriteState.UNCONFIRMED for w in state.writes.values()):
        return False  # sent once and not confirmed: stepping can send nothing and confirm nothing
    state.stepped = True
    proposed = None
    if verify:
        proposed = typed_answer(values, {"properties": {n: {"type": t} for n, t in fields}}, text) if fields \
            else {"answer": text}
    start = _read_from(state, values) if verify else (None if state.writes else state.target)
    read_only = verify or refused or state.options.read_only or state.together
    await emit(spine.deps, state, EventType.STEP, "checking the answer on the site" if verify
               else "going on step by step", node=state.root, decision="step")
    stepper = Stepper(spine.deps, spine.config, state, spine.commands, spine.writes, spine.pauses)
    try:
        outcome = await stepper.run(state.root, state.meter, fields=fields, read_only=read_only, start=start,
                                    proposed=proposed)
        asked = state.journal.get("look_first")
        if asked and outcome.status != "answered" and not outcome.answer and not state.writes:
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
    if verify and outcome.status == "answered" and same_reading(outcome.answer, proposed or {}):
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


__all__ = ["Outcome", "Stepper", "basket_add", "basket_line", "card_total", "checked_value", "compact", "computed_value",
           "consent_button", "invented", "lines_with", "replay_trail", "take_over"]
