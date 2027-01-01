"""One tab under one identity: the :class:`~hydra_aci.core.ports.Page` port on Chromium.

A handle names a node in one frame's document (``e7``, ``f1e3``). It dies with
that document, and acting re-checks that the node still exists and still matches
what was resolved, so a re-rendered or recycled element is never acted on by
position.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import difflib
import logging
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from playwright.async_api import Dialog, Download, Page as PlaywrightPage

from ..ports import (ActReport, CapturedRequest, CheckResult, ComponentInfo, ElementCandidate, RequestGate,
                     Resolution, SettleReport, Snapshot, WebMcpTool)
from ..safety import ToolPins
from ..schema import (ComponentKind, ComponentOp, ElementDescriptor, Expectation, FormFactor, HumanStep, IdentityMode,
                      Layout, PageState, VariantKey, constants, redact, redact_text, registrable_domain)
from . import components, config, expect as expectations, matching, settle as settling, verbs
from .frames import Frame, Frames, PageGone, PageUnresponsive
from .network import Capture, RecordingGate
from .webmcp import WebMcp

if TYPE_CHECKING:
    from .host import ChromiumHost

logger = logging.getLogger("hydra_aci.core.page")

_REF = re.compile(r"\[(e\d+)\]")
_CHECK_TITLE = re.compile(r"(?i)\s*(?:just a moment|attention required|security check|verification required)")
# Non-interactive roles described by default; rows, cells and images only when a descriptor asks
# (describing every cell of a 1,000-row table took 764 ms).
_STRUCTURAL = ("heading", "dialog", "alertdialog", "table", "grid", "status", "alert", "tablist", "tabpanel",
               "progressbar", "form", "region", "main", "navigation", "list", "radiogroup", "group", "tree")
_ITEM_ROLES = frozenset({"row", "cell", "columnheader", "rowheader", "listitem", "article", "img", "option"})


@dataclass(frozen=True)
class Item:
    """One element as read from a frame."""

    handle: str
    frame: Frame
    ref: str
    descriptor: ElementDescriptor
    state: Mapping[str, Any]
    interactive: bool


@dataclass(frozen=True)
class Handle:
    frame_key: str
    ref: str
    loader_id: str
    descriptor: ElementDescriptor


@dataclass
class Before:
    """The page just before the last act: what counts and "was it already true" compare against.

    Descriptors are built only when a check asks: most acts never need them.
    """

    raw: list[tuple[str | None, Mapping[str, Any]]] = field(default_factory=list)  # (frame site, identity)
    regions: dict[str, int] = field(default_factory=dict)
    roles: dict[str, int] = field(default_factory=dict)  # rows, items, cells by role
    url: str = ""
    _built: list[ElementDescriptor] | None = None

    def descriptors(self) -> list[ElementDescriptor]:
        if self._built is None:
            found = (to_descriptor(raw, frame_site=site) for site, raw in self.raw)
            self._built = [d for d in found if d is not None]
        return self._built

    @property
    def taken(self) -> bool:
        return bool(self.raw or self.url)


def _prefix_refs(text: str, key: str) -> str:
    """``[e5]`` in frame ``f1`` reads ``[f1e5]``, the handle that acts on it."""

    return _REF.sub(lambda match: f"[{key}{match.group(1)}]", text) if key else text


def to_descriptor(raw: Mapping[str, Any], *, frame_site: str | None = None) -> ElementDescriptor | None:
    """``frame_site`` marks an element of another site's frame, which matching keeps apart."""

    attrs = dict(raw.get("attrs") or {})
    attrs.pop("frame", None)  # only the host says which frame an element is in
    if frame_site:
        attrs[matching.FRAME_ATTR] = frame_site[:512]
    try:
        return ElementDescriptor(role=raw["role"], name=raw.get("name"), target=raw.get("target"),
                                 region=(raw.get("region") or "")[:512] or None, row_key=raw.get("row_key"),
                                 attrs=attrs, path=raw.get("path"), near=tuple(raw.get("near") or ()))
    except ValueError:  # page data that breaks the schema is skipped, never trusted
        return None


class ScriptFailed(Exception):
    """A model's read script threw, or took too long."""


# What a read script runs inside. Its world is its own, so these changes reach neither the page nor Hydra.
_SCRIPT = """(async () => {
const held = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
const secret = (el) => el.type === 'password' || /cc-|one-time-code/.test(el.getAttribute('autocomplete') || '');
Object.defineProperty(HTMLInputElement.prototype, 'value',
  {configurable: true, get() { return secret(this) ? '' : held.get.call(this); }, set: held.set});
Object.defineProperty(Document.prototype, 'cookie', {configurable: true, get: () => '', set: () => {}});
for (const name of ['localStorage', 'sessionStorage', 'indexedDB', 'caches', 'cookieStore']) {
  try { Object.defineProperty(window, name, {configurable: true, get: () => undefined}); } catch (e) {}
}
const value = await (async () => {
%s
})();
return JSON.stringify(value === undefined ? null : value).slice(0, 20000);
})()"""


class HydraPage:
    """See :class:`hydra_aci.core.ports.Page`; extensions are marked "beyond the port"."""

    def __init__(self, host: ChromiumHost, page: PlaywrightPage, *, identity: IdentityMode,
                 gate: RequestGate | None, guard: RecordingGate, form_factor: FormFactor, downloads_dir: Path,
                 pins: ToolPins,
                 upload_roots: tuple[Path, ...] | None = None, private_roots: tuple[Path, ...] = ()) -> None:
        self.identity = identity
        self.gate = gate
        self.guard = guard  # the profile's gate as the browser asks it
        self.form_factor = form_factor
        self.downloads_dir = downloads_dir
        self.pins = pins
        self.upload_roots = upload_roots  # None: any of the person's files that is not private
        self.private_roots = private_roots  # Hydra's own state never leaves by upload
        self._host = host
        self.pw = page
        self._openers: list[PlaywrightPage] = []
        self.capture = Capture()
        self.acted_at = 0.0
        self.frames: Frames
        self.webmcp: WebMcp
        self.epoch = 1
        self._handles: dict[str, Handle] = {}
        self._ref_floor = [1]
        self.mark_seq = 0
        self._arrived = -1  # the step whose page load has been waited for
        self.before = Before()
        self._steps = 0
        self.act_lock = asyncio.Lock()
        self._streams: dict[tuple[int, str], str] = {}  # (session, request id) -> event stream URL
        # beyond the port: what happened that a person would have seen
        self.dialogs: list[tuple[str, str, str]] = []  # type, message, accepted|dismissed
        self.downloads: list[Path] = []
        self.download_names: list[str] = []  # as soon as one starts
        self.popups: list[PlaywrightPage] = []
        self.allow_dialog = False  # accept the next confirm/prompt (an approved commit)
        self.consented: set[str] = set()
        self.consent_choices: list[str] = []
        self.closes: dict[str, int] = {}  # overlay -> close attempts
        self._tasks: set[asyncio.Task[Any]] = set()
        self.closed = False
        self.theirs = False  # a tab in the person's own browser: nothing is put into their profile
        self.on_frame_session: Callable[[Any], Any] | None = None

    # -- setup -----------------------------------------------------------------

    async def setup(self) -> None:
        self.pw.on("dialog", self._spawn_dialog)
        self.pw.on("popup", self._popup)
        self.pw.on("download", self._spawn_download)
        self.webmcp = WebMcp(self)
        await self._attach_frames(self.pw)

    async def _attach_frames(self, page: PlaywrightPage) -> None:
        self.frames = Frames(page, self._new_document, self._ref_floor, on_moved=self._moved)
        self.frames.on_session(self.webmcp.enable)
        self.frames.on_session(self._stream_events)
        if self.on_frame_session is not None:
            self.frames.on_session(self.on_frame_session)
        await self.frames.attach()

    async def _stream_events(self, session: Any) -> None:
        """Server-sent events only arrive over the protocol: a stream's body never finishes."""

        session.on("Network.eventSourceMessageReceived", lambda event: self._event_message(session, event))
        session.on("Network.requestWillBeSent", lambda event: self._event_url(session, event))
        with contextlib.suppress(Exception):
            await asyncio.wait_for(session.send("Network.enable", {"maxPostDataSize": 0}), config.READ_TIMEOUT_S)

    def _event_url(self, session: Any, event: dict[str, Any]) -> None:
        if event.get("type") == "EventSource":
            self._streams[(id(session), event["requestId"])] = event["request"]["url"]

    def _event_message(self, session: Any, event: dict[str, Any]) -> None:
        url = self._streams.get((id(session), event.get("requestId", "")))
        if url:
            self.capture.event_message(url, str(event.get("data", "")))

    def _new_document(self, frame: Frame) -> None:
        # A third party's frame reloading (ads, widgets) does not end the page's epoch.
        if frame.parent_key is None or self.frame_site(frame) is None:
            self.epoch += 1
        self.webmcp.forget(frame.frame_id)

    def _moved(self, frame: Frame) -> None:
        if frame.parent_key is None:  # a single-page route change that moved the URL
            self.epoch += 1

    def frame_site(self, frame: Frame) -> str | None:
        """The other site a frame belongs to, or None for the page's own."""

        if frame.parent_key is None or frame.origin == self.frames.top_origin:
            return None
        try:
            own = registrable_domain(urlsplit(self.frames.top_origin).netloc)
            other = registrable_domain(urlsplit(frame.origin).netloc)
        except ValueError:
            return "opaque"
        return None if own == other else other

    def descriptor(self, frame: Frame, raw: Mapping[str, Any]) -> ElementDescriptor | None:
        return to_descriptor(raw, frame_site=self.frame_site(frame))

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _spawn_dialog(self, dialog: Dialog) -> None:
        self._spawn(self._dialog(dialog))

    async def _dialog(self, dialog: Dialog) -> None:
        kind = dialog.type
        # An alert only informs; confirm and prompt mean "yes" or "no" for the person, so "no".
        accept = kind == "alert" or (kind == "beforeunload" and self.capture.navigating)
        if kind in ("confirm", "prompt") and self.allow_dialog:
            accept, self.allow_dialog = True, False
        self.dialogs.append((kind, dialog.message[:500], "accepted" if accept else "dismissed"))
        with contextlib.suppress(Exception):
            await (dialog.accept() if accept else dialog.dismiss())

    def _spawn_download(self, download: Download) -> None:
        self.download_names.append(download.suggested_filename[:200])
        self._spawn(self._download(download))

    async def _download(self, download: Download) -> None:
        """Keep a file the page sent, under a safe name inside the task's folder."""

        name = re.sub(r"[^\w.\- ]", "_", Path(download.suggested_filename).name).strip(". ") or "download"
        suffix = Path(name).suffix[:32]
        name = name if len(name) <= 180 else name[: 180 - len(suffix)] + suffix
        target = self.downloads_dir / name
        stem, index = Path(name).stem, 1
        while target.exists():
            target = self.downloads_dir / f"{stem}-{index}{suffix}"
            index += 1
        self.downloads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(Exception):
            await download.save_as(target)
            self.downloads.append(target)

    def _popup(self, popup: PlaywrightPage) -> None:
        self.popups.append(popup)
        popup.on("dialog", self._spawn_dialog)
        popup.on("popup", self._popup)
        popup.on("download", self._spawn_download)

    async def follow_popup(self, popup: PlaywrightPage) -> None:
        """Work in a new tab the page opened, keeping the opener to go back to."""

        with contextlib.suppress(Exception):
            width, height = config.VIEWPORTS[self.form_factor]
            await popup.set_viewport_size({"width": width, "height": height})
            await popup.wait_for_load_state("domcontentloaded", timeout=constants.SETTLE_BUDGET_S * 1000)
        if popup.is_closed():
            return
        self._openers.append(self.pw)
        await self._switch(popup)

    async def return_to_opener(self) -> bool:
        if not self._openers:
            return False
        closing = self.pw
        await self._switch(self._openers.pop())
        with contextlib.suppress(Exception):
            await closing.close()
        return True

    async def _switch(self, page: PlaywrightPage) -> None:
        self.pw = page
        self.epoch += 1
        self._handles.clear()
        await self._attach_frames(page)

    def owns(self, page: PlaywrightPage) -> bool:
        return page is self.pw or page in self._openers or page in self.popups

    # -- reading frames --------------------------------------------------------

    async def readable_frames(self) -> list[Frame]:
        frames = []
        for frame in await self.frames.refresh():
            try:
                if await self.frames.visible(frame):
                    frames.append(frame)
            except (PageGone, PageUnresponsive):
                continue
        return frames

    async def call_main(self, name: str, *args: Any, timeout: float = config.READ_TIMEOUT_S) -> Any:
        for attempt in range(2):
            main = self.frames.get("")
            if main is None:
                await self.frames.refresh()
                continue
            try:
                return await self.frames.call(main, name, *args, timeout=timeout)
            except PageGone:
                if attempt:
                    raise
                await self.frames.refresh()
        raise PageGone("no main frame")

    def handle_for(self, frame: Frame, ref: str) -> str:
        return f"{frame.key}{ref}"

    def register(self, frame: Frame, ref: str, descriptor: ElementDescriptor) -> str:
        handle = self.handle_for(frame, ref)
        self._handles[handle] = Handle(frame.key, ref, frame.loader_id, descriptor)
        if len(self._handles) > 20_000:
            for old in list(self._handles)[:10_000]:
                del self._handles[old]
        return handle

    def lookup(self, handle: str) -> tuple[Handle, Frame] | str:
        """The handle and its frame, or why it is no longer usable."""

        found = self._handles.get(handle)
        if found is None:
            return "unknown handle"
        frame = self.frames.get(found.frame_key)
        if frame is None or frame.loader_id != found.loader_id:
            return "stale handle: the page changed since it was resolved"
        return found, frame

    async def items(self, *, viewport: bool = False, structural: bool = True, roles: tuple[str, ...] = (),
                    like: str | None = None, frames: list[Frame] | None = None, again: bool = False) -> list[Item]:
        """The page's elements; ``like`` keeps only roles that can stand for that role."""

        wanted = [*(_STRUCTURAL if structural else ()), *(r for r in roles if r in _ITEM_ROLES)]
        options: dict[str, Any] = {"viewport": viewport, "structural": wanted}
        if like is not None:
            only = matching.compatible_roles(like)
            options = {"viewport": viewport, "structural": sorted(only & {*_STRUCTURAL, *_ITEM_ROLES}),
                       "roles": sorted(only)}
        out: list[Item] = []
        for frame in frames if frames is not None else await self.readable_frames():
            try:
                await self.frames.attach_closed_roots(frame, again=again)
                data = await self.frames.call(frame, "candidates", options, timeout=config.SNAPSHOT_TIMEOUT_S)
            except (PageGone, PageUnresponsive) as error:
                logger.info("frame %s unreadable: %s", frame.key or "main", error)
                continue
            for raw in (data or {}).get("items", []):
                descriptor = self.descriptor(frame, raw["d"])
                if descriptor is None:
                    continue
                handle = self.register(frame, raw["ref"], descriptor)
                out.append(Item(handle, frame, raw["ref"], descriptor, raw["s"], bool(raw.get("i"))))
        return out

    # -- port: navigation and reading ---------------------------------------------

    async def url(self) -> str:
        return self.pw.url

    async def run_script(self, code: str, *, timeout_s: float = 20.0) -> str:
        """A model's script over this page, in a fresh isolated world of its own; what it returned, as JSON.

        It reads only: while it runs, nothing but GETs to the page's own origin leaves; cookies, stored data and
        typed passwords or card numbers read as empty.
        """

        main = self.frames.get("")
        if main is None:
            await self.frames.refresh()
            main = self.frames.get("")
        if main is None:
            raise PageGone("no main frame")
        parts = urlsplit(await self.url())
        origin = f"{parts.scheme}://{parts.netloc}".casefold()
        world = await self.frames.send(main, "Page.createIsolatedWorld",
                                       {"frameId": main.frame_id, "worldName": "hydra-script"})
        with self.guard.reading_only(origin):
            reply = await asyncio.wait_for(self.frames.send(main, "Runtime.evaluate", {
                "expression": _SCRIPT % code, "contextId": int(world["executionContextId"]), "returnByValue": True,
                "awaitPromise": True, "timeout": int(timeout_s * 1000)}), timeout_s + 2)
        if failed := reply.get("exceptionDetails"):
            said = failed.get("exception", {}).get("description") or failed.get("text") or "the script failed"
            raise ScriptFailed(str(said).splitlines()[0][:200])
        return str(reply.get("result", {}).get("value") or "null")

    async def _passed_checks(self, url: str) -> None:
        """A check already passed for this site stays passed in the browser too."""

        if url == "about:blank" or self.theirs:
            return
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if kept := self._host.checks.get(origin):
            await self.pw.context.add_cookies([{"name": n, "value": v, "url": origin} for n, v in kept.items()])
        if self.identity is not IdentityMode.PERSON_SESSION or (signins := self._host.signins) is None:
            return  # the person's session goes to their own profile only
        handle = signins.handle_at(origin + "/")
        if handle is None:
            return
        header, secret = signins.vault.credential(handle, origin + "/", IdentityMode.PERSON_SESSION)
        if header.lower() != "cookie":
            return
        held = {c["name"] for c in await self.pw.context.cookies(origin)}  # the site's own newer cookie stays
        pairs = [part.strip().partition("=") for part in secret.get_secret_value().split(";")]
        fresh: list[Any] = [{"name": n, "value": v, "url": origin} for n, _, v in pairs if n and n not in held]
        if fresh:
            await self.pw.context.add_cookies(fresh)

    async def refused(self) -> bool:
        """The page was refused outright (HTTP 403 or 451), with no check anyone could pass."""

        if self.capture.document_status not in (403, 451) or self.capture.document_challenged:
            return False
        try:
            signals = await self.call_main("signals")
        except (PageGone, PageUnresponsive):
            return False
        return not (signals["challenge"] or _CHECK_TITLE.match(signals["title"]))

    async def cookies(self) -> list[dict[str, str]]:
        """The cookies this page's profile holds for its address."""

        return [{"name": c.get("name", ""), "value": c.get("value", "")}
                for c in await self.pw.context.cookies(self.pw.url)]

    async def goto(self, url: str, *, timeout_s: float = constants.NAVIGATION_TIMEOUT_S) -> SettleReport:
        scheme = urlsplit(url).scheme.lower()
        if scheme not in ("http", "https") and url != "about:blank":
            raise ValueError(f"only http(s) pages are opened, not {scheme or 'a relative'!r} URLs")
        await self._passed_checks(url)
        await self.mark("open")
        start_seq, downloads = self.capture.last_seq, len(self.download_names)
        self.capture.document_status = None
        self.capture.document_challenged = False
        self.capture.document_refused = False
        self.capture.navigating = True
        started = asyncio.get_running_loop().time()

        def failed() -> SettleReport:
            return SettleReport(state=PageState.ERROR, epoch=self.epoch,
                                waited_s=asyncio.get_running_loop().time() - started)

        try:
            await self.pw.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
        except Exception as error:  # noqa: BLE001 - reported as a state, never raised as success
            logger.info("navigation to %s failed: %s", redact_text(url), error)
            await asyncio.sleep(config.ACT_GRACE_S)
            if len(self.download_names) == downloads:  # a download ends a navigation; the page stays
                return failed()
        finally:
            self.capture.navigating = False
        if self.document_held(start_seq):
            return failed()
        report = await self.settle()
        self._arrived = self._steps
        return SettleReport(report.state, report.epoch, asyncio.get_running_loop().time() - started)

    def arrived(self) -> bool:
        """Whether nothing was done on the page since ``goto`` waited for it: waiting again buys nothing."""

        return self._arrived == self._steps

    def document_held(self, since: int) -> bool:
        """Whether the gate held a page load asked for after ``since``."""

        return any(r.held and r.resource_type == "document" for r in self.capture.since(since))

    async def settle(self, *, timeout_s: float = constants.SETTLE_BUDGET_S,
                     expect: Expectation | None = None) -> SettleReport:
        return await settling.settle(self, timeout_s=timeout_s, expect=expect)

    async def mark(self, verb: str) -> None:
        """Start a step: tag its requests, remember what was there, reset settle probes."""

        self._steps += 1
        self.acted_at = asyncio.get_running_loop().time()
        self.capture.step = f"{verb}:{self._steps}"
        self.mark_seq = self.capture.last_seq
        self.before = Before()
        with contextlib.suppress(PageGone, PageUnresponsive):
            for frame in self.frames.all():
                await self.frames.call(frame, "mark")

    async def remember_before(self) -> None:
        before = Before(url=self.pw.url)
        for frame in await self.readable_frames():
            try:
                found = await self.frames.call(frame, "before", list(_STRUCTURAL), timeout=config.SNAPSHOT_TIMEOUT_S)
            except (PageGone, PageUnresponsive):
                self.before = Before()
                return
            site = self.frame_site(frame)
            before.raw += [(site, raw) for _, raw in found["items"]]
            for totals, part in ((before.regions, found["regions"]), (before.roles, found["roles"])):
                for key, count in part.items():
                    totals[key] = totals.get(key, 0) + count
        self.before = before

    async def counts(self, name: str, frames: list[Frame] | None = None) -> dict[str, int]:
        total: dict[str, int] = {}
        for frame in frames if frames is not None else await self.readable_frames():
            for key, count in (await self.frames.call(frame, name) or {}).items():
                total[key] = total.get(key, 0) + count
        return total

    async def snapshot(self) -> Snapshot:
        frames = await self.readable_frames()
        items = await self.items(viewport=True, structural=False, frames=frames, again=True)
        texts: list[str] = []
        budget = config.SNAPSHOT_MAX_CHARS
        landmarks: list[str] = []
        parts: list[ComponentInfo] = []
        title = ""
        for index, frame in enumerate(frames):
            share = budget if index == 0 else max(1_000, budget // (len(frames) - 1 or 1) // 2)
            try:
                rendered = await self.frames.call(frame, "render", {"viewport": True, "refs": True, "maxChars": share},
                                                  timeout=config.SNAPSHOT_TIMEOUT_S)
                body = _prefix_refs(rendered.get("text", ""), frame.key)
                if frame.key == "":
                    title = (await self.frames.call(frame, "signals"))["title"]
                landmarks += [f"{frame.key} {m['key']}" if frame.key else m["key"]
                              for m in await self.frames.call(frame, "landmarks")]
                for found in await self.frames.call(frame, "components"):
                    descriptor = self.descriptor(frame, found["d"])
                    if descriptor is None:
                        continue
                    handle = self.register(frame, found["ref"], descriptor)
                    parts.append(ComponentInfo(ComponentKind(found["kind"]), descriptor,
                                               {**found.get("state", {}), "handle": handle}))
            except (PageGone, PageUnresponsive) as error:
                texts.append(f"(frame {frame.key or 'main'} unreadable: {error.code})")
                continue
            if frame.key:
                texts.append(f"== frame {frame.key} {frame.url[:120]} ==")
            texts.append(body)
        elements = tuple(
            ElementCandidate(handle=i.handle, descriptor=i.descriptor, visible=bool(i.state.get("visible", True)),
                             enabled=bool(i.state.get("enabled", True)), value=i.state.get("value"),
                             text=i.descriptor.name, options=tuple(i.state.get("options", ())))
            for i in items if i.interactive)
        state = await settling.classify(self)
        return Snapshot(url=self.pw.url, title=title, epoch=self.epoch, state=state, elements=elements,
                        text="\n".join(t for t in texts if t)[: budget + 2_000], landmarks=tuple(landmarks),
                        components=tuple(parts), layout=await self.layout())

    @staticmethod
    def changes(previous: Snapshot, current: Snapshot) -> str:
        """Beyond the port: what appeared (+) and disappeared (-) between two snapshots."""

        diff = difflib.unified_diff(previous.text.splitlines(), current.text.splitlines(), lineterm="", n=0)
        return "\n".join(line for line in diff if line[:1] in "+-" and line[:3] not in ("+++", "---"))

    async def read_text(self, handle: str | None = None, *, max_chars: int = config.READ_MAX_CHARS) -> str:
        """Beyond the port: the full text of the page or one element, tables as rows."""

        if handle is not None:
            found = self.lookup(handle)
            if isinstance(found, str):
                return ""
            record, frame = found
            rendered = await self.frames.call(frame, "render", {"ref": record.ref, "refs": False, "maxChars": max_chars})
            return str(rendered.get("text", ""))
        texts = []
        for frame in await self.readable_frames():
            with contextlib.suppress(PageGone, PageUnresponsive):
                rendered = await self.frames.call(frame, "render", {"refs": False, "maxChars": max_chars},
                                                  timeout=config.SNAPSHOT_TIMEOUT_S)
                if rendered.get("text"):
                    texts.append(rendered["text"])
        return "\n".join(texts)[:max_chars]

    async def read_table(self, handle: str | None = None) -> Mapping[str, Any] | None:
        """Beyond the port: a rectangular table (spans expanded) as ``columns`` and ``rows``."""

        if handle is None:
            return await self.call_main("table", None)
        found = self.lookup(handle)
        if isinstance(found, str):
            return None
        return await self.frames.call(found[1], "table", found[0].ref)

    async def resolve(self, descriptor: ElementDescriptor, *, write: bool = False) -> Resolution:
        items = await self.items(like=descriptor.role)
        match = matching.bind(descriptor, [i.descriptor for i in items], write=write)
        candidates = tuple((items[i].handle, score) for i, score in match.ranked)
        handle = items[match.index].handle if match.index is not None else None
        return Resolution(handle=handle, score=match.best, margin=match.margin, epoch=self.epoch,
                          candidates=candidates)

    async def read_value(self, handle: str) -> str | None:
        found = self.lookup(handle)
        if isinstance(found, str):
            return None
        try:
            return await self.frames.call(found[1], "read", found[0].ref)
        except (PageGone, PageUnresponsive):
            return None

    async def form_of(self, handle: str) -> Mapping[str, Any] | None:
        """Beyond the port: the method, address and fields of the form the element submits."""

        found = self.lookup(handle)
        if isinstance(found, str):
            return None
        try:
            return await self.frames.call(found[1], "form", found[0].ref)
        except (PageGone, PageUnresponsive):
            return None

    async def record_texts(self, handles: Sequence[str]) -> dict[str, str]:
        """Beyond the port: the text of the row, list item or card each element sits in."""

        by_frame: dict[str, list[tuple[str, str]]] = {}
        for handle in handles:
            found = self.lookup(handle)
            if not isinstance(found, str):
                by_frame.setdefault(found[1].key, []).append((handle, found[0].ref))
        texts: dict[str, str] = {}
        for key, items in by_frame.items():
            frame = self.frames.get(key)
            if frame is None:
                continue
            with contextlib.suppress(PageGone, PageUnresponsive):
                shown = await self.frames.call(frame, "recordTexts", [ref for _, ref in items],
                                               timeout=config.SNAPSHOT_TIMEOUT_S)
                texts.update({handle: str(text) for (handle, _), text in zip(items, shown or [])})
        return texts

    async def select_options(self, handle: str) -> list[tuple[str, str]]:
        """Beyond the port: a select's ``(value, shown label)`` pairs, the selected one first,
        disabled ones left out."""

        found = self.lookup(handle)
        if isinstance(found, str):
            return []
        try:
            options = await self.frames.call(found[1], "optionList", found[0].ref)
        except (PageGone, PageUnresponsive):
            return []
        offered = [o for o in options or [] if not o.get("disabled") and o.get("value")]
        offered.sort(key=lambda o: not o.get("selected"))
        return [(str(o["value"]), str(o["label"])) for o in offered]

    # -- port: acting and checking --------------------------------------------------

    async def act(self, step: HumanStep, handle: str | None, *, value: Any = None,
                  timeout_s: float = constants.STEP_TIMEOUT_S) -> ActReport:
        async with self.act_lock:
            return await verbs.act(self, step, handle, value=value, timeout_s=timeout_s)

    async def press_enter(self, handle: str) -> ActReport:
        """Beyond the port: submit the form a text field belongs to, as its Enter key does."""

        async with self.act_lock:
            return await verbs.report(self, False, constants.STEP_TIMEOUT_S, verbs.enter(self, handle))

    async def component(self, element: ElementDescriptor, op: ComponentOp, args: Mapping[str, Any]) -> ActReport:
        async with self.act_lock:
            return await components.run(self, element, op, args)

    async def check(self, expect: Expectation, *, since_request: str | None = None) -> CheckResult:
        return await expectations.check(self, expect, since_request=since_request)

    async def captured_requests(self, *, since: str | None = None) -> list[CapturedRequest]:
        await self.capture.drain()
        seq = 0
        if since and since.startswith("r") and since[1:].isdigit():
            seq = int(since[1:])
        return [record.captured() for record in self.capture.since(seq)]

    async def embedded_state(self) -> Mapping[str, Any]:
        state: dict[str, Any] = dict(await self.call_main("embedded") or {})
        # Framework globals live in the main world; read by value with a deadline.
        expression = ("(() => { const out = {}; for (const k of ['__NEXT_DATA__', '__NUXT__', '__INITIAL_STATE__', "
                      "'__APOLLO_STATE__', '__PRELOADED_STATE__']) { try { const v = window[k]; if (v && typeof v === "
                      "'object' && !(v instanceof Element)) { const s = JSON.stringify(v); if (s.length < 1000000) "
                      "out[k] = JSON.parse(s); } } catch {} } return out; })()")
        with contextlib.suppress(Exception):
            result = await asyncio.wait_for(self.frames.main.send(
                "Runtime.evaluate", {"expression": expression, "returnByValue": True, "timeout": 2000}),
                config.READ_TIMEOUT_S)
            state["globals"] = result.get("result", {}).get("value") or {}
        return redact(state)  # server-rendered state often carries tokens (SCH-05)

    async def screenshot(self, *, region: tuple[int, int, int, int] | None = None) -> bytes:
        """PNG of the viewport, or of a region in viewport CSS px (as element boxes), at most 1,024 px."""

        params: dict[str, Any] = {"format": "png", "captureBeyondViewport": region is not None}
        if region is not None:
            x, y, width, height = region
            if width <= 0 or height <= 0:
                raise ValueError("a screenshot region needs a positive width and height")
            scale = min(1.0, constants.L0_CROP_MAX_SIDE_PX / max(width, height))
            scrolled_x, scrolled_y = await self.call_main("scrollOffset")  # CDP clips in document px
            params["clip"] = {"x": x + scrolled_x, "y": y + scrolled_y, "width": width, "height": height,
                              "scale": scale}
        result = await asyncio.wait_for(self.frames.main.send("Page.captureScreenshot", params),
                                        config.SNAPSHOT_TIMEOUT_S)
        return base64.b64decode(result["data"])

    async def webmcp_tools(self) -> list[WebMcpTool]:
        return await self.webmcp.tools()

    async def call_webmcp(self, name: str, args: Mapping[str, Any], *, timeout_s: float) -> Any:
        return await self.webmcp.call(name, args, timeout_s=timeout_s)

    def writing(self, values: Collection[str]) -> AbstractContextManager[None]:
        return self.guard.writing(values)

    async def close_overlay(self) -> str | None:
        """Beyond the port: close one blocking, non-consent overlay (§14.10.1)."""

        async with self.act_lock:
            return await settling.close_overlay(self)

    async def layout(self) -> Layout:
        signals = await self.call_main("layoutSignals")
        host = urlsplit(self.pw.url).netloc or "about"
        canonical = urlsplit(signals.get("canonical") or "").netloc
        return Layout(form_factor=FormFactor.for_width(signals["width"]),
                      variant=VariantKey(host=host, alternate_of=canonical if canonical and canonical != host else None,
                                         landmarks=tuple(signals.get("landmarks", ()))))

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for task in list(self._tasks):
            task.cancel()
        await self._host.release(self)
