"""Change two kinds of response on their way into the browser (§16.2).

Why: Chromium acts on a ``Speculation-Rules`` response header without request
interception, so a page could make it fetch URLs the gate never sees; the header
is removed (inline rules are removed in the page). And a web worker's WebSocket
sends bypass the page's socket routing, so network worker scripts get the worker
gate prepended. Everything else passes unchanged.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from playwright.async_api import Browser, CDPSession

from .scripts import WORKER_GATE_JS

logger = logging.getLogger("hydra_aci.core.page")

_NO_DOCUMENT = frozenset({204, 205, 301, 302, 303, 307, 308})  # these answers show no document

_GATE = WORKER_GATE_JS.encode()
_BOM = b"\xef\xbb\xbf"
# A "use strict" directive only counts before the first statement: the gate goes after it.
_STRICT = re.compile(rb"\A(?:\s+|//[^\n]*\n|/\*.*?\*/)*(['\"])use strict\1[ \t]*;?", re.S)


def gated_worker(body: bytes) -> bytes:
    """``body`` with the worker gate as its first statement."""

    at = len(_BOM) if body.startswith(_BOM) else 0
    directive = _STRICT.match(body[at:])
    if directive:
        at += directive.end()
    return body[:at] + b"\n;" + _GATE + b";\n" + body[at:]


def _is_script(headers: Sequence[Mapping[str, str]]) -> bool:
    return any(h["name"].lower() == "content-type" and "javascript" in h["value"].lower() for h in headers)


class ResponseRewriter:
    """One browser-wide CDP session, at the response stage only (net/ owns the request stage)."""

    def __init__(self, document_headers: Mapping[str, str] | None = None) -> None:
        self._add = [{"name": k, "value": v} for k, v in (document_headers or {}).items()]
        self._session: CDPSession | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def install(self, browser: Browser) -> None:
        self._session = await browser.new_browser_cdp_session()
        self._session.on("Fetch.requestPaused", self._on_paused)
        await self._session.send("Fetch.enable", {"patterns": [
            {"urlPattern": "*", "resourceType": kind, "requestStage": "Response"} for kind in ("Document", "Other")]})

    def _on_paused(self, event: dict[str, Any]) -> None:
        task = asyncio.ensure_future(self._paused(event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _paused(self, event: dict[str, Any]) -> None:
        assert self._session is not None
        request_id = event["requestId"]
        status = event.get("responseStatusCode")
        headers: list[dict[str, str]] = event.get("responseHeaders", [])
        worker = event.get("resourceType") == "Other" and _is_script(headers)
        add = self._add if event.get("resourceType") == "Document" and status not in _NO_DOCUMENT else []
        try:
            if status is not None and add:  # only a fulfilled response has its policy headers read again
                kept = [h for h in headers if h["name"].lower() != "speculation-rules"]
                await self._fulfill(request_id, status, [*kept, *add])
                return
            if status is not None and 200 <= status < 300:
                if worker:
                    await self._fulfill(request_id, status, headers, gated_worker)
                    return
                kept = [h for h in headers if h["name"].lower() != "speculation-rules"]
                if len(kept) != len(headers):
                    await self._session.send("Fetch.continueResponse", {
                        "requestId": request_id, "responseCode": status, "responseHeaders": kept})
                    return
            step = "Fetch.continueResponse" if status or event.get("responseErrorReason") else "Fetch.continueRequest"
            await self._session.send(step, {"requestId": request_id})
        except Exception as error:  # noqa: BLE001 - the page may be gone
            logger.debug("response rewrite: %s", error)
            if worker or add:  # an ungated worker must not run, nor a document that could open windows
                await self._fail(request_id)

    async def _fulfill(self, request_id: str, status: int, headers: list[dict[str, str]],
                       change: Callable[[bytes], bytes] = lambda body: body) -> None:
        assert self._session is not None
        found = await self._session.send("Fetch.getResponseBody", {"requestId": request_id})
        body = base64.b64decode(found["body"]) if found.get("base64Encoded") else found["body"].encode()
        kept = [h for h in headers if h["name"].lower() not in ("content-length", "content-encoding")]
        await self._session.send("Fetch.fulfillRequest", {
            "requestId": request_id, "responseCode": status, "responseHeaders": kept,
            "body": base64.b64encode(change(body)).decode()})

    async def _fail(self, request_id: str) -> None:
        assert self._session is not None
        try:
            await self._session.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
        except Exception as error:  # noqa: BLE001 - already answered or gone
            logger.debug("could not stop a worker script: %s", error)
