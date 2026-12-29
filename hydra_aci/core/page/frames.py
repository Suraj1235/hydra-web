"""Every frame's isolated world, across processes, with a deadline on every call.

Why CDP sessions per local root: an out-of-process (cross-origin) iframe is its
own target, invisible to the page session's frame tree, and the default headless
shell hides that bug by running it in process. Each frame gets an isolated world
(``Page.createIsolatedWorld`` shares the one the document-start script ran in),
so page code cannot forge or hang a read. A frame stuck in its own JavaScript is
terminated once, then reported as unresponsive.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import CDPSession, Frame as PlaywrightFrame, Page

from ..schema import HydraError
from . import config
from .scripts import RUNTIME_JS, WORLD_NAME

# Passes the tab's ref floor in and the runtime's next ref out, so refs are never reused.
_CALL = """function(floor, name, args) {
  const h = globalThis.__hydra;
  if (!h) return { __missing: true };
  h.floor(floor);
  const result = h[name](...args);
  return result && typeof result.then === 'function' ? result.then((v) => [v, h.floor(0)]) : [result, h.floor(0)];
}"""
_CALL_BY_HANDLE = "function(name, args) { const h = globalThis.__hydra; return h ? h[name](...args) : { __missing: true }; }"


class PageUnresponsive(HydraError):
    """A read did not return within its deadline (hung or hostile page)."""

    code = "page_unresponsive"


class PageGone(HydraError):
    """The frame or page closed or navigated during the call."""

    code = "page_gone"


@dataclass
class Frame:
    key: str  # "" for the main frame, else "f1", "f2", ...
    frame_id: str
    parent_key: str | None
    session: CDPSession
    url: str = ""
    origin: str = ""
    loader_id: str = ""
    context_id: int | None = None
    is_local_root: bool = False  # the root of its own CDP session (main page or OOPIF)
    order: int = 0
    closed_checked: bool = field(default=False)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") else parts.scheme or "about"


class Frames:
    """The live frame tree of one Playwright page."""

    def __init__(self, page: Page, on_new_document: Callable[[Frame], None], ref_floor: list[int], *,
                 on_moved: Callable[[Frame], None] | None = None) -> None:
        self._floor = ref_floor  # shared by every document of one tab (a one-element box)
        self._page = page
        self._on_new_document = on_new_document
        self._on_moved = on_moved
        self._frames: dict[str, Frame] = {}  # by CDP frame id
        self._keys: dict[str, str] = {}  # frame id -> key, stable for the page's life
        self._next_key = 0
        self._main: CDPSession | None = None
        self._main_id = ""
        self._oopif: dict[PlaywrightFrame, CDPSession] = {}
        self._in_process: set[PlaywrightFrame] = set()
        self._sessions_ready: set[CDPSession] = set()
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[CDPSession], Any]] = []
        page.on("framenavigated", self._forget)

    def on_session(self, callback: Callable[[CDPSession], Any]) -> None:
        """Run ``callback`` for the page session and every OOPIF session."""

        self._listeners.append(callback)

    def _forget(self, frame: PlaywrightFrame) -> None:
        self._in_process.discard(frame)  # a navigation can move a frame out of process

    async def attach(self) -> None:
        self._main = await self._page.context.new_cdp_session(self._page)
        await self._prepare(self._main)
        await self.refresh()

    @property
    def main(self) -> CDPSession:
        assert self._main is not None
        return self._main

    async def _prepare(self, session: CDPSession) -> None:
        await self._send(session, "Page.enable")
        await self._send(session, "DOM.enable")
        await self._send(session, "Page.addScriptToEvaluateOnNewDocument",
                         {"source": RUNTIME_JS, "worldName": WORLD_NAME, "runImmediately": True})
        session.on("Page.frameNavigated", lambda event, s=session: self._navigated(event, s))
        session.on("Page.navigatedWithinDocument", self._moved)
        self._sessions_ready.add(session)
        for callback in self._listeners:
            await callback(session)

    def _navigated(self, event: dict[str, Any], session: CDPSession) -> None:
        info = event.get("frame", {})
        frame = self._frames.get(info.get("id", ""))
        if frame is None:
            return
        frame.url = info.get("url", "") + info.get("urlFragment", "")
        frame.origin = info.get("securityOrigin") or _origin(frame.url)
        loader = info.get("loaderId", "")
        if loader != frame.loader_id:
            frame.loader_id = loader
            frame.context_id = None
            frame.session = session
            self._on_new_document(frame)

    def _moved(self, event: dict[str, Any]) -> None:
        frame = self._frames.get(event.get("frameId", ""))
        if frame is not None and event.get("url", frame.url) != frame.url:
            frame.url = event["url"]
            if self._on_moved is not None:
                self._on_moved(frame)

    async def _send(self, session: CDPSession, method: str, params: dict[str, Any] | None = None,
                    *, timeout: float = config.READ_TIMEOUT_S) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(session.send(method, params or {}), timeout)
        except TimeoutError as error:
            raise PageUnresponsive(f"{method} did not answer within {timeout:g}s") from error
        except Exception as error:
            text = str(error)
            if "closed" in text or "detached" in text or "crash" in text.lower() or "Target page" in text:
                raise PageGone(text) from error
            raise

    async def send(self, frame: Frame, method: str, params: dict[str, Any] | None = None,
                   *, timeout: float = config.READ_TIMEOUT_S) -> dict[str, Any]:
        return await self._send(frame.session, method, params, timeout=timeout)

    def get(self, key: str) -> Frame | None:
        return next((f for f in self._frames.values() if f.key == key), None)

    def knows(self, frame_id: str) -> bool:
        """Whether this tab has ever held the frame."""

        return frame_id in self._keys

    def all(self) -> list[Frame]:
        return sorted(self._frames.values(), key=lambda f: f.order)

    @property
    def top_origin(self) -> str:
        main = self.get("")
        return main.origin if main else ""

    async def refresh(self) -> list[Frame]:
        """Re-read the frame trees of the page and every out-of-process iframe."""

        async with self._lock:
            found: list[tuple[dict[str, Any], str | None, CDPSession, bool]] = []

            def walk(node: dict[str, Any], parent: str | None, session: CDPSession, root: bool) -> None:
                info = node["frame"]
                found.append((info, parent, session, root))
                for child in node.get("childFrames", []):
                    walk(child, info["id"], session, False)

            tree = await self._send(self.main, "Page.getFrameTree")
            walk(tree["frameTree"], None, self.main, True)
            self._main_id = tree["frameTree"]["frame"]["id"]
            for child in self._page.frames[1:]:
                if len(found) >= config.MAX_FRAMES:
                    break
                session = await self._oopif_session(child)
                if session is None:
                    continue
                try:
                    sub = (await self._send(session, "Page.getFrameTree"))["frameTree"]
                except (PageGone, PageUnresponsive):
                    self._oopif.pop(child, None)
                    continue
                walk(sub, sub["frame"].get("parentId"), session, True)
            live: dict[str, Frame] = {}
            for order, (info, parent, session, root) in enumerate(found):
                frame_id = info["id"]
                if frame_id in live:  # listed by the parent session and by its own: its own wins
                    if not root:
                        continue
                parent_key = None if parent is None else ("" if parent == self._main_id else self._keys.get(parent))
                if frame_id == self._main_id:
                    self._keys[frame_id] = ""
                elif frame_id not in self._keys:
                    self._next_key += 1
                    self._keys[frame_id] = f"f{self._next_key}"
                key = self._keys[frame_id]
                old = self._frames.get(frame_id)
                url = info.get("url", "") + info.get("urlFragment", "")
                frame = Frame(key=key, frame_id=frame_id, parent_key=parent_key, session=session, url=url,
                              origin=info.get("securityOrigin") or _origin(url), loader_id=info.get("loaderId", ""),
                              is_local_root=root, order=order)
                if old is not None and old.loader_id == frame.loader_id and old.session is session:
                    frame.context_id = old.context_id
                elif old is not None:
                    self._on_new_document(frame)
                live[frame_id] = frame
            self._frames = live
            return self.all()

    async def _oopif_session(self, child: PlaywrightFrame) -> CDPSession | None:
        if child in self._oopif:
            if child.is_detached():
                self._oopif.pop(child, None)
                return None
            return self._oopif[child]
        if child in self._in_process or child.is_detached():
            return None
        try:
            session = await asyncio.wait_for(self._page.context.new_cdp_session(child), config.READ_TIMEOUT_S)
        except TimeoutError:
            return None
        except Exception:  # noqa: BLE001 - "This frame does not have a separate CDP session"
            self._in_process.add(child)
            return None
        try:
            await self._prepare(session)
        except (PageGone, PageUnresponsive):
            return None
        self._oopif[child] = session
        return session

    async def _world(self, frame: Frame) -> int:
        if frame.context_id is None:
            result = await self.send(frame, "Page.createIsolatedWorld", {"frameId": frame.frame_id, "worldName": WORLD_NAME})
            frame.context_id = int(result["executionContextId"])
        return frame.context_id

    async def evaluate(self, frame: Frame, expression: str) -> Any:
        context = await self._world(frame)
        result = await self.send(frame, "Runtime.evaluate",
                                 {"expression": expression, "contextId": context, "returnByValue": True})
        if result.get("exceptionDetails"):
            raise PageGone(str(result["exceptionDetails"].get("exception", {}).get("description", "script failed")))
        return result.get("result", {}).get("value")

    async def call(self, frame: Frame, name: str, *args: Any, timeout: float = config.READ_TIMEOUT_S,
                   by_value: bool = True) -> Any:
        """``globalThis.__hydra.name(*args)`` in the frame's isolated world."""

        terminated = False
        for attempt in range(4):
            try:
                context = await self._world(frame)
                arguments: list[dict[str, Any]] = [{"value": name}, {"value": list(args)}]
                if by_value:
                    arguments.insert(0, {"value": self._floor[0]})
                result = await self.send(frame, "Runtime.callFunctionOn", {
                    "functionDeclaration": _CALL if by_value else _CALL_BY_HANDLE, "executionContextId": context,
                    "arguments": arguments, "returnByValue": by_value,
                    "awaitPromise": True, "objectGroup": "hydra"}, timeout=timeout)
            except PageUnresponsive:
                if terminated:
                    raise
                terminated = True
                # The page is stuck in its own script: stop it so the harness can read and leave.
                with contextlib.suppress(Exception):
                    await self.send(frame, "Runtime.terminateExecution", timeout=2.0)
                continue
            except PageGone:
                raise
            except Exception as error:  # noqa: BLE001 - a destroyed context after navigation
                if attempt < 3 and ("context" in str(error).lower() or "Cannot find" in str(error)):
                    frame.context_id = None
                    continue
                raise PageGone(str(error)) from error
            details = result.get("exceptionDetails")
            if details:
                message = str(details.get("exception", {}).get("description") or details.get("text"))
                if "terminat" in message.lower():
                    raise PageUnresponsive(f"the page script was stopped during {name}")
                raise PageGone(message)
            payload = result.get("result", {})
            if not by_value:
                return payload
            value = payload.get("value")
            if isinstance(value, dict) and value.get("__missing"):
                await self.evaluate(frame, RUNTIME_JS)  # injected after the document started
                continue
            if isinstance(value, list) and len(value) == 2:
                self._floor[0] = max(self._floor[0], int(value[1]))
                return value[0]
            return value
        raise PageGone(f"the runtime could not be installed in frame {frame.key or 'main'}")

    async def object_id(self, frame: Frame, ref: str) -> str | None:
        payload = await self.call(frame, "element", ref, by_value=False)
        return payload.get("objectId") if payload and payload.get("subtype") != "null" else None

    async def release(self, frame: Frame) -> None:
        with contextlib.suppress(Exception):
            await self.send(frame, "Runtime.releaseObjectGroup", {"objectGroup": "hydra"})

    async def attach_closed_roots(self, frame: Frame, *, again: bool = False, rounds: int = 3) -> int:
        """Closed shadow roots are invisible to page JavaScript; CDP exposes them.

        ``again`` also asks about hosts seen before (a root can be attached late).
        """

        total = 0
        for turn in range(rounds):
            array = await self.call(frame, "closedCandidates", again and turn == 0, by_value=False)
            if not array.get("objectId"):
                return total
            props = await self.send(frame, "Runtime.getProperties",
                                    {"objectId": array["objectId"], "ownProperties": True})
            hosts = [p["value"]["objectId"] for p in props.get("result", [])
                     if p.get("name", "").isdigit() and p.get("value", {}).get("objectId")]

            async def closed_of(object_id: str) -> str | None:
                node = await self.send(frame, "DOM.describeNode", {"objectId": object_id, "depth": 0, "pierce": True})
                for root in node.get("node", {}).get("shadowRoots", []):
                    if root.get("shadowRootType") == "closed":
                        resolved = await self.send(frame, "DOM.resolveNode", {
                            "backendNodeId": root["backendNodeId"], "executionContextId": frame.context_id,
                            "objectGroup": "hydra"})
                        return resolved.get("object", {}).get("objectId")
                return None

            roots = [r for r in await asyncio.gather(*(closed_of(h) for h in hosts)) if r]
            if not roots:
                break
            await self.send(frame, "Runtime.callFunctionOn", {
                "functionDeclaration": "function(...r) { return globalThis.__hydra.addClosedRoots(...r); }",
                "executionContextId": frame.context_id, "arguments": [{"objectId": r} for r in roots],
                "returnByValue": True})
            total += len(roots)
        await self.release(frame)
        return total

    async def owner(self, frame: Frame) -> tuple[Frame, str] | None:
        """The iframe element (as an object id in the parent's world) that holds ``frame``."""

        if frame.parent_key is None:
            return None
        parent = self.get(frame.parent_key)
        if parent is None:
            return None
        try:
            node = await self.send(parent, "DOM.getFrameOwner", {"frameId": frame.frame_id})
            context = await self._world(parent)
            resolved = await self.send(parent, "DOM.resolveNode", {
                "backendNodeId": node["backendNodeId"], "executionContextId": context, "objectGroup": "hydra"})
        except (PageGone, PageUnresponsive):
            return None
        except Exception:  # noqa: BLE001 - the frame detached
            return None
        return parent, str(resolved["object"]["objectId"])

    async def call_on(self, frame: Frame, object_id: str, function: str, *args: Any) -> Any:
        result = await self.send(frame, "Runtime.callFunctionOn", {
            "functionDeclaration": function, "objectId": object_id,
            "arguments": [{"value": a} for a in args], "returnByValue": True})
        return result.get("result", {}).get("value")

    async def visible(self, frame: Frame) -> bool:
        """Child frames that are hidden or tiny (tracking pixels) are not read."""

        if frame.parent_key is None:
            return True
        found = await self.owner(frame)
        if found is None:
            return False
        parent, object_id = found
        box = await self.call_on(parent, object_id, "function() { const r = this.getBoundingClientRect(); "
                                 "const s = getComputedStyle(this); return [r.width, r.height, s.visibility, s.display]; }")
        return bool(box) and box[0] >= 4 and box[1] >= 4 and box[2] != "hidden" and box[3] != "none"
