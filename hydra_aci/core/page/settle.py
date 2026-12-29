"""Wait for the step's effect, then say what state the page is in (§14.2).

Why expectation first: in report 10 §2.2 every passive wait was false-early on
some page (the composite failed 6 of 16 held-out runs), while checking the
exact expectation was never wrong. The composite (step requests, causal timers,
animations, busy markers, quiet DOM, two frames) only times weak steps, whose
check stays ``unsure``. An expectation that already held before the act proves
nothing about it, so then the page must also go quiet.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..ports import SettleReport
from ..schema import Expectation, PageState, Verdict, constants, url_matches
from . import config, expect as expectations, matching
from .frames import Frame, PageGone, PageUnresponsive

if TYPE_CHECKING:
    from .page import HydraPage

logger = logging.getLogger("hydra_aci.core.page")

_LOGIN_HINT = re.compile(r"log[-_ ]?in|sign[-_ ]?in|anmelden|connexion|iniciar[ -]sesi", re.I)
_PRIVATE = re.compile("|".join(f"(?:{p})" for p in config.PRIVATE_CONSENT), re.I)
_CONSENT_FRAME = re.compile(r"consent|cookie|privacy|cmp|gdpr", re.I)
_CLOSE = re.compile(config.CLOSE_NAMES, re.I)
_RAF = "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))"


def button_text(name: str) -> str:
    return " ".join(name.split()).strip(" .!>\u203a\u2192").casefold()


def is_private_choice(name: str) -> bool:
    """The most private consent choice; never one that accepts."""

    return _PRIVATE.fullmatch(button_text(name)) is not None


async def probe(page: HydraPage) -> dict[str, Any]:
    """The settle signals, aggregated over every frame."""

    total: dict[str, Any] = {"ready": "complete", "quietMs": float("inf"), "anims": 0, "busy": False, "timers": 0}
    for frame in page.frames.all():
        try:
            signals = await page.frames.call(frame, "settle")
        except (PageGone, PageUnresponsive):
            if frame.key == "":
                total["ready"] = "loading"
            continue
        if signals["ready"] == "loading" and frame.key == "":
            total["ready"] = "loading"
        total["quietMs"] = min(total["quietMs"], signals["quietMs"])
        total["anims"] += signals["anims"]
        total["busy"] = total["busy"] or signals["busy"]
        total["timers"] += signals["timers"]
    return total


def _moving(page: HydraPage, signals: dict[str, Any]) -> bool:
    return bool(signals["ready"] == "loading" or signals["anims"] or signals["busy"] or signals["timers"]
                or signals["quietMs"] < config.SETTLE_QUIET_MS or page.capture.busy(page.mark_seq))


async def quiet(page: HydraPage, deadline: float) -> None:
    loop = asyncio.get_running_loop()
    while True:
        signals = await probe(page)
        if not _moving(page, signals):
            main = page.frames.get("")
            if main is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(page.frames.main.send(
                        "Runtime.evaluate", {"expression": _RAF, "awaitPromise": True, "returnByValue": True}), 0.5)
            if not _moving(page, await probe(page)):
                return
        if loop.time() >= deadline:
            return
        await asyncio.sleep(config.SETTLE_POLL_S)


def held_before(page: HydraPage, expect: Expectation) -> bool:
    """True when the expectation's checkable parts already held before the act."""

    parts = expect.exact_parts()
    if not parts or not set(parts) <= {"url", "element", "element_gone"} or not page.before.taken:
        return False
    descriptors = page.before.descriptors()
    if any(d is not None and d.role in ("row", "cell", "listitem", "article", "img")
           for d in (expect.element, expect.element_gone)):
        return True  # rows were not read before the act: wait for quiet as well
    for part in parts:
        if part == "url" and not url_matches(expect.url or "", page.before.url):
            return False
        if part == "element" and matching.presence(expect.element, descriptors) < constants.BIND_SCORE_READ:  # type: ignore[arg-type]
            return False
        if part == "element_gone" and matching.presence(expect.element_gone, descriptors) >= matching.PRESENT_FLOOR:  # type: ignore[arg-type]
            return False
    return True


async def settle(page: HydraPage, *, timeout_s: float, expect: Expectation | None) -> SettleReport:
    loop = asyncio.get_running_loop()
    start = loop.time()
    deadline = start + timeout_s
    await answer_consent(page)
    if expect is not None and expect.is_exact:
        stale = held_before(page, expect)
        if stale:
            await quiet(page, deadline)
        while True:
            try:
                passed = (await expectations.check(page, expect)).verdict is Verdict.PASSED
            except (PageGone, PageUnresponsive):
                passed = False
            if passed:
                return SettleReport(PageState.LOADED, page.epoch, loop.time() - start)
            if loop.time() >= deadline:
                break
            if not page.capture.busy(page.mark_seq):
                state = await classify(page)
                if state in (PageState.WALL, PageState.LOGIN, PageState.ERROR):
                    return SettleReport(state, page.epoch, loop.time() - start)
                if state is PageState.OVERLAY:
                    await answer_consent(page)
            await asyncio.sleep(config.SETTLE_POLL_S)
    else:
        await quiet(page, deadline)
        if await answer_consent(page):
            await quiet(page, deadline)
    return SettleReport(await classify(page), page.epoch, loop.time() - start)


async def overlays(page: HydraPage) -> list[tuple[Frame, dict[str, Any]]]:
    found: list[tuple[Frame, dict[str, Any]]] = []
    for frame in page.frames.all():
        consent_frame = frame.parent_key is not None and bool(_CONSENT_FRAME.search(frame.url))
        if frame.parent_key is not None and not consent_frame:
            continue
        with contextlib.suppress(PageGone, PageUnresponsive):
            if consent_frame and not await page.frames.visible(frame):
                continue
            for overlay in await page.frames.call(frame, "overlays", {"consentFrame": consent_frame}) or []:
                found.append((frame, overlay))
    return found


async def classify(page: HydraPage) -> PageState:
    """Loaded, or why not: the states a decision can wait on, act on or report (§14.2)."""

    url = page.pw.url
    # Hydra's own refusal of an address is an error, never a wall or a login to hand to the person.
    if url.startswith("chrome-error://") or page.capture.document_refused:
        return PageState.ERROR
    status = page.capture.document_status
    try:
        signals = await page.call_main("signals")
    except (PageGone, PageUnresponsive):
        return PageState.LOADING
    if status in (403, 429) or (signals["challenge"] and signals["textLength"] < constants.WALL_VISIBLE_TEXT_FLOOR):
        return PageState.WALL
    if signals["password"] and (status == 401 or _LOGIN_HINT.search(f"{urlsplit(url).path} {signals['title']}")):
        return PageState.LOGIN
    if status is not None and status >= 400:
        return PageState.ERROR
    if any(overlay["blocking"] for _, overlay in await overlays(page)):
        return PageState.OVERLAY
    moving = await probe(page)
    if moving["ready"] == "loading" or moving["busy"] or page.capture.busy(page.mark_seq):
        return PageState.LOADING
    if moving["anims"]:
        return PageState.ANIMATING
    if moving["timers"] or moving["quietMs"] < config.SETTLE_QUIET_MS:
        return PageState.CHANGING
    return PageState.LOADED


async def answer_consent(page: HydraPage) -> bool:
    """Answer a blocking consent banner with its most private choice, once."""

    from .verbs import click_ref

    for frame, overlay in await overlays(page):
        if overlay["kind"] != "consent" or not overlay["blocking"]:
            continue
        key = f"{page.epoch}:{frame.key}:{overlay['ref']}"
        if key in page.consented:
            continue
        for button in overlay["buttons"]:
            if is_private_choice(button["name"]):
                page.consented.add(key)
                if await click_ref(page, frame, button["ref"]):
                    page.consent_choices.append(button["name"])
                    return True
    return False


async def close_overlay(page: HydraPage) -> str | None:
    """Close one blocking, non-consent overlay by its close control or Escape.

    The obstruction recovery of §14.10.1; never an accept or subscribe button,
    and at most two tries per overlay.
    """

    from .verbs import click_ref

    for frame, overlay in await overlays(page):
        if not overlay["blocking"] or overlay["kind"] == "consent":
            continue
        key = f"{page.epoch}:{frame.key}:{overlay['ref']}"
        if page.closes.get(key, 0) >= constants.OBSTRUCTION_CLOSES_PER_OVERLAY:
            continue
        page.closes[key] = page.closes.get(key, 0) + 1
        for button in overlay["buttons"]:
            if _CLOSE.fullmatch(button_text(button["name"])) and await click_ref(page, frame, button["ref"]):
                return str(button["name"])
        await page.pw.keyboard.press("Escape")
        return "Escape"
    return None
