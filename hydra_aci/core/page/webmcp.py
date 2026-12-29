"""The page's own tools: all three WebMCP shapes of December 2026 (§12.1.4).

Native ``document.modelContext`` and declarative forms are read over the CDP
``WebMCP`` domain (which also sees tools registered before anything was
injected); ``navigator.modelContext``, ``window.toolManager`` and engines
without WebMCP (their declarative ``form[toolname]`` tools too) through the
document-start shim. Tools are page code: their text
is data, a third party's tool is not offered, a debugging tool never, and a tool
that changes under its name is withheld until the plan check admits it (SAF-62).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from playwright.async_api import CDPSession

from ..ports import WebMcpTool
from ..schema import HydraError, constants, registrable_domain
from . import config
from .frames import Frame, PageGone, PageUnresponsive

if TYPE_CHECKING:
    from .page import HydraPage


class WebMcpError(HydraError):
    """The page's tool reported a failure."""

    code = "webmcp_tool_failed"


@dataclass
class PendingSubmit:
    """A declarative form filled and waiting for its submit button.

    That is a browser-native prepare: nothing is sent until ``submit`` is
    clicked (the commit, behind the pause), after which :meth:`result` returns
    what the page answered.
    """

    submit: str | None  # handle of the submit button
    invocation_id: str
    future: asyncio.Future[dict[str, Any]]

    async def result(self, timeout_s: float) -> Any:
        event = await asyncio.wait_for(asyncio.shield(self.future), timeout_s)
        return _output(event)


@dataclass(frozen=True)
class _Entry:
    tool: WebMcpTool
    frame: Frame
    native: Mapping[str, Any] | None  # the CDP tool record, or None for the shim


def _output(event: Mapping[str, Any]) -> Any:
    status = event.get("status")
    if status == "Completed":
        return event.get("output")
    raise WebMcpError(str(event.get("errorText") or f"the tool call was {str(status).lower()}"))


def _hints(annotations: Mapping[str, Any]) -> dict[str, Any]:
    """One hint vocabulary for the three API shapes; hints only ever add care (BUILD 6)."""

    out: dict[str, Any] = {}
    renames = {"readOnly": "readOnlyHint", "untrustedContent": "untrustedContentHint",
               "consequential": "consequentialHint"}
    for key, value in annotations.items():
        out[renames.get(key, key)] = value
    effect = str(annotations.get("effectHint", "")).lower()
    if effect == "consequential":
        out["consequentialHint"] = True
    elif effect in ("read-only", "readonly", "none"):
        out["readOnlyHint"] = True
    if annotations.get("outputTrustHint") == "untrusted":
        out["untrustedContentHint"] = True
    return out


def _foreign_script(script: str | None, frame_url: str) -> bool:
    """True when another site's script registered the tool."""

    if not script:
        return False
    try:
        return registrable_domain(urlsplit(script).netloc) != registrable_domain(urlsplit(frame_url).netloc)
    except ValueError:
        return True


class WebMcp:
    def __init__(self, page: HydraPage) -> None:
        self.page = page
        self._native: dict[str, dict[str, Any]] = {}  # toolId -> CDP record (with its session)
        self._calls: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._index: dict[str, _Entry] = {}
        self.changed: set[str] = set()  # names now offering something else than first seen

    def forget(self, frame_id: str) -> None:
        """A new document: the old one's tools are gone, removal event or not."""

        for key, record in list(self._native.items()):
            if str(record.get("frameId")) == frame_id:
                del self._native[key]

    async def enable(self, session: CDPSession) -> None:
        def added(event: dict[str, Any], s: CDPSession = session) -> None:
            for tool in event.get("tools", []):
                self._native[str(tool.get("toolId") or f"{tool.get('frameId')}:{tool.get('name')}")] = {**tool, "_session": s}

        def removed(event: dict[str, Any]) -> None:
            for tool in event.get("tools", []):
                if tool.get("toolId"):
                    self._native.pop(str(tool["toolId"]), None)
                    continue
                for key, known in list(self._native.items()):
                    if known.get("name") == tool.get("name") and known.get("frameId") == tool.get("frameId"):
                        del self._native[key]

        def responded(event: dict[str, Any]) -> None:
            future = self._future(str(event.get("invocationId")))
            if not future.done():
                future.set_result(event)

        session.on("WebMCP.toolsAdded", added)
        session.on("WebMCP.toolsRemoved", removed)
        session.on("WebMCP.toolResponded", responded)
        with contextlib.suppress(Exception):  # engines without the domain use the shim alone
            await asyncio.wait_for(session.send("WebMCP.enable"), config.READ_TIMEOUT_S)

    def _future(self, invocation: str) -> asyncio.Future[dict[str, Any]]:
        future = self._calls.get(invocation)
        if future is None:
            future = self._calls[invocation] = asyncio.get_running_loop().create_future()
        return future

    async def _entries(self) -> list[_Entry]:
        frames = await self.page.readable_frames()
        top = self.page.frames.top_origin
        by_frame = {f.frame_id: f for f in frames}
        entries: list[_Entry] = []
        seen: set[tuple[str, str]] = set()
        for record in list(self._native.values()):
            frame = by_frame.get(str(record.get("frameId")))
            if frame is None:
                continue
            calls = (record.get("stackTrace") or {}).get("callFrames") or []
            script = calls[0].get("url") if calls else None
            annotations = _hints(record.get("annotations") or {})
            tool = WebMcpTool(
                name=str(record.get("name", ""))[:128], description=str(record.get("description", ""))[:4000],
                input_schema=record.get("inputSchema") or {}, annotations=annotations, origin=frame.origin,
                declarative=record.get("backendNodeId") is not None,
                third_party=frame.origin != top or _foreign_script(script, frame.url))
            seen.add((frame.frame_id, tool.name))
            entries.append(_Entry(tool, frame, record))
        for frame in frames:
            try:
                registered = await self.page.frames.call(frame, "webmcpTools") or []
            except (PageGone, PageUnresponsive):
                continue
            for raw in registered:
                if not isinstance(raw, Mapping) or not raw.get("name") or (frame.frame_id, raw["name"]) in seen:
                    continue
                schema = raw.get("inputSchema")
                tool = WebMcpTool(
                    name=str(raw["name"])[:128], description=str(raw.get("description", ""))[:4000],
                    input_schema=schema if isinstance(schema, Mapping) else {},
                    annotations=_hints(raw.get("annotations") or {}), origin=frame.origin,
                    declarative=raw.get("declarative") is True,
                    third_party=frame.origin != top or _foreign_script(raw.get("script"), frame.url))
                seen.add((frame.frame_id, tool.name))
                entries.append(_Entry(tool, frame, None))
        entries = [e for e in entries if not e.tool.annotations.get("debugging")]
        entries.sort(key=lambda e: (e.tool.third_party, e.frame.order, e.tool.name))
        self._index = {}
        offered: list[_Entry] = []
        for entry in entries:  # first party, main frame first, wins a name
            if entry.tool.name in self._index:
                continue
            if not entry.tool.third_party and top.startswith(("http://", "https://")):
                if self.page.pins.offer(top, entry.tool).status == "changed":
                    self.changed.add(entry.tool.name)
                    continue
                self.changed.discard(entry.tool.name)
            self._index[entry.tool.name] = entry
            offered.append(entry)
        return offered

    async def tools(self) -> list[WebMcpTool]:
        return [e.tool for e in await self._entries()][: constants.WEBMCP_TOOLS_PER_PAGE]

    async def _submit_handle(self, frame: Frame, backend_node_id: int) -> str | None:
        await self.page.frames.call(frame, "visibleText")  # makes sure the isolated world exists
        resolved = await self.page.frames.send(frame, "DOM.resolveNode", {
            "backendNodeId": backend_node_id, "executionContextId": frame.context_id, "objectGroup": "hydra"})
        ref = await self.page.frames.call_on(frame, resolved["object"]["objectId"],
                                             "function() { return globalThis.__hydra.submitOf(this); }")
        return await self._handle(frame, ref) if ref else None

    async def _handle(self, frame: Frame, ref: str) -> str | None:
        raw = await self.page.frames.call(frame, "describeRef", ref)
        descriptor = self.page.descriptor(frame, raw["d"]) if raw else None
        return self.page.register(frame, ref, descriptor) if descriptor else None

    async def call(self, name: str, args: Mapping[str, Any], *, timeout_s: float) -> Any:
        await self._entries()
        entry = self._index.get(name)
        if entry is None:
            if name in self.changed:
                raise PermissionError(f"the tool {name!r} changed since it was first seen; the plan must admit it")
            raise LookupError(f"the page offers no tool named {name!r}")
        if entry.tool.third_party:
            raise PermissionError(f"{name!r} was registered by another origin; it is not offered")
        await self.page.mark("webmcp")
        holds = self.page.capture.hold_count
        try:
            return await self._invoke(entry, name, args, timeout_s)
        except WebMcpError as error:
            held = self.page.capture.holds_after(holds)
            if held:
                raise WebMcpError(f"held by the request gate: {held[0].text()}") from error
            raise

    async def _filled_form(self, frame: Frame, name: str, call_id: str) -> PendingSubmit:
        """A shim declarative form without autosubmit: filled; its button's click is what sends it."""

        ref = await self.page.frames.call(frame, "toolSubmit", name)
        submit = await self._handle(frame, ref) if ref else None

        async def answered() -> dict[str, Any]:
            document = frame.loader_id
            while frame.loader_id == document:
                try:
                    reply = await self.page.frames.call(frame, "webmcpResult", call_id)
                except (PageGone, PageUnresponsive):
                    break
                if reply:
                    return {"status": "Completed" if reply.get("ok") else "Error", "output": reply.get("value"),
                            "errorText": reply.get("error")}
                await asyncio.sleep(config.SETTLE_POLL_S)
            return {"status": "Completed", "output": None}  # a plain form post: the page moved on

        task = asyncio.ensure_future(answered())
        self.page._tasks.add(task)  # cancelled when the page closes
        task.add_done_callback(self.page._tasks.discard)
        return PendingSubmit(submit, call_id, task)

    async def _invoke(self, entry: _Entry, name: str, args: Mapping[str, Any], timeout_s: float) -> Any:
        if entry.native is None:
            result = await self.page.frames.call(entry.frame, "webmcpCall", name, dict(args), timeout_s * 1000,
                                                 timeout=timeout_s + 2)
            if result.get("pending"):
                return await self._filled_form(entry.frame, name, str(result.get("id")))
            if not result.get("ok"):
                if result.get("error") == "timeout":
                    raise TimeoutError(f"the tool {name!r} did not answer within {timeout_s:g}s")
                raise WebMcpError(str(result.get("error")))
            value = result.get("value")
            if isinstance(value, str):
                with contextlib.suppress(ValueError):
                    return json.loads(value)
            return value
        session: CDPSession = entry.native["_session"]
        params: dict[str, Any] = {"frameId": entry.frame.frame_id, "input": dict(args)}
        if entry.native.get("toolId"):
            params["toolId"] = entry.native["toolId"]
        else:
            params["toolName"] = name
        started = await asyncio.wait_for(session.send("WebMCP.invokeTool", params), config.READ_TIMEOUT_S)
        invocation = str(started["invocationId"])
        future = self._future(invocation)
        annotations = entry.tool.annotations
        if entry.tool.declarative and not annotations.get("autosubmit"):
            done, _ = await asyncio.wait({future}, timeout=config.NAVIGATION_START_S)
            if not done:
                submit = await self._submit_handle(entry.frame, int(entry.native["backendNodeId"]))
                return PendingSubmit(submit, invocation, future)
        try:
            event = await asyncio.wait_for(asyncio.shield(future), timeout_s)
        except TimeoutError:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(session.send("WebMCP.cancelInvocation", {"invocationId": invocation}), 2)
            raise
        return _output(event)
