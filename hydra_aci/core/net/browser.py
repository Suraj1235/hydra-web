"""How Hydra starts Chromium, and how the commit gate sees every request it makes.

Launch (:func:`launch_options`): ``<-loopback>`` removes Chromium's implicit
bypass, so ``localhost``, ``127.0.0.1`` and link-local requests also reach the
pinning proxy. The resolver rule makes Chromium resolve no names itself, which
closes side paths around the proxy (and with them DNS rebinding); QUIC and
non-proxied WebRTC would use UDP, which the proxy does not see; service workers
could answer or send requests outside interception.

Gate (:func:`guard_context`): Playwright's ``route`` sees every first request
(frames, workers, popups) but never a redirect hop, so a 307 could re-send an
approved POST to another origin or path unchecked. A browser-wide CDP ``Fetch``
session checks every request the route did not. Agent-identity contexts can also
sign their requests (§16.2); redirect hops go out unsigned, so no signature is
ever carried to another origin.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..ports import OutgoingRequest, RequestGate
from ..safety.effects import get_action
from ..safety.urls import UnsafeUrl, parse_url
from ..schema import IdentityMode
from .identity import AgentIdentity

__all__ = ["CHROMIUM_ARGS", "CONTEXT_OPTIONS", "guard_context", "guard_session", "launch_options"]

logger = logging.getLogger(__name__)
_SIGNATURE_HEADERS = ("signature", "signature-input", "signature-agent")
_SAFE = ("GET", "HEAD", "OPTIONS")

CHROMIUM_ARGS: tuple[str, ...] = (
    "--disable-quic",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
    "--dns-prefetch-disable",
    "--no-pings",
)
CONTEXT_OPTIONS: dict[str, Any] = {"service_workers": "block"}


def launch_options(proxy_url: str, *, args: tuple[str, ...] = ()) -> dict[str, Any]:
    """Keyword arguments for ``chromium.launch`` (or a persistent context).

    No user-agent or fingerprint option is set: Chromium says what it is.
    """

    return {"proxy": {"server": proxy_url, "bypass": "<-loopback>"}, "args": [*CHROMIUM_ARGS, *args]}


def _origin(url: str) -> str:
    try:
        return parse_url(url, schemes=("http", "https", "ws", "wss")).origin
    except UnsafeUrl:
        return url


class _Watcher:
    """One browser-wide CDP session that sees every request, redirect hops included.

    Browser-wide because a popup's hops can happen before a page session could
    attach. A request Playwright's route already checked passes. A same-origin
    redirect of an approved write (not into an action URL) passes. Anything else,
    such as a cross-origin redirect (Chromium reports it as a new request, with no
    redirect id), must pass a gate; no gate allows an unapproved change.
    """

    def __init__(self, session: Any, *, before_route: bool = False) -> None:
        # One tab's session is asked before Playwright's route, and alone sees what a page sends as it unloads:
        # it checks every request, and the route checks only what never reached it.
        self.before_route = before_route
        self.session = session
        self.guards: list[_Guard] = []
        self._urls: dict[str, str] = {}  # CDP request id -> url

    async def paused(self, event: dict[str, Any]) -> None:
        request_id, request = event["requestId"], event["request"]
        url, method = request["url"] + request.get("urlFragment", ""), request["method"]
        redirected = event.get("redirectedRequestId")
        source = self._urls.pop(redirected, None) if redirected else None
        if len(self._urls) > 10_000:
            self._urls.clear()
        self._urls[request_id] = url
        allow = (not redirected and self._checked_by_route(method, url)
                 or self._follows_approval(source, url, method) or self._gate_allows(url, method, request, event))
        allow = allow and await self._reachable(url)
        if allow and self.before_route and not redirected:
            for guard in self.guards:
                guard.checked[(method, url)] += 1
                if method not in _SAFE:
                    guard.approved[url] = method
        keep = [{"name": k, "value": v} for k, v in request.get("headers", {}).items()
                if k.lower() not in _SIGNATURE_HEADERS]
        stale = redirected and len(keep) != len(request.get("headers", {}))
        try:
            if allow:
                params = {"requestId": request_id, **({"headers": keep} if stale else {})}
                await self.session.send("Fetch.continueRequest", params)
            else:
                await self.session.send("Fetch.failRequest", {"requestId": request_id,
                                                              "errorReason": "BlockedByClient"})
        except Exception as error:  # noqa: BLE001 - the page may close meanwhile
            logger.debug("request check: %s", error)

    async def _reachable(self, url: str) -> bool:
        for guard in self.guards:
            if guard.reachable is not None and not await guard.reachable(url):
                return False
        return True

    def _checked_by_route(self, method: str, url: str) -> bool:
        for guard in self.guards:
            if guard.routed[(method, url)] > 0:
                guard.routed[(method, url)] -= 1
                return True
        return False

    def _follows_approval(self, source: str | None, url: str, method: str) -> bool:
        if not source or get_action(url) is not None or _origin(source) != _origin(url):
            return False
        for guard in self.guards:
            if guard.approved.get(source) == method:
                guard.approved[url] = method
                return True
        return False

    def _gate_allows(self, url: str, method: str, request: dict[str, Any], event: dict[str, Any]) -> bool:
        body = request.get("postData")
        if request.get("hasPostData") and body is None:
            return False  # a body too large to read cannot be checked
        outgoing = OutgoingRequest(method, url, request.get("headers", {}), body.encode() if body else None,
                                   str(event.get("resourceType", "")).lower())
        return any(guard.gate.check(outgoing).allow for guard in self.guards)


@dataclass
class _Guard:
    gate: RequestGate
    routed: Counter[tuple[str, str]] = field(default_factory=Counter)
    checked: Counter[tuple[str, str]] = field(default_factory=Counter)  # by a session asked before the route
    approved: dict[str, str] = field(default_factory=dict)  # url of an allowed write -> its method
    reachable: Callable[[str], Awaitable[bool]] | None = None  # only for a browser with no pinning proxy


_WATCHED: weakref.WeakKeyDictionary[Any, _Watcher] = weakref.WeakKeyDictionary()


async def _watch(browser: Any, *, before_route: bool = False) -> _Watcher:
    watcher = _WATCHED.get(browser)
    if watcher is None:
        session = await browser.new_browser_cdp_session()
        watcher = _WATCHED[browser] = _Watcher(session, before_route=before_route)
        await _enable(watcher)
    return watcher


async def _enable(watcher: _Watcher) -> None:
    watcher.session.on("Fetch.requestPaused", lambda event: asyncio.ensure_future(watcher.paused(event)))
    await watcher.session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})


async def guard_session(session: Any, guard: _Guard) -> None:
    """Check another target (an out-of-process frame) under an existing guard."""

    watcher = _Watcher(session, before_route=True)
    watcher.guards.append(guard)
    await _enable(watcher)


async def guard_context(context: Any, gate: RequestGate, *, signer: AgentIdentity | None = None,
                        identity: IdentityMode = IdentityMode.PERSON_SESSION,
                        reachable: Callable[[str], Awaitable[bool]] | None = None,
                        before_route: bool = False) -> _Guard:
    """Check every request of a Playwright browser context against ``gate``.

    Requests are signed only with a ``signer`` and ``identity`` AGENT.
    Call before the first page opens. A held request fails with
    ``net::ERR_BLOCKED_BY_CLIENT``. One browser should run one task's writes at a
    time (redirect hops are not tied to a context). WebSocket messages are not
    requests: route them separately and check them with method ``WS``.
    """

    guard = _Guard(gate, reachable=reachable)
    (await _watch(context.browser, before_route=before_route)).guards.append(guard)

    async def first_hop(route: Any) -> None:
        request = route.request
        if guard.checked[(request.method, request.url)] > 0:
            guard.checked[(request.method, request.url)] -= 1
            await route.continue_()
            return
        outgoing = OutgoingRequest(request.method, request.url, await request.all_headers(),
                                   request.post_data_buffer, request.resource_type)
        if gate.check(outgoing).allow and (reachable is None or await reachable(request.url)):
            if request.method not in _SAFE:
                guard.approved[request.url] = request.method
            guard.routed[(request.method, request.url)] += 1  # before continue: CDP sees it next
            signed = signer.headers_for(identity, request.method, request.url) if signer else {}
            if signed:
                kept = {k: v for k, v in outgoing.headers.items()
                        if not k.startswith(":") and k.lower() not in _SIGNATURE_HEADERS}
                await route.continue_(headers={**kept, **signed})
            else:
                await route.continue_()
        else:
            await route.abort("blockedbyclient")

    await context.route("**/*", first_hop)
    return guard
