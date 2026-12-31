"""The human face: the L1 verbs, each acting by effect with its checks (§12.4, §14.4).

Every verb re-checks at the moment of acting that the node is attached, the same
element and uncovered (through every frame), and reads back what it changed.
Refusals are reports, not exceptions: ``performed=False`` with the reason, and a
request the gate held is named in the report. Secrets go only into secret
fields, only from the vault (``SecretStr``), never into another site's frame; a
payment frame is always the person's step (§14.4.2). An upload takes only the
person's ordinary files.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from pydantic import SecretStr

from ..ports import ActReport
from ..schema import ElementDescriptor, HumanStep, PageState, Verb, constants, registrable_domain
from . import config, matching, settle
from .frames import Frame, PageGone, PageUnresponsive

if TYPE_CHECKING:
    from .page import HydraPage

logger = logging.getLogger("hydra_aci.core.page")

NATIVE_VALUE_TYPES = frozenset({"date", "datetime-local", "month", "week", "time", "color", "range"})
_PAYMENT_FRAME = re.compile(r"payment|checkout|creditcard|card-?field|stripe|adyen|braintree|paypal|klarna", re.I)
# Checks that ask whether a person is there. Hydra never answers one: no click, no key, no text (§16.8.1).
_CHECK_FRAME = re.compile(r"recaptcha|hcaptcha|challenges\.cloudflare|turnstile|arkoselabs|funcaptcha|"
                          r"captcha-delivery|px-captcha|geetest", re.I)
_CHECK_NAME = re.compile(r"\b(?:i'?m|i am) not a robot\b|\bverify (?:that )?you(?: are|'re)? (?:a )?human\b|"
                         r"\bpress (?:and|&) hold\b|captcha|characters (?:you see|shown|in the (?:image|picture))", re.I)
_HUMAN_CHECK = "a check that asks whether a person is there is the person's to pass"
_UNCHECK = frozenset({"false", "0", "no", "off", "unchecked", "uncheck", "deselect", "none", "unselected"})

# Runs on an <iframe> element in the parent's isolated world: is the point inside it uncovered?
_OWNER_HIT = """function(x, y) {
  const r = this.getBoundingClientRect(), s = getComputedStyle(this);
  const px = r.left + parseFloat(s.borderLeftWidth) + parseFloat(s.paddingLeft) + x;
  const py = r.top + parseFloat(s.borderTopWidth) + parseFloat(s.paddingTop) + y;
  if (px < 0 || py < 0 || px >= innerWidth || py >= innerHeight) return { ok: false, x: px, y: py, by: 'the viewport edge' };
  const top = globalThis.__hydra.deepFromPoint(px, py);
  return { ok: top === this, x: px, y: py, by: top === this ? null : globalThis.__hydra.short(top) };
}"""


class Refused(Exception):
    """The act was not performed; the message says why."""


# -- the moment of acting ----------------------------------------------------------


def is_payment_frame(page: HydraPage, frame: Frame) -> bool:
    return bool(frame.parent_key is not None and frame.origin != page.frames.top_origin
                and _PAYMENT_FRAME.search(frame.url))


def is_human_check(frame: Frame, element: ElementDescriptor) -> bool:
    if frame.parent_key is not None and _CHECK_FRAME.search(frame.url):
        return True
    return element.role in ("checkbox", "button", "switch", "textbox", "spinbutton") \
        and bool(_CHECK_NAME.search(element.name or ""))


async def live(page: HydraPage, handle: str | None, target: Any = None) -> tuple[Frame, str, dict[str, Any]]:
    """The node behind ``handle``, only if it is still there and still the same element."""

    if handle is None:
        raise Refused("this verb needs a resolved element")
    found = page.lookup(handle)
    if isinstance(found, str):
        raise Refused(found)
    record, frame = found
    if is_payment_frame(page, frame):
        raise Refused("payment frames are the person's step at the pause")
    raw = await page.frames.call(frame, "describeRef", record.ref)
    current = page.descriptor(frame, raw["d"]) if raw else None
    if current is None:
        raise Refused("the element was removed or re-rendered")
    if is_human_check(frame, current):
        raise Refused(_HUMAN_CHECK)
    # A later snapshot may have re-recorded a recycled node, so the step's own target is checked too.
    named = target is not None and (target.name or target.row_key or matching.identity_target(target))
    score = matching.similarity(target, current) if named else None
    if current.fingerprint != record.descriptor.fingerprint and (score is None or score < constants.BIND_SCORE_WRITE):
        raise Refused("the element changed since it was resolved")
    if score is not None and score < constants.BIND_SCORE_READ:
        raise Refused("the element no longer matches the step's target")
    return frame, record.ref, raw["s"]


def actionable(state: dict[str, Any], *, need_enabled: bool = True) -> None:
    if not state.get("visible"):
        raise Refused("the element is not visible")
    if need_enabled and not state.get("enabled"):
        raise Refused("the element is disabled")


async def point_for(page: HydraPage, frame: Frame, ref: str) -> tuple[float, float]:
    """A point in the top viewport where a click reaches the element, checked through every frame."""

    reason = "not visible"
    for block in ("center", "end", "start"):
        await page.frames.call(frame, "reveal", ref, block)
        hit = await page.frames.call(frame, "hit", ref)
        if not hit["ok"]:
            reason = f"covered by {hit.get('by')}" if hit.get("why") == "covered" else str(hit.get("why"))
            continue
        x, y, current = hit["x"], hit["y"], frame
        while current.parent_key is not None:
            owner = await page.frames.owner(current)
            if owner is None:
                raise Refused("the frame holding the element is gone")
            parent, object_id = owner
            mapped = await page.frames.call_on(parent, object_id, _OWNER_HIT, x, y)
            if not mapped["ok"]:
                reason = f"its frame is covered by {mapped['by']}"
                break
            x, y, current = mapped["x"], mapped["y"], parent
        else:
            return x, y
    raise Refused(f"the element is not clickable: {reason}")


async def click_at(page: HydraPage, x: float, y: float) -> None:
    if await page.call_main("humanCheckAt", x, y):
        raise Refused(_HUMAN_CHECK)
    try:
        await asyncio.wait_for(page.pw.mouse.click(x, y, delay=config.CLICK_HOLD_MS), config.READ_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(page.frames.main.send("Runtime.terminateExecution"), 2)
        raise Refused("the click handler did not return; the page script was stopped") from None


async def click_ref(page: HydraPage, frame: Frame, ref: str) -> bool:
    """Click a node the runtime just named (drivers and overlays); False when not clickable."""

    try:
        x, y = await point_for(page, frame, ref)
        await click_at(page, x, y)
    except (Refused, PageGone, PageUnresponsive) as why:
        logger.debug("could not click %s: %s", ref, why)
        return False
    return True


def secret_text(value: Any) -> tuple[str, bool]:
    if isinstance(value, SecretStr):
        return value.get_secret_value(), True
    if value is None:
        raise Refused("this verb needs a value")
    return (("true" if value else "false") if isinstance(value, bool) else str(value)), False


def check_secret_rules(page: HydraPage, frame: Frame, state: dict[str, Any], secret: bool) -> None:
    if secret and page.frame_site(frame) is not None:
        raise Refused("a secret is never typed into another site's frame; that is the person's step")
    if state.get("payment"):
        if frame.origin != page.frames.top_origin:
            raise Refused("payment frames are the person's step at the pause")
        if not secret:
            raise Refused("a card field takes only a vault secret")
    if state.get("password") and not secret:
        raise Refused("a password field takes only a vault secret")


def _squash(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


async def type_into(page: HydraPage, frame: Frame, ref: str, state: dict[str, Any], text: str,
                    secret: bool) -> tuple[bool, str]:
    """Replace a field's content and read it back."""

    if state.get("type") in NATIVE_VALUE_TYPES:  # typing into these writes nonsense (0001-02-06)
        got = await page.frames.call(frame, "setValue", ref, text)
        ok = got == text or (state.get("type") == "range" and got is not None and float(got) == float(text))
        return ok, f"set to {got!r}" if ok else f"the {state['type']} field did not accept the value; it holds {got!r}"
    x, y = await point_for(page, frame, ref)
    await click_at(page, x, y)
    if not await page.frames.call(frame, "focus", ref, True):
        raise Refused("the field did not take focus")
    if state.get("value") or state.get("filled"):
        await page.pw.keyboard.press("Backspace")
    if len(text) > config.TYPE_PER_KEY_MAX or "\n" in text or "\t" in text:
        await page.pw.keyboard.insert_text(text)  # no Enter key presses that would submit
    else:
        await page.pw.keyboard.type(text, delay=config.KEY_DELAY_MS)
    if secret or state.get("secret"):
        length = await page.frames.call(frame, "valueLength", ref)
        ok = length == len(text)
        return ok, "typed a secret" if ok else f"the field holds {length} characters, not {len(text)}"
    got = await page.frames.call(frame, "read", ref)
    if got is None:
        return False, "the field could not be read back"
    if got == text or " ".join(got.split()) == " ".join(text.split()):
        return True, "typed"
    if _squash(got) and _squash(got) == _squash(text):
        return True, f"typed; the page reformatted it to {got!r}"
    return False, f"the field holds {got[:200]!r}, not {text[:200]!r}"


def pick_option(labels: list[str], values: list[str | None], wanted: str) -> int | None:
    """The one option that means ``wanted``; None when none or several do. Never "the first"."""

    folded = matching.fold(wanted)
    code = re.search(r"\(([A-Z0-9]{2,6})\)", wanted)
    tokens = set(folded.split())
    rules = (
        [i for i, label in enumerate(labels) if " ".join(label.split()) == " ".join(wanted.split())],
        [i for i, value in enumerate(values) if value is not None and value == wanted],
        [i for i, label in enumerate(labels) if matching.fold(label) == folded],
        [i for i, value in enumerate(values) if value is not None and matching.fold(value) == folded],
        [i for i, label in enumerate(labels) if f"({code.group(1) if code else wanted.strip()})" in label
         and (code is not None or wanted.strip().isupper())],
        [i for i, label in enumerate(labels) if tokens and tokens <= set(matching.fold(label).split())],
    )
    for found in rules:
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            return None
    return None


# -- the verbs -------------------------------------------------------------------


async def _open(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    url = str(value) if value is not None else (step.target.target if step.target else None)
    if not url:
        raise Refused("open needs a URL")
    url = urljoin(page.pw.url, url)
    downloads = len(page.download_names)
    report = await page.goto(url)
    if len(page.download_names) > downloads:
        return True, f"a download started: {page.download_names[-1]}"
    status = page.capture.document_status
    ok = report.state is not PageState.ERROR and (status is None or status < 400)
    return ok, f"{page.pw.url} answered {status}; page {report.state.value}"


async def _find(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    query = str(value or (step.target.name if step.target else "") or "")
    if not query:
        raise Refused("find needs words to look for")
    items = await page.items(structural=False)
    scored = sorted(((max(matching.lexical(query, i.descriptor.name),
                          0.8 * matching.lexical(query, i.descriptor.row_key)), i) for i in items),
                    key=lambda pair: -pair[0])[:5]
    found = [{"handle": i.handle, "role": i.descriptor.role, "name": i.descriptor.name, "row": i.descriptor.row_key,
              "score": round(s, 3)} for s, i in scored if s > 0.2]
    return bool(found), json.dumps(found, ensure_ascii=False)


async def _click(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    frame, ref, state = await live(page, handle, step.target)
    actionable(state)
    await page.mark("click")
    await page.remember_before()
    x, y = await point_for(page, frame, ref)
    popups, dialogs, downloads = len(page.popups), len(page.dialogs), len(page.download_names)
    holds, sent = page.capture.hold_count, page.capture.last_seq
    await click_at(page, x, y)
    await asyncio.sleep(config.ACT_GRACE_S)
    if state.get("newTab"):  # the new tab may take a moment to exist
        await _wait_for(lambda: len(page.popups) > popups or len(page.download_names) > downloads,
                        config.POPUP_WAIT_S)
    elif state.get("submits"):  # a slow machine sends the form later; a held one must be in the report
        await _wait_for(lambda: page.capture.hold_count > holds or len(page.dialogs) > dialogs or any(
            r.status is not None and r.resource_type in ("document", "fetch", "xhr")
            for r in page.capture.since(sent)), config.SUBMIT_WAIT_S)
    notes = []
    if len(page.popups) > popups:
        notes.append(await _new_tab(page, page.popups[-1], intended=bool(state.get("newTab"))))
    notes += [f"a download started: {name}" for name in page.download_names[downloads:]]
    for kind, message, answer in page.dialogs[dialogs:]:
        notes.append(f"{kind} dialog {answer}: {message[:200]}")
        if kind in ("confirm", "prompt") and answer == "dismissed":
            return False, "; ".join(notes)
    return True, "; ".join(notes) or "clicked"


async def _wait_for(condition: Any, seconds: float) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.05)


async def _new_tab(page: HydraPage, popup: Any, *, intended: bool) -> str:
    """Follow a new tab the click meant, or one of the same site; another site's stays behind."""

    with contextlib.suppress(Exception):
        await popup.wait_for_load_state("domcontentloaded", timeout=constants.SETTLE_BUDGET_S * 1000)
    here, there = urlsplit(page.pw.url).netloc, urlsplit(popup.url).netloc
    same_site = not there or _site(here) == _site(there)
    if intended or same_site:
        await page.follow_popup(popup)
        return "opened a new tab, now the current one"
    return f"a new tab opened to {there} (not followed)"


def _site(netloc: str) -> str:
    try:
        return registrable_domain(netloc)
    except ValueError:
        return netloc


async def _type(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    text, secret = secret_text(value)
    frame, ref, state = await live(page, handle, step.target)
    actionable(state)
    if state.get("readonly"):
        raise Refused("the field is read-only")
    if not (state.get("editable") or state.get("type") in NATIVE_VALUE_TYPES):
        raise Refused("this element takes no text")
    check_secret_rules(page, frame, state, secret)
    await page.mark("type")
    await page.remember_before()
    return await type_into(page, frame, ref, state, text, secret)


async def _choose(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    from . import components

    text, secret = secret_text(value)
    frame, ref, state = await live(page, handle, step.target)
    actionable(state)
    if secret:
        raise Refused("a secret is typed, never chosen")
    found = page.lookup(handle or "")
    role = found[0].descriptor.role if not isinstance(found, str) else ""
    await page.mark("choose")
    await page.remember_before()
    if state.get("tag") == "select":
        return await components.choose_in_select(page, frame, ref, [text], keep=True)
    if role in ("checkbox", "radio", "switch"):
        return await components.set_checked(page, frame, ref, role, text.strip().casefold() not in _UNCHECK)
    if role in ("option", "menuitem", "menuitemradio", "menuitemcheckbox", "tab"):
        if not await click_ref(page, frame, ref):
            return False, "the option could not be clicked"
        await asyncio.sleep(config.ACT_GRACE_S)
        now = None
        with contextlib.suppress(PageGone, PageUnresponsive):  # the menu may close or the page move on
            now = await page.frames.call(frame, "chosenState", ref)
        return now is not False, "chosen" if now is not False else "it did not become selected"
    return await components.typeahead(page, frame, ref, state, text)


async def _scroll(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    await page.mark("scroll")
    if handle is None:
        info = await page.call_main("scroll", None, None)
    else:
        frame, ref, _ = await live(page, handle, step.target)
        info = await page.frames.call(frame, "scroll", ref, None)
    return bool(info["moved"]), f"at {info['top']:.0f} of {info['height']}" if info["moved"] else "nothing more to scroll"


async def _read(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    if handle is None:
        if await settle.classify(page) is PageState.WALL:
            return False, "the page is a wall, not content"
        text = await page.read_text()
    else:
        frame, ref, state = await live(page, handle, step.target)
        if state.get("secret"):
            raise Refused("secret fields are never read")
        text = state["value"] if "value" in state else await page.read_text(handle)
    return bool(text.strip()), text


async def _wait(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    needle = " ".join(str(value).split()) if value is not None else None
    if needle is None and step.target is None:
        raise Refused("wait needs a text or an element to wait for")
    while True:
        if needle is not None:
            for frame in await page.readable_frames():
                with contextlib.suppress(PageGone, PageUnresponsive):
                    if needle in (await page.frames.call(frame, "visibleText") or ""):
                        return True, f"{needle!r} appeared"
        elif (await page.resolve(step.target)).handle is not None:  # type: ignore[arg-type]
            return True, "the element appeared"
        await asyncio.sleep(0.1)


async def _back(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    before = page.pw.url
    await page.mark("back")
    response = await page.pw.go_back(wait_until="domcontentloaded",
                                     timeout=constants.NAVIGATION_TIMEOUT_S * 1000)
    if response is None and page.pw.url == before:
        if await page.return_to_opener():
            return True, f"closed the new tab; back at {page.pw.url}"
        return False, "there is nothing to go back to"
    return True, page.pw.url


_SYSTEM = ("etc", "proc", "sys", "dev", "boot", "run")


def check_upload(path: Path, *, roots: Sequence[Path] | None, private: Sequence[Path],
                 downloads: Path) -> Path:
    """The person's ordinary files only: no links, nothing hidden or systemic, nothing of Hydra's.

    Why: a path can come from a model or a page's wording; a session file, a key
    or ``/etc/passwd`` must never leave through a file field.
    """

    if not path.is_absolute():
        raise Refused(f"no such file: {path}")
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise Refused(f"no such file: {path}") from None
    if str(real) != os.path.abspath(path):
        raise Refused(f"{path.name} is reached through a link; links are not uploaded")
    if not real.is_file():
        raise Refused(f"no such file: {path}")
    own_download = real.is_relative_to(downloads.resolve())
    if not own_download and (any(part.startswith(".") for part in real.parts[1:])
                             or len(real.parts) > 1 and real.parts[1] in _SYSTEM):
        raise Refused(f"{path.name} is a hidden or system file; those are never uploaded")
    if any(real.is_relative_to(root) for root in private):
        raise Refused(f"{path.name} belongs to Hydra's own state and is never uploaded")
    if roots is not None and not own_download and not any(real.is_relative_to(root) for root in roots):
        raise Refused(f"{path.name} is not among the files the person provided")
    if real.stat().st_size > config.UPLOAD_MAX_BYTES:
        raise Refused(f"{path.name} is larger than {config.UPLOAD_MAX_BYTES} bytes")
    return real


async def _upload(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    if isinstance(value, SecretStr) or value is None:
        raise Refused("upload needs the path of a file the person provided")
    paths = [check_upload(Path(p), roots=page.upload_roots, private=page.private_roots,
                          downloads=page.downloads_dir)
             for p in (value if isinstance(value, (list, tuple)) else [value])]
    frame, ref, state = await live(page, handle, step.target)
    actionable(state)
    await page.mark("upload")
    await page.remember_before()
    if state.get("type") == "file":
        object_id = await page.frames.object_id(frame, ref)
        await page.frames.send(frame, "DOM.setFileInputFiles",
                               {"files": [str(p) for p in paths], "objectId": object_id})
        got = await page.frames.call(frame, "read", ref) or ""
        ok = all(p.name in got for p in paths)
        return ok, f"the field holds {got!r}"
    x, y = await point_for(page, frame, ref)
    async with page.pw.expect_file_chooser(timeout=config.READ_TIMEOUT_S * 1000) as chooser:
        await click_at(page, x, y)
    await (await chooser.value).set_files(paths)
    return True, f"gave the file chooser {', '.join(p.name for p in paths)}"


async def _hover(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    frame, ref, state = await live(page, handle, step.target)
    actionable(state, need_enabled=False)
    await page.mark("hover")
    await page.remember_before()
    x, y = await point_for(page, frame, ref)
    await page.pw.mouse.move(x, y)
    return True, "hovering"


async def _unbuilt(page: HydraPage, step: HumanStep, handle: str | None, value: Any) -> tuple[bool, str]:
    raise Refused(f"no driver for {step.verb.value} yet (after the build, §14.4.2)")


_VERBS = {
    Verb.OPEN: _open, Verb.FIND: _find, Verb.CLICK: _click, Verb.TYPE: _type, Verb.CHOOSE: _choose,
    Verb.SCROLL: _scroll, Verb.READ: _read, Verb.WAIT: _wait, Verb.BACK: _back, Verb.UPLOAD: _upload,
    Verb.HOVER: _hover, Verb.DRAG: _unbuilt, Verb.SWIPE: _unbuilt, Verb.LONG_PRESS: _unbuilt,
}


async def enter(page: HydraPage, handle: str) -> tuple[bool, str]:
    """Press Enter in a text field, as a person submitting it does."""

    frame, ref, state = await live(page, handle)
    actionable(state)
    await page.mark("enter")
    await page.remember_before()
    if not await page.frames.call(frame, "focus", ref, False):
        raise Refused("the field did not take focus")
    await page.pw.keyboard.press("Enter")
    await asyncio.sleep(config.ACT_GRACE_S)
    return True, "pressed Enter"


async def report(page: HydraPage, secret: bool, timeout_s: float, coroutine: Any) -> ActReport:
    """Run one act under its deadline and report what happened and what it sent."""

    epoch = page.epoch
    start = page.capture.last_seq
    holds = page.capture.hold_count
    try:
        async with asyncio.timeout(timeout_s):
            performed, detail = await coroutine
    except Refused as why:
        performed, detail = False, str(why)
    except TimeoutError:
        performed, detail = False, f"timed out after {timeout_s:g}s"
    except (PageGone, PageUnresponsive) as error:
        performed, detail = False, str(error)
    except Exception as error:  # noqa: BLE001 - a browser error is a failed act, never a success
        logger.warning("act failed: %s", type(error).__name__)
        performed, detail = False, type(error).__name__ if secret else f"{type(error).__name__}: {error}"[:500]
    held = page.capture.holds_after(holds)
    if held:  # the act happened; what it tried to send did not
        detail = f"{detail}; held by the request gate: {'; '.join(h.text() for h in held[:3])}"
    return ActReport(performed=performed, detail=detail[: config.READ_MAX_CHARS], epoch_before=epoch,
                     epoch_after=page.epoch,
                     requests=tuple(r.captured() for r in page.capture.since(start)))


async def act(page: HydraPage, step: HumanStep, handle: str | None, *, value: Any = None,
              timeout_s: float = constants.STEP_TIMEOUT_S) -> ActReport:
    return await report(page, isinstance(value, SecretStr), timeout_s, _VERBS[step.verb](page, step, handle, value))
