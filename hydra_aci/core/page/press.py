"""Press a page's own buttons through to the write they send, where it cannot leave (§15.1.5, §16.2).

Why: a booking behind script has no form and no published call, so the only way to learn what its
button sends, or to show it before the person says yes, is to press it on a page whose gate holds every
state-changing request. The held request is the proof: a path counts only when the request it would
send is the wanted one, so a wrong row, a moved button or a new layout costs a press, never a wrong
write. Page words only order what to try; they are never followed.

The search: bring the record on screen (a day carousel's "next"), press the controls of the rows that
show most of its values, then what each press reveals (a menu, a sheet, a confirmation), until a held
request is the wanted one. A press that would write something else is never followed further.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ..ports import CapturedRequest, ElementCandidate, Page, Snapshot
from ..schema import ElementDescriptor, HumanStep, Layout, PageState, ParamRef, Verb
from .matching import fold

__all__ = ["Pressed", "Pressing", "clean", "press_through"]

MAX_TURNS = 14  # "next" presses to bring the record on screen: two weeks of a day carousel
MAX_PRESSES = 60
DEPTH = 3  # a menu, its booking button, the confirmation
_SIBLINGS = 4  # controls tried at one step
_PRESSABLE = frozenset({"button", "clickable", "menuitem", "menuitemradio", "tab", "link"})
_TEXT_ROLES = frozenset({"textbox", "searchbox", "combobox", "spinbutton"})
_ONWARD = re.compile(r"\b(next|later|forward|following|more dates)\b")
_ARROWS = frozenset({"›", "»", "→", ">", "▶"})
_DISCLOSE = frozenset({"⋯", "…", "...", "•••", "⋮", "︙"})
_OPENS = re.compile(r"\b(more|details|options|actions|menu|view|show)\b")
_ACTS = re.compile(r"\b(book|reserve|confirm|yes|order|buy|register|rsvp|join|enrol|enroll|sign up|submit|send|"
                   r"continue|ok|select|choose|add)\b")
# Never pressed unless the goal asks for exactly that: backing out, leaving, accepting terms, removing.
_AVOID = ("back", "close", "cancel", "no", "dismiss", "not now", "never mind", "previous", "prev", "earlier",
          "log in", "login", "sign in", "log out", "logout", "sign out", "accept", "agree", "terms", "subscribe",
          "unsubscribe", "delete", "remove")
_CHROME = ("banner", "navigation", "contentinfo")  # the site's own menus: never where a record is acted on
_FIELD_WORDS = {"name": ("name",), "person_name": ("name",), "email": ("email", "e mail"),
                "phone": ("phone", "mobile", "telephone")}


@dataclass(frozen=True)
class Pressing:
    """What the presses are for."""

    wanted: Callable[[CapturedRequest], bool]  # the held request that ends the search
    record: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # field -> the forms it may be shown in
    dates: tuple[str, ...] = ()  # the record's date as a page may show it: a view must show one
    verbs: tuple[str, ...] = ()  # the goal's own verbs
    # input name -> (its field when already known, what to type if the page holds something else)
    values: Mapping[str, tuple[ElementDescriptor | None, str]] = field(default_factory=dict)
    labels: tuple[str, ...] = ()  # of a path that worked before: tried first


@dataclass(frozen=True)
class Pressed:
    """A path to the wanted request; nothing of it was sent."""

    steps: tuple[HumanStep, ...]  # fields typed, onward presses, then the presses: the last one sends
    request: CapturedRequest  # held by the gate
    record_text: str  # the row or card the first press was in, as shown
    asked: str  # what the page showed before the last press ("Book Spin on Thursday at 07:30?")
    fields: tuple[tuple[ElementDescriptor, str], ...]  # the page's text fields and what they held
    layout: Layout


def clean(descriptor: ElementDescriptor) -> ElementDescriptor:
    """What a stored step keeps of an element: no neighbouring text or vector ids."""

    return descriptor.evolve(near=(), name_vec=None)


def _click(descriptor: ElementDescriptor) -> HumanStep:
    return HumanStep(verb=Verb.CLICK, target=clean(descriptor))


def _shape(label: str) -> str:
    """A label without its figures, so "Book Spin 07:30" and "Book Yoga 12:15" compare by their words."""

    return " ".join(w for w in fold(label).split() if not w.isdigit())


def _shown(forms: Sequence[str], folded: str) -> bool:
    return any(f" {fold(form)} " in folded for form in forms if fold(form))


class _Search:
    def __init__(self, page: Page, url: str, goal: Pressing, budget_s: float) -> None:
        self.page = page
        self.url = url
        self.goal = goal
        self.deadline = asyncio.get_running_loop().time() + budget_s
        self.presses = 0
        self.typed: list[HumanStep] = []
        self.verbs = {fold(v) for v in goal.verbs}
        self.avoid = tuple(w for w in _AVOID if w not in self.verbs)
        self.labels = {_shape(label) for label in goal.labels} - {""}

    def spent(self) -> bool:
        return self.presses >= MAX_PRESSES or asyncio.get_running_loop().time() >= self.deadline

    # -- the page -------------------------------------------------------------------

    async def load(self, turns: Sequence[HumanStep]) -> Snapshot | None:
        """A clean page with the fields filled and the onward presses made again; None if that fails."""

        report = await self.page.goto(self.url)
        if report.state is PageState.ERROR:
            return None
        await self.page.settle()
        if report.state is PageState.OVERLAY and (close := getattr(self.page, "close_overlay", None)) is not None:
            await close()
        await self._fill()
        for step in turns:
            assert step.target is not None
            if not await self.press(step.target):
                return None
        return await self.page.snapshot()

    async def _fill(self) -> None:
        """Type the wanted values into the fields that hold something else."""

        self.typed = []
        for name, (known, text) in self.goal.values.items():
            target = known
            if target is not None:
                handle = (await self.page.resolve(target, write=True)).handle
            else:
                found = self._labelled(name, await self.page.snapshot())
                handle, target = (found.handle, found.descriptor) if found is not None else (None, None)
            if handle is None or target is None or (await self.page.read_value(handle) or "") == text:
                continue
            step = HumanStep(verb=Verb.TYPE, target=clean(target), value=ParamRef(name=name))
            if (await self.page.act(step, handle, value=text)).performed:
                self.typed.append(step)
        await self.page.settle()

    @staticmethod
    def _labelled(name: str, snapshot: Snapshot) -> ElementCandidate | None:
        """The one text field whose label names this input."""

        words = _FIELD_WORDS.get(name, (fold(name.replace("_", " ")),))
        matches = [e for e in snapshot.elements if e.descriptor.role in _TEXT_ROLES and e.enabled
                   and any(f" {word} " in f" {fold(e.descriptor.name)} " for word in words)]
        return matches[0] if len(matches) == 1 else None

    async def press(self, target: ElementDescriptor, handle: str | None = None) -> bool:
        if handle is None:
            handle = (await self.page.resolve(target, write=True)).handle
        if handle is None:
            return False
        if hasattr(self.page, "allow_dialog"):
            self.page.allow_dialog = True  # "are you sure?": nothing can leave this page, so yes is safe
        self.presses += 1
        report = await self.page.act(_click(target), handle)
        await self.page.settle()
        return report.performed

    # -- what to press --------------------------------------------------------------

    def pressable(self, element: ElementCandidate) -> bool:
        d = element.descriptor
        if d.role not in _PRESSABLE or not element.enabled or not element.visible:
            return False
        if d.role == "link" and d.target:  # a link elsewhere navigates; only "#" acts like a button
            there, here = urlsplit(d.target), urlsplit(self.url)
            if there.netloc not in ("", here.netloc) or there.path not in ("", here.path) \
                    or there.query not in ("", here.query):
                return False
        if any(part in (d.region or "").split(" > ")[0] for part in _CHROME) or " > navigation" in (d.region or ""):
            return False
        words = f" {fold(d.name)} "
        return not any(f" {word} " in words for word in self.avoid) and not _ONWARD.search(fold(d.name))

    def rank(self, element: ElementCandidate) -> int:
        name = element.descriptor.name or ""
        folded = fold(name)
        if _shape(name) in self.labels:
            return 0
        if any(f" {verb} " in f" {folded} " for verb in self.verbs):
            return 1
        if _ACTS.search(folded):
            return 2
        if name.strip() in _DISCLOSE or _OPENS.search(folded) or element.descriptor.attrs.get("aria-haspopup"):
            return 3
        return 4

    def on_screen(self, snapshot: Snapshot) -> bool:
        return not self.goal.dates or _shown(self.goal.dates, f" {fold(snapshot.text)} ")

    async def openers(self, snapshot: Snapshot) -> list[tuple[ElementCandidate, str]]:
        """The controls of the rows showing most of the record, with each row's text."""

        controls = [e for e in snapshot.elements if self.pressable(e)]
        read = getattr(self.page, "record_texts", None)
        texts: Mapping[str, str] = await read([e.handle for e in controls]) if read is not None else {}
        scored: list[tuple[int, int, int, ElementCandidate, str]] = []
        for order, element in enumerate(controls):
            d = element.descriptor
            text = texts.get(element.handle, "")
            folded = f" {fold(' '.join(filter(None, (text, d.name, d.row_key))))} "
            score = sum(1 for forms in self.goal.record.values() if _shown(forms, folded))
            scored.append((score, self.rank(element), order, element, text))
        if not scored:
            return []
        if self.goal.record:
            best = max(s[0] for s in scored)
            scored = [s for s in scored if s[0] == best and best > 0]
        else:
            scored = [s for s in scored if s[1] <= 2]  # no record to look for: only what says it acts
        ordered = [(element, text) for _, _, _, element, text in sorted(scored, key=lambda s: (s[1], s[2]))]
        return ordered[:_SIBLINGS] if self.goal.record else ordered  # unknown record: each row's own control

    def onward(self, snapshot: Snapshot) -> ElementCandidate | None:
        return next((e for e in snapshot.elements
                     if e.descriptor.role in ("button", "clickable", "link") and e.enabled and e.visible
                     and (_ONWARD.search(fold(e.descriptor.name)) or (e.descriptor.name or "").strip() in _ARROWS)),
                    None)

    # -- the search -------------------------------------------------------------------

    async def run(self) -> Pressed | None:
        turns: list[HumanStep] = []
        snapshot = await self.load(turns)
        seen: set[str] = set()
        while snapshot is not None and not self.spent():
            fresh = True
            if self.on_screen(snapshot):
                for opener, text in await self.openers(snapshot):
                    if not fresh:  # the last try changed the page: start over
                        again = await self.load(turns)
                        found_again = None if again is None else await self.page.resolve(opener.descriptor, write=True)
                        if again is None or found_again is None or found_again.handle is None:
                            break
                        opener, snapshot = self._at(again, found_again.handle, opener), again
                    fresh = False
                    found = await self.follow(turns, [opener], snapshot, DEPTH, text, "")
                    if found is not None or self.spent():
                        return found
            if not fresh:
                snapshot = await self.load(turns)
                if snapshot is None:
                    return None
            onward = self.onward(snapshot)
            view = re.sub(r"\[\w+\]", "", snapshot.text)  # element ids change between loads
            if onward is None or len(turns) >= MAX_TURNS or view in seen:
                return None
            seen.add(view)
            step = _click(onward.descriptor)
            if not await self.press(onward.descriptor, onward.handle):
                return None
            turns.append(step)
            snapshot = await self.page.snapshot()
        return None

    @staticmethod
    def _at(snapshot: Snapshot, handle: str, fallback: ElementCandidate) -> ElementCandidate:
        return next((e for e in snapshot.elements if e.handle == handle), fallback)

    async def follow(self, turns: Sequence[HumanStep], path: list[ElementCandidate], before: Snapshot, depth: int,
                     record_text: str, asked: str) -> Pressed | None:
        """Press the last control of ``path``; a held wanted request ends it, else try what appeared."""

        if self.spent():
            return None
        element = path[-1]
        sent_before = {r.id for r in await self.page.captured_requests()}
        if not await self.press(element.descriptor, element.handle):
            return None
        held = [r for r in await self.page.captured_requests() if r.id not in sent_before and r.held]
        if held:
            wanted = next((r for r in held if self.goal.wanted(r)), None)
            if wanted is None:
                return None  # this press writes something else: go no further that way
            fields = tuple((clean(e.descriptor), e.value or "") for e in before.elements
                           if e.descriptor.role in _TEXT_ROLES)
            steps = (*self.typed, *turns, *(_click(e.descriptor) for e in path))
            return Pressed(tuple(steps), wanted, record_text, asked, fields, await self.page.layout())
        if depth <= 1:
            return None
        after = await self.page.snapshot()
        known = {e.descriptor.fingerprint for e in before.elements}
        appeared = sorted((e for e in after.elements if e.descriptor.fingerprint not in known and self.pressable(e)),
                          key=self.rank)[:_SIBLINGS]
        lines = set(before.text.splitlines())
        shown = " ".join(line.strip() for line in after.text.splitlines()
                         if line not in lines and not re.match(r"\s*\[\w+\]", line) and line.strip() != "dialog")
        for index, control in enumerate(appeared):
            if index:  # the page changed: walk the path again
                walked = await self._walk(turns, path)
                if walked is None:
                    return None
                after = walked
                found = await self.page.resolve(control.descriptor, write=True)
                if found.handle is None:
                    continue
                control = self._at(after, found.handle, control)
            done = await self.follow(turns, [*path, control], after, depth - 1, record_text, shown[:300])
            if done is not None or self.spent():
                return done
        return None

    async def _walk(self, turns: Sequence[HumanStep], path: Sequence[ElementCandidate]) -> Snapshot | None:
        if await self.load(turns) is None:
            return None
        for element in path:
            if not await self.press(element.descriptor):
                return None
        return await self.page.snapshot()


async def press_through(page: Page, url: str, goal: Pressing, *, budget_s: float = 30.0) -> Pressed | None:
    """The path from ``url`` to the wanted request on ``page``, or None.

    ``page`` must have no write gate: everything state-changing it tries is held, never sent.
    """

    return await _Search(page, url, goal, budget_s).run()
