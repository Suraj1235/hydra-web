"""The browser host: Chromium behind net/'s pinning proxy and request gate (§14.1, §16.2).

Why one browser per writing gate: net/'s redirect check is browser-wide and
cannot tell contexts apart, so one task's approved write must not share a
browser with another task. Pages with no gate are read-only and share one.
Profiles are one per (identity, site, gate): identities and sites never share a
cookie jar, and a second gate on a live profile starts from its session.

With ``person_browser`` set, person-session pages are tabs in the person's own
running browser instead (:mod:`.attached`).

Channels the gate cannot see are closed: QUIC, non-proxied WebRTC, service and
shared workers, WebSocketStream. Speculation rules are removed and web workers
ask the gate before each WebSocket send (:mod:`.rewrite`, :mod:`.scripts`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import (Browser, BrowserContext, Playwright, Request, Response,
                                  Route, WebSocketRoute, async_playwright)

from ..net import (CHROMIUM_ARGS, CONTEXT_OPTIONS, AddressGuard, AgentIdentity, AllowList, PinningProxy,
                    guard_context, launch_options)
from ..net.browser import guard_session
from ..ports import EgressRefused, OutgoingRequest, RequestGate
from ..safety import CommitGate, ToolPins
from ..schema import FormFactor, IdentityMode
from . import config
from .attached import SANDBOX_HEADERS, TAB_JS, TabSessions, debugging_endpoint, leave_dialog
from .network import RecordingGate
from .page import HydraPage
from .rewrite import ResponseRewriter
from .scripts import SHIM_JS, WS_GATE_URL

logger = logging.getLogger("hydra_aci.core.page")

_BASE_ARGS = (
    # WebMCP joins Playwright's own features: a later --enable-features replaces the earlier one.
    "--enable-features=CDPScreenshotNewSurface,SkipListAccountsWithoutGaiaCookies,WebMCP",
    "--disable-blink-features=WebSocketStream",  # its messages would bypass socket routing
    "--disable-shared-workers",  # nor can a shared worker's traffic be gated
)
_FULL_CHROMIUM_ARGS = ("--disable-crash-reporter", "--disable-crashpad-for-testing")

# The Playwright request whose gate decision is being made, so a hold names the page that caused it.
_REQUEST: ContextVar[Request | None] = ContextVar("hydra_page_request", default=None)


class _KeepPage:
    """A route as net/'s guard sees it: the same, except that holding a navigation
    answers 204, so the page and its filled form stay instead of an error page."""

    def __init__(self, route: Route) -> None:
        self._route = route
        self.request = route.request

    async def continue_(self, **kwargs: Any) -> None:
        await self._route.continue_(**kwargs)

    async def abort(self, error_code: str | None = None) -> None:
        if self.request.is_navigation_request():
            await self._route.fulfill(status=204, body=b"")
        else:
            await self._route.abort(error_code)


class _KeepPageSession:
    """net/'s browser-wide session, with a held document redirect aborted, not error-paged."""

    def __init__(self, session: Any) -> None:
        self._session = session
        self._documents: set[str] = set()

    def on(self, event: str, handler: Callable[[Any], Any]) -> None:
        if event != "Fetch.requestPaused":
            self._session.on(event, handler)
            return

        def seen(params: dict[str, Any]) -> None:
            if params.get("resourceType") == "Document":
                self._documents.add(params["requestId"])
            handler(params)

        self._session.on(event, seen)

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        params = dict(params or {})
        if method in ("Fetch.failRequest", "Fetch.continueRequest"):
            document = params.get("requestId") in self._documents
            self._documents.discard(str(params.get("requestId")))
            if document and method == "Fetch.failRequest":
                params["errorReason"] = "Aborted"
        return await self._session.send(method, params)


class _GuardedBrowser:
    def __init__(self, browser: Browser) -> None:
        self._browser = browser

    async def new_browser_cdp_session(self) -> _KeepPageSession:
        return _KeepPageSession(await self._browser.new_browser_cdp_session())


class _GuardedContext:
    """What :func:`~hydra_aci.core.net.guard_context` is given."""

    def __init__(self, context: BrowserContext, browser: _GuardedBrowser) -> None:
        self._context = context
        self.browser = browser

    async def route(self, url: str, handler: Callable[[Any], Any]) -> None:
        async def attributed(route: Route) -> None:
            token = _REQUEST.set(route.request)
            try:
                await handler(_KeepPage(route))
            finally:
                _REQUEST.reset(token)

        await self._context.route(url, attributed)


@dataclass
class _Engine:
    """One browser process and the gate its writes belong to."""

    browser: Browser
    guarded: _GuardedBrowser
    gate: RequestGate | None
    rewriter: ResponseRewriter


@dataclass
class _Profile:
    engine_key: tuple[bool, int]
    identity: IdentityMode
    site: str
    context: Any  # a BrowserContext; for a tab in the person's own browser, the tab (same routing calls)
    state_path: Path | None
    pins: ToolPins = field(default_factory=ToolPins)  # one task's sightings of page tools
    gate: RecordingGate | None = None
    pages: list[HydraPage] = field(default_factory=list)


async def _silence(page: Any) -> None:
    """Nothing more leaves a page being closed, not even from its unload handlers.

    A ``pagehide`` beacon can otherwise race past request interception as the page goes.
    """

    with contextlib.suppress(Exception):
        async with asyncio.timeout(config.CLOSE_TIMEOUT_S):
            session = await page.context.new_cdp_session(page)
            await session.send("Network.enable", {})
            await session.send("Network.setBlockedURLs", {"urls": ["*"]})


class ChromiumHost:
    """:class:`hydra_aci.core.ports.BrowserHost` on Playwright Chromium.

    ``allow`` names the private hosts the person opened (``host``, ``host:port``
    or CIDR); every other private address is refused by the pinning proxy.
    ``proxy`` replaces that proxy (a :class:`PinningProxy` the caller runs, or a
    URL). ``signer`` signs the agent identity's requests (§16.2).
    ``upload_roots`` limits which files an upload may take. ``form_factor`` is the
    size of the person's own screen, which pages open at unless asked otherwise.
    """

    def __init__(self, *, allow: AllowList | Iterable[str] = (), proxy: PinningProxy | str | None = None,
                 signer: AgentIdentity | None = None, profile_dir: Path | None = None,
                 downloads_dir: Path | None = None, upload_roots: Sequence[Path] | None = None,
                 extra_args: Sequence[str] = (), channel: str | None = None,
                 ignore_https_errors: bool = False, form_factor: FormFactor = FormFactor.WIDE,
                 person_browser: str | None = None) -> None:
        if isinstance(allow, str):
            raise TypeError("allow is a list of hosts, not one string")
        self.allow = allow if isinstance(allow, AllowList) else AllowList.of(*allow)
        self.signer = signer
        self.profile_dir = profile_dir
        self.upload_roots = None if upload_roots is None else tuple(Path(p).resolve() for p in upload_roots)
        self.channel = channel
        self.ignore_https_errors = ignore_https_errors
        self.form_factor = form_factor
        #: the debugging address of the person's running Chrome or Edge; only the person sets it
        self.person_browser = None if person_browser is None else debugging_endpoint(person_browser)
        self._theirs: Browser | None = None
        self._tabs: list[HydraPage] = []
        self.marker = f"--hydra-host={uuid.uuid4().hex}"  # finds this host's processes at shutdown
        full = _FULL_CHROMIUM_ARGS if channel == "chromium" else ()
        self.args = list(dict.fromkeys([*CHROMIUM_ARGS, *_BASE_ARGS, *full, *extra_args, self.marker]))
        self._given_proxy = proxy
        self._own_proxy: PinningProxy | None = None
        self._downloads = downloads_dir
        self._scratch: Path | None = None
        self._playwright: Playwright | None = None
        self._engines: dict[tuple[bool, int], _Engine] = {}
        self._profiles: dict[tuple[IdentityMode, str, bool, int], _Profile] = {}
        self._lock = asyncio.Lock()
        #: origin -> cookies of checks the person or a visitor's browser passed there; a page gets them first
        self.checks: Mapping[str, Mapping[str, str]] = {}
        #: the person's sign-ins (``access.SignIns``); a person-session page gets its own origin's cookie
        self.signins: Any = None

    def signed_in(self, url: str) -> bool:
        """The person holds a session for ``url``'s origin."""

        return self.signins is not None and self.signins.handle_at(url) is not None

    async def __aenter__(self) -> ChromiumHost:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def proxy(self) -> PinningProxy | None:
        """The pinning proxy in use, whose ``refusals`` say what was blocked."""

        return self._given_proxy if isinstance(self._given_proxy, PinningProxy) else self._own_proxy

    @property
    def downloads_dir(self) -> Path:
        if self._downloads is None:
            if self._scratch is None:
                self._scratch = Path(tempfile.mkdtemp(prefix="hydra-page-"))
            return self._scratch
        return self._downloads

    # -- browsers and profiles -------------------------------------------------------

    async def _proxy_url(self) -> str:
        if isinstance(self._given_proxy, str):
            return self._given_proxy
        if self._given_proxy is not None:
            return self._given_proxy.url
        if self._own_proxy is None:
            proxy = PinningProxy(AddressGuard(self.allow))
            await proxy.start()
            self._own_proxy = proxy
        return self._own_proxy.url

    async def _engine(self, key: tuple[bool, int], gate: RequestGate | None) -> _Engine:
        engine = self._engines.get(key)
        if engine is not None and engine.browser.is_connected():
            return engine
        self._forget_engine(key)
        options = {**launch_options(await self._proxy_url()), "args": self.args}
        for attempt in range(1, config.LAUNCH_ATTEMPTS + 1):
            try:
                if self._playwright is None:
                    self._playwright = await async_playwright().start()
                browser = await self._playwright.chromium.launch(headless=key[0], channel=self.channel, **options)
                break
            except Exception:
                if attempt == config.LAUNCH_ATTEMPTS:
                    raise
                await asyncio.sleep(0.5 * attempt)
        rewriter = ResponseRewriter()
        await rewriter.install(browser)
        engine = _Engine(browser, _GuardedBrowser(browser), gate, rewriter)
        self._engines[key] = engine
        return engine

    def _forget_engine(self, key: tuple[bool, int]) -> None:
        """A browser that went away takes its contexts with it."""

        self._engines.pop(key, None)
        for profile_key, profile in list(self._profiles.items()):
            if profile.engine_key == key:
                for page in profile.pages:
                    page.closed = True
                del self._profiles[profile_key]

    def _state_path(self, identity: IdentityMode, site: str) -> Path | None:
        if self.profile_dir is None:
            return None
        slug = re.sub(r"[^A-Za-z0-9._-]", "_", site)[:60] or "any"
        digest = hashlib.sha256(site.encode()).hexdigest()[:12]
        return self.profile_dir / identity.value / f"{slug}-{digest}.json"

    async def _storage_state(self, identity: IdentityMode, site: str) -> Any:
        for profile in self._profiles.values():
            if (profile.identity, profile.site) == (identity, site):  # continue the live session
                return await asyncio.wait_for(profile.context.storage_state(), config.CLOSE_TIMEOUT_S)
        path = self._state_path(identity, site)
        return path if path is not None and path.is_file() else None

    async def _profile(self, identity: IdentityMode, site: str, headless: bool, gate: RequestGate | None) -> _Profile:
        engine_key = (headless, id(gate) if gate is not None else 0)
        key = (identity, site, *engine_key)
        profile = self._profiles.get(key)
        engine = await self._engine(engine_key, gate)
        if profile is not None and self._profiles.get(key) is profile:
            return profile
        state = await self._storage_state(identity, site)
        context = await engine.browser.new_context(
            **CONTEXT_OPTIONS, accept_downloads=True, ignore_https_errors=self.ignore_https_errors,
            storage_state=state)
        owner = _Profile(engine_key, identity, site, context, self._state_path(identity, site))

        def held(request: OutgoingRequest, reason: str) -> None:
            self._held(owner, request, reason)

        profile = owner
        profile.gate = RecordingGate(gate if gate is not None else CommitGate(), held)
        await context.add_init_script(SHIM_JS)
        await guard_context(_GuardedContext(context, engine.guarded), profile.gate, signer=self.signer,
                            identity=identity)
        await self._route_sockets(profile)
        self._listen(profile)
        self._profiles[key] = profile
        return profile

    # -- WebSockets: page sockets are routed, worker sockets ask first ---------------------

    async def _route_sockets(self, profile: _Profile) -> None:
        def websocket(ws: WebSocketRoute) -> None:
            self._websocket(profile, ws)

        async def ask(route: Route) -> None:
            await self._worker_socket(profile, route)

        # Registered after the guard, so it answers first and nothing is ever sent to this name.
        await profile.context.route(WS_GATE_URL + "**", ask)
        await profile.context.route_web_socket("**/*", websocket)

    def _socket_allowed(self, profile: _Profile, url: str, message: str | bytes) -> bool:
        data = message.encode() if isinstance(message, str) else message
        assert profile.gate is not None
        allow = profile.gate.check(OutgoingRequest(method="WS", url=url, body=data, resource_type="websocket")).allow
        page = self._acting_page(profile)
        if page is not None:
            page.capture.websocket_frame(url, data, sent=True, held=not allow)
        return allow

    def _websocket(self, profile: _Profile, ws: WebSocketRoute) -> None:
        server = ws.connect_to_server()

        def from_page(message: str | bytes) -> None:
            if self._socket_allowed(profile, ws.url, message):
                server.send(message)

        def from_server(message: str | bytes) -> None:
            page = self._acting_page(profile)
            if page is not None:
                page.capture.websocket_frame(ws.url, message, sent=False)
            ws.send(message)

        ws.on_message(from_page)
        server.on_message(from_server)

    async def _worker_socket(self, profile: _Profile, route: Route) -> None:
        request = route.request
        headers = {"access-control-allow-origin": "*", "access-control-allow-headers": "*"}
        url = parse_qs(urlsplit(request.url).query).get("u", [""])[0]
        if request.method == "OPTIONS":
            await route.fulfill(status=204, headers=headers)
            return
        allowed = (request.method == "POST" and url.startswith(("ws://", "wss://"))
                   and self._socket_allowed(profile, url, request.post_data_buffer or b""))
        await route.fulfill(status=200 if allowed else 403, headers=headers, body=b"")

    # -- events -------------------------------------------------------------------------

    @staticmethod
    def _owner(profile: _Profile, request: Request | None) -> HydraPage | None:
        if request is None:
            return None
        try:
            page = request.frame.page
        except Exception:  # noqa: BLE001 - a popup's first navigation has no frame yet
            return None
        return next((p for p in profile.pages if p.owns(page)), None)

    @staticmethod
    def _acting_page(profile: _Profile) -> HydraPage | None:
        """For traffic no page claims: the one that acted last."""

        return max(profile.pages, key=lambda p: p.acted_at, default=None)

    def _held(self, profile: _Profile, request: OutgoingRequest, reason: str) -> None:
        playwright_request = _REQUEST.get()
        owner = self._owner(profile, playwright_request)
        listed = owner or self._acting_page(profile)
        for page in [owner] if owner is not None else profile.pages:
            page.capture.hold(request, reason, playwright_request if owner is not None else None,
                              listed=page is listed)

    def _listen(self, profile: _Profile) -> None:
        def event(handler: str) -> Callable[[Request], None]:
            def on_event(request: Request) -> None:
                owner = self._owner(profile, request) or self._acting_page(profile)
                if owner is not None and not request.url.startswith(WS_GATE_URL):
                    getattr(owner.capture, handler)(request)

            return on_event

        def responded(response: Response) -> None:
            request = response.request
            owner = self._owner(profile, request) or self._acting_page(profile)
            if owner is None or request.url.startswith(WS_GATE_URL):
                return
            main = False
            with contextlib.suppress(Exception):
                main = request.is_navigation_request() and request.frame is owner.pw.main_frame
            owner.capture.on_response(response, main_document=main)

        profile.context.on("request", event("on_request"))
        profile.context.on("requestfinished", event("on_finished"))
        profile.context.on("requestfailed", event("on_failed"))
        profile.context.on("response", responded)

    # -- port ------------------------------------------------------------------------

    async def open_page(self, *, identity: IdentityMode, site: str | None = None, gate: RequestGate | None = None,
                        form_factor: FormFactor | None = None, headless: bool = True) -> HydraPage:
        """A page in the profile for this identity and site; profiles never mix.

        Without a ``gate`` the page is read-only: an empty
        :class:`~hydra_aci.core.safety.CommitGate` holds every write and action link.
        """

        form_factor = form_factor or self.form_factor
        if identity is IdentityMode.PERSON_SESSION and self.person_browser is not None:
            return await self._open_tab(site or "", gate, form_factor)
        async with self._lock:
            profile = await self._profile(identity, site or "", headless, gate)
            pw_page = await profile.context.new_page()
            width, height = config.VIEWPORTS[form_factor]
            await pw_page.set_viewport_size({"width": width, "height": height})
            private = tuple(p.resolve() for p in (self.profile_dir,) if p is not None)
            assert profile.gate is not None
            page = HydraPage(self, pw_page, identity=identity, gate=gate, guard=profile.gate, form_factor=form_factor,
                             downloads_dir=self.downloads_dir, pins=profile.pins,
                             upload_roots=self.upload_roots, private_roots=private)
            profile.pages.append(page)
        try:
            await page.setup()
        except Exception:
            await page.close()
            raise
        return page

    async def _their_browser(self) -> Browser:
        if self._theirs is None or not self._theirs.is_connected():
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            assert self.person_browser is not None
            try:  # no_defaults: their downloads, focus and colour settings are left alone
                self._theirs = await self._playwright.chromium.connect_over_cdp(self.person_browser, no_defaults=True)
            except Exception as error:
                raise ConnectionError(
                    f"no browser answered at {self.person_browser}. Start Chrome or Edge with "
                    "--remote-debugging-port=9222 and its own --user-data-dir, then try again.") from error
            self._theirs.contexts[0].on("dialog", leave_dialog)
        return self._theirs

    async def _open_tab(self, site: str, gate: RequestGate | None, form_factor: FormFactor) -> HydraPage:
        """A new tab of Hydra's own in the person's browser, behind the same gate (:mod:`.attached`).

        Nothing of this profile is saved, and nothing is put into it: no kept cookies, no viewport.
        """

        addresses = AddressGuard(self.allow)

        async def reachable(url: str) -> bool:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https", "ws", "wss"):
                return True
            try:
                await addresses.addresses(parts.hostname or "", parts.port
                                          or (443 if parts.scheme in ("https", "wss") else 80))
            except EgressRefused:
                return False
            return True

        async with self._lock:
            context = (await self._their_browser()).contexts[0]
            tab = await context.new_page()
        try:
            owner = _Profile((False, -1), IdentityMode.PERSON_SESSION, site, tab, None)

            def held(request: OutgoingRequest, reason: str) -> None:
                self._held(owner, request, reason)

            owner.gate = RecordingGate(gate if gate is not None else CommitGate(), held)
            await tab.add_init_script(TAB_JS + SHIM_JS)
            sessions = TabSessions(context, tab)
            guard = await guard_context(_GuardedContext(tab, _GuardedBrowser(sessions)),  # type: ignore[arg-type]
                                        owner.gate, identity=IdentityMode.PERSON_SESSION, reachable=reachable,
                                        before_route=True)
            await ResponseRewriter(SANDBOX_HEADERS).install(sessions)  # type: ignore[arg-type]
            network = await context.new_cdp_session(tab)
            await network.send("Network.enable", {})
            await network.send("Network.setBypassServiceWorker", {"bypass": True})
            await self._route_sockets(owner)
            self._listen(owner)

            async def frames(session: Any) -> None:  # an out-of-process frame redirects on its own target
                if session is not page.frames.main:
                    await guard_session(session, guard)

            page = HydraPage(self, tab, identity=IdentityMode.PERSON_SESSION, gate=gate, guard=owner.gate,
                             form_factor=form_factor, downloads_dir=self.downloads_dir, pins=owner.pins,
                             upload_roots=self.upload_roots,
                             private_roots=tuple(p.resolve() for p in (self.profile_dir,) if p is not None))
            page.theirs, page.on_frame_session = True, frames
            owner.pages.append(page)
            self._tabs.append(page)
            await page.setup()
        except Exception:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(tab.close(), config.CLOSE_TIMEOUT_S)
            raise
        return page

    async def _close_tab(self, page: HydraPage) -> None:
        """Close Hydra's tab only; leaving the document first keeps its last requests under the gate."""

        self._tabs.remove(page)
        for tab in (page.pw, *page._openers, *page.popups):
            await _silence(tab)
            with contextlib.suppress(Exception):
                await tab.goto("about:blank", timeout=config.CLOSE_TIMEOUT_S * 1000)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(tab.close(), config.CLOSE_TIMEOUT_S)

    async def release(self, page: HydraPage) -> None:
        """Close one page (and its popups); an emptied profile is saved and closed."""

        if page in self._tabs:
            await self._close_tab(page)
            return
        for pw_page in [page.pw, *page.popups, *page._openers]:
            await _silence(pw_page)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pw_page.close(), config.CLOSE_TIMEOUT_S)
        async with self._lock:
            for key, profile in list(self._profiles.items()):
                if page in profile.pages:
                    profile.pages.remove(page)
                    if not profile.pages:
                        await self._close_profile(key)

    async def _close_profile(self, key: tuple[IdentityMode, str, bool, int]) -> None:
        profile = self._profiles.pop(key, None)
        if profile is None:
            return
        if profile.state_path is not None:
            try:
                profile.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                state = await asyncio.wait_for(profile.context.storage_state(), config.CLOSE_TIMEOUT_S)
                _write_private(profile.state_path, state)
            except Exception:  # noqa: BLE001 - losing a session is recoverable; hanging on close is not
                logger.warning("could not save the profile for %s", profile.site or "any site")
        with contextlib.suppress(Exception):
            await asyncio.wait_for(profile.context.close(), config.CLOSE_TIMEOUT_S)
        # A browser lives as long as it has profiles.
        if not any(p.engine_key == profile.engine_key for p in self._profiles.values()):
            engine = self._engines.pop(profile.engine_key, None)
            if engine is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(engine.browser.close(), config.CLOSE_TIMEOUT_S)

    async def close(self) -> None:
        for page in list(self._tabs):
            page.closed = True
            await self._close_tab(page)
        async with self._lock:
            if self._theirs is not None:  # disconnects; their browser keeps running
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._theirs.close(), config.CLOSE_TIMEOUT_S)
                self._theirs = None
            for key in list(self._profiles):
                for page in list(self._profiles[key].pages):
                    page.closed = True
                await self._close_profile(key)
            for engine in list(self._engines.values()):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(engine.browser.close(), config.CLOSE_TIMEOUT_S)
            self._engines.clear()
            if self._playwright is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._playwright.stop(), config.CLOSE_TIMEOUT_S)
                self._playwright = None
            if self._own_proxy is not None:
                await self._own_proxy.close()
                self._own_proxy = None
        stop = signal.SIGTERM  # Windows has no SIGKILL; there this ends a process outright
        if sys.platform != "win32":
            stop = signal.SIGKILL
        for pid in await asyncio.to_thread(self.processes):  # anything that ignored the close
            logger.warning("killing leftover browser process %d", pid)
            with contextlib.suppress(OSError):
                os.kill(pid, stop)
        if self._scratch is not None:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None

    def processes(self) -> list[int]:
        """Live processes carrying this host's marker."""

        if sys.platform != "linux":
            return _listed_processes(self.marker)
        found: list[int] = []
        proc = Path("/proc")
        if not proc.is_dir():
            return found
        marker = self.marker.encode()
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                command = (entry / "cmdline").read_bytes()
                status = (entry / "stat").read_text()
            except OSError:
                continue
            if marker in command and status.rsplit(")", 1)[-1].split()[0] != "Z":
                found.append(int(entry.name))
        return found


def _listed_processes(marker: str) -> list[int]:
    """The same without /proc (macOS, Windows), from the system's process list."""

    if sys.platform == "win32":  # $PID is the asking shell, whose own command line holds the marker
        query = ("Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and "
                 f"$_.CommandLine -like '*{marker}*' }} | ForEach-Object ProcessId")
        command = ["powershell", "-NoProfile", "-NonInteractive", "-Command", query]
    else:
        command = ["ps", "-axww", "-o", "pid=,stat=,command="]
    try:
        listing = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                 timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("cannot list browser processes: %s", type(error).__name__)
        return []
    if sys.platform == "win32":
        return [int(line) for line in listing.split() if line.isdigit()]
    rows = (line.split(None, 2) for line in listing.splitlines())
    return [int(row[0]) for row in rows if len(row) == 3 and marker in row[2] and not row[1].startswith("Z")]


def _write_private(path: Path, state: Any) -> None:
    """Session state holds cookies: owner-only, replaced atomically."""

    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(state, handle)
    os.replace(temporary, path)
