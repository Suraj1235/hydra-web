"""L4 discovery: everything a site declares, compiled into commands, within 18 seconds (§12.1, §15.1.3).

Why this shape: yield-ordered probes in four phases at a concurrency of three.
At one request a second per host the number and order of requests is the time,
so the page is read first and what it links takes the next slots, then llms.txt
and robots, then well-known files. Common paths are guessed last (in the order
the first Hydra measured), stopping as soon as a specification compiles, and no
URL is read twice. A refusing or rate-limiting site is not probed further. Everything found is data:
interfaces on another site's domain are not connected (a registry namespace the
site owns is the one proof that passes), MCP tools stay unusable until the
person admits them, and results go into the site profile so the next visit does
not probe again for seven days.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from urllib.parse import urlencode, urljoin, urlsplit

from ..net.robots import RobotsRules
from ..ports import (Clock, CommandStore, DiscoveryResult, Egress, Event, EventSink, EventType, FetchResponse,
                     MappingStore, Page, ProfileStore, RateLimiter, RequestGate, Retriever, ServerStore,
                     SideEffectClassifier)
from ..schema import (Capability, HttpBinding, IdentityMode, InterfaceRecord, Rung, SiteProfile, Source, WallKind, WallRecord,
                      WebMcpBinding, constants, origin_of, site_key)
from . import catalogs
from .commerce import a2a_drafts, ucp_drafts
from .effects import default_classifier
from .graphql import graphql_drafts, introspect
from .mcp_servers import mcp_drafts
from .names import NameMapper
from .net import Probe, Prober, secure_endpoint
from .openapi import openapi_drafts, parse_document
from .page_tools import page_tool_drafts
from .pages import compile_pages, compile_record_forms
from .profile import build_profile
from .read import visible_text
from .records import Draft, build_capabilities
from .register import register
from .walls import detect_wall, shell_reason

logger = logging.getLogger("hydra_aci.core.resolve")

_PUBLISHED_APIS = (Source.OPENAPI, Source.GRAPHQL, Source.MCP, Source.UCP)
# The first Hydra's yield order (position is priority under a time budget): WordPress
# indexes answered most often on real sites, then registered and canonical names, then
# common conventions and framework defaults.
GUESSES: tuple[tuple[str, str], ...] = (
    ("wp", "/wp-json/"),
    ("spec", "/.well-known/openapi.json"),
    ("spec", "/openapi.json"),
    ("graphql", "/graphql"),
    ("sitemap", "/sitemap.xml"),
    ("spec", "/swagger.json"),
    ("spec", "/openapi.yaml"),
    ("spec", "/v3/api-docs"),
    ("feed", "/feed"),
    ("spec", "/.well-known/openapi.yaml"),
    ("spec", "/.well-known/swagger.json"),
    ("spec", "/api/openapi.json"),
    ("spec", "/v2/api-docs"),
    ("spec", "/api-docs"),
    ("graphql", "/api/graphql"),
    ("spec", "/api/openapi.yaml"),
    ("spec", "/api/v3/openapi.json"),
    ("spec", "/api/v1/openapi.json"),
    ("spec", "/api/v2/openapi.json"),
    ("spec", "/swagger/v1/swagger.json"),
    ("spec", "/openapi"),
    ("spec", "/api/swagger.json"),
)
_LIKELY_GUESSES = 4  # guessed before a site's own pages are compiled
#: What a start page says when the file is worth asking for before its own pages are read (by file name
#: or guess kind); a name not listed is always asked for.
_HINTS: dict[str, re.Pattern[str]] = {
    "ucp": re.compile(r"\bucp\b|checkout|add to (?:cart|basket|bag)|/cart\b"),
    "agent-card.json": re.compile(r"\ba2a\b|agent[- ]card|\bai agents?\b"),
    "mcp.json": re.compile(r"\bmcp\b|model context protocol"),
    "wp": re.compile(r"wp-content|wp-includes|wp-json|wordpress"),
    "spec": re.compile(r"openapi|swagger|\bapi\b"),
    "graphql": re.compile(r"graphql"),
}
_SLOT_S = 1.0 / constants.AGENT_REQUESTS_PER_S  # one anonymous request per host in this time (SAF-20)
_BLOCKING = (WallKind.RATE_LIMIT, WallKind.INTERACTIVE_CHECK, WallKind.REFUSAL)
_ANCHOR = re.compile(r"<a\s[^>]*?href=", re.IGNORECASE)
_BROWSABLE_LINKS = 20
_SPEC_TYPES = ("application/openapi+json", "application/openapi+yaml", "application/vnd.oai.openapi",
               "application/vnd.oai.openapi+json", "application/openapi")


def _withheld(draft: Draft) -> bool:
    """A tool whose description tries to instruct: admission will not offer it."""

    return "flagged-description" in draft.tags


class DiscoveryStore(CommandStore, ProfileStore, MappingStore, ServerStore, Protocol):
    """The parts of the store discovery reads and writes."""


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return asyncio.get_running_loop().time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def _walled_out(profile: SiteProfile, now: datetime) -> bool:
    """The last visit found nothing behind a wall: look again after an hour, not after a week."""

    return not profile.interfaces and any(w.kind in _BLOCKING for w in profile.walls[-3:]) \
        and (now - profile.last_explored).total_seconds() >= constants.RATE_SILENT_WAIT_UNATTENDED_S


@dataclass
class _Found:
    """URLs the site announced, waiting to be read."""

    catalogs: list[str] = field(default_factory=list)
    apis: list[str] = field(default_factory=list)  # catalog items with no specification
    llms: list[str] = field(default_factory=list)
    initializers: list[str] = field(default_factory=list)
    specs: list[str] = field(default_factory=list)
    mcp: list[str] = field(default_factory=list)
    graphql: list[str] = field(default_factory=list)
    feeds: list[str] = field(default_factory=list)
    sitemaps: list[str] = field(default_factory=list)


@dataclass
class _Run:
    site: str
    origin: str
    url: str
    prober: Prober
    at: datetime
    found: _Found = field(default_factory=_Found)
    drafts: list[Draft] = field(default_factory=list)
    interfaces: list[InterfaceRecord] = field(default_factory=list)
    walls: list[WallRecord] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    taken: set[str] = field(default_factory=set)
    specs_compiled: int = 0
    graphql_compiled: bool = False
    blocked: bool = False
    root: tuple[str, str] | None = None  # (final url, html) of a server-rendered start page
    web: bool = False  # the start address answered with a web page
    anchors: int = 0  # links a person could follow from it
    robots: RobotsRules = field(default_factory=lambda: RobotsRules(disallow_all=True))  # until robots.txt is read

    @property
    def answered(self) -> bool:
        """A published description compiled: guessing more paths only costs the site requests."""

        return bool(self.specs_compiled or self.graphql_compiled)

    @property
    def published(self) -> bool:
        """A published interface (specification, MCP, UCP) already yields commands."""

        return self.answered or any(i.source in _PUBLISHED_APIS and i.detail.get("operations") for i in self.interfaces)

    def claim(self, kind: str, url: str) -> bool:
        """True the first time ``url`` is read for ``kind``."""

        key = f"{kind} {url.split('#', 1)[0]}"
        if key in self.taken:
            return False
        self.taken.add(key)
        return True

    def same_site(self, url: str) -> bool:
        try:
            return site_key(url) == self.site
        except ValueError:
            return False

    def add(self, source: Source, location: str, drafts: list[Draft], **detail: Any) -> None:
        self.drafts.extend(drafts)
        self.interfaces.append(InterfaceRecord(rung=Rung.L4, source=source, location=location[:2000],
                                               found_at=self.at, detail={"operations": len(drafts), **detail}))


def _endpoint_path(path: str) -> bool:
    """A link that names an MCP endpoint (``/mcp``, ``/api/mcp``), not a page about MCP deeper down."""

    segments = [s for s in path.split("/") if s]
    return bool(segments) and segments[-1] == "mcp" and len(segments) <= 2


def _gone_from(capability: Capability, page_url: str) -> bool:
    """A page tool this very page registered before and no longer does (and nothing else can run it)."""

    return (isinstance(capability.binding, WebMcpBinding) and not capability.alternate_bindings
            and not capability.layouts
            and (capability.provenance.interface or "").split("#", 1)[0] == page_url)


def _url_shape(url: str) -> str:
    """``/docs/{page}`` and ``/docs/{slug}`` read the same pages."""

    return re.sub(r"\{[^{}]*\}", "{}", urlsplit(url).path.rstrip("/"))


class DiscoveryService:
    """Implements :class:`~hydra_aci.core.ports.Discovery` over :class:`Egress` only."""

    def __init__(self, egress: Egress, *, store: DiscoveryStore | None = None,
                 classifier: SideEffectClassifier | None = None, retriever: Retriever | None = None,
                 limiter: RateLimiter | None = None, clock: Clock | None = None, events: EventSink | None = None,
                 mcp: bool = True, gate: RequestGate | None = None, registries: Sequence[str] = (),
                 sessions: Callable[[str], str | None] | None = None,
                 pages: bool = False) -> None:
        self.egress = egress
        self.pages = pages  # also compile commands from server-rendered pages when nothing is published
        classifier = classifier if classifier is not None else default_classifier()
        self.gate = gate  # the egress's commit gate, so MCP listings (POSTs) can pass as reads
        self.store = store
        self.classifier = classifier
        self.mapper = NameMapper(store, retriever)
        self.limiter = limiter
        self.clock: Clock = clock or _SystemClock()
        self.events = events
        self.mcp = mcp
        self.sessions = sessions  # url -> the person's session handle for that origin, after they signed in
        self.registries = tuple(registries)  # MCP registries to ask; off unless the person configures one

    # -- the port ----------------------------------------------------------------------------

    async def discover(self, url: str, *, budget_s: float = constants.DISCOVERY_BUDGET_S,
                       page: Page | None = None, force: bool = False) -> DiscoveryResult:
        """L4 interfaces of the site (and the page's WebMCP tools), recorded in its profile."""

        if "://" not in url:
            url = f"https://{url}"
        site, origin = site_key(url), origin_of(url)
        now = self.clock.now()
        profile = await self.store.get_profile(site) if self.store else None
        if profile is not None and not force and not profile.is_stale(now) and not _walled_out(profile, now):
            return await self._remembered(profile, site, page, now)
        credential = self.sessions(url) if self.sessions else None
        identity = IdentityMode.PERSON_SESSION if credential else IdentityMode.AGENT
        prober = Prober(self.egress, site=site, clock=self.clock, deadline=self.clock.monotonic() + budget_s,
                        limiter=self.limiter, identity=identity, credential=credential, credential_origin=origin)
        run = _Run(site=site, origin=origin, url=url, prober=prober, at=now)
        if _endpoint_path(urlsplit(url).path.lower()):  # the address given is itself an MCP endpoint
            run.found.mcp.append(url)
        if page is not None:
            await self._page_tools(run, page)
        await self._probe(run)
        if credential:  # found signed in: these commands run in the person's session too
            run.drafts = [replace(d, identity=IdentityMode.PERSON_SESSION) for d in run.drafts]
        capabilities = await self._record(run)
        profile = build_profile(profile, site=site, interfaces=run.interfaces,
                                commands=[c.id for c in capabilities], walls=run.walls, now=now)
        if self.store is not None:
            await self.store.put_profile(profile)
        await self._announce(run, capabilities)
        return DiscoveryResult(profile=profile, capabilities=tuple(capabilities), walls=tuple(run.walls))

    async def glance(self, url: str) -> tuple[bool, tuple[WallRecord, ...]]:
        """One GET of the page the person named, before it is opened in a browser.

        Returns whether it is a web page a person could browse (not an API's address or its short landing page),
        and what stands before it: a refusal or a rate limit answered to Hydra's own name is kept, whatever a
        browser would be served.
        """

        if "://" not in url:
            url = f"https://{url}"
        if _endpoint_path(urlsplit(url).path.lower()) or (self.sessions and self.sessions(url)):
            return False, ()
        site = site_key(url)
        prober = Prober(self.egress, site=site, clock=self.clock,
                        deadline=self.clock.monotonic() + constants.DISCOVERY_BUDGET_S, limiter=self.limiter)
        run = _Run(site=site, origin=origin_of(url), url=url, prober=prober, at=self.clock.now())
        await self._root(run)
        announced = run.found.specs or run.found.catalogs or run.found.mcp or run.found.initializers
        return run.web and (run.anchors >= _BROWSABLE_LINKS or not announced), tuple(run.walls)

    async def record_forms(self, url: str, *, record: str, noun: str, read: Capability,
                           budget_s: float = constants.DISCOVERY_BUDGET_S) -> tuple[Capability, ...]:
        """Write commands from the forms one record ``read`` listed leads to (its page at ``url``)."""

        site, origin = site_key(url), origin_of(url)
        now = self.clock.now()
        credential = self.sessions(url) if self.sessions else None
        identity = IdentityMode.PERSON_SESSION if credential else IdentityMode.AGENT
        prober = Prober(self.egress, site=site, clock=self.clock, deadline=self.clock.monotonic() + budget_s,
                        limiter=self.limiter, identity=identity, credential=credential, credential_origin=origin)
        run = _Run(site=site, origin=origin, url=url, prober=prober, at=now)
        await self._robots(run)

        async def allowed(target: str) -> bool:
            parts = urlsplit(target)
            return origin_of(target) == origin and run.robots.allows(f"{parts.path}?{parts.query}".rstrip("?"))

        try:
            run.drafts, problems = await compile_record_forms(prober, url=url, record=record, noun=noun, read=read,
                                                              allowed=allowed, today=now.date())
        except Exception as error:  # one record page that cannot be compiled leaves the other ways in
            logger.info("record forms of %s failed: %s", site, error)
            return ()
        run.problems.extend(problems)
        if credential:
            run.drafts = [replace(d, identity=IdentityMode.PERSON_SESSION) for d in run.drafts]
        return tuple(c for c in await self._record(run) if c.side_effect.is_write)

    async def _remembered(self, profile: SiteProfile, site: str, page: Page | None, now: datetime) -> DiscoveryResult:
        assert self.store is not None
        capabilities: list[Capability] = []
        for capability_id in profile.commands:
            found = await self.store.get_capability(capability_id)
            if found is not None and found.id not in {c.id for c in capabilities}:
                capabilities.append(found)
        if page is not None:  # page tools belong to the page as it is now
            run = _Run(site=site, origin="", url="", at=now,
                       prober=Prober(self.egress, site=site, clock=self.clock, deadline=self.clock.monotonic()))
            await self._page_tools(run, page)
            fresh = await self._record(run)
            here = (await page.url()).split("#", 1)[0]
            ids = {f.id for f in fresh}
            capabilities = [c for c in capabilities if c.id not in ids and not _gone_from(c, here)] + fresh
            profile = build_profile(profile, site=site, interfaces=run.interfaces, commands=[c.id for c in fresh],
                                    walls=(), now=now, probed=False)
            await self.store.put_profile(profile)
        return DiscoveryResult(profile=profile, capabilities=tuple(capabilities))

    async def _record(self, run: _Run) -> list[Capability]:
        capabilities, problems = build_capabilities(run.drafts, site=run.site, at=run.at)
        run.problems.extend(problems)
        if self.store is None:
            return capabilities
        kept: dict[str, Capability] = {}
        for capability in capabilities:
            try:
                registration = await register(capability, store=self.store, at=run.at, mapper=self.mapper)
            except ValueError as error:  # one refused record must not lose the others
                run.problems.append(f"store: {capability.name}: {str(error)[:200]}")
                continue
            for found in (registration.capability, registration.apart):
                if found is not None:
                    kept[found.id] = found
            for old in registration.replaced:
                kept.pop(old, None)
        return list(kept.values())

    async def _announce(self, run: _Run, capabilities: list[Capability]) -> None:
        for problem in run.problems:
            logger.info("discovery of %s: %s", run.site, problem)
        if self.events is None:
            return
        sources = sorted({i.source.value for i in run.interfaces})
        line = f"Discovery found {len(capabilities)} commands on {run.site}" + (
            f" ({', '.join(sources)})" if sources else "")
        await self.events.emit(Event(type=EventType.STEP, at=self.clock.now(), line=line,
                                     data={"requests": run.prober.requests, "problems": run.problems[:50]}))

    # -- probing ------------------------------------------------------------------------------

    async def _phase(self, run: _Run, jobs: list[Callable[[], Awaitable[None]]],
                     until: Callable[[], bool] = lambda: False) -> None:
        """Run ``jobs`` three at a time; once ``until`` holds, the rest are dropped before they are sent."""

        if not jobs:
            return
        if run.prober.remaining() <= 0:
            self._spent(run)
            return
        gate = asyncio.Semaphore(constants.DISCOVERY_CONCURRENCY)

        async def one(job: Callable[[], Awaitable[None]]) -> None:
            async with gate:
                try:
                    await job()
                except Exception as error:  # one broken document must not lose the others
                    run.problems.append(f"{type(error).__name__}: {str(error)[:200]}")

        tasks = [asyncio.ensure_future(one(job)) for job in jobs]
        try:
            pending = set(tasks)
            while pending and not until():
                done, pending = await asyncio.wait(pending, timeout=run.prober.remaining(),
                                                   return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    self._spent(run)
                    break
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _spent(run: _Run) -> None:
        if "discovery budget spent" not in run.problems:
            run.problems.append("discovery budget spent")

    async def _probe(self, run: _Run) -> None:
        root = asyncio.ensure_future(self._root(run))
        try:
            # What the page links takes the next rate slots; a page slower than a slot does not hold up the rest.
            await asyncio.wait([root], timeout=min(_SLOT_S, run.prober.remaining()))
            first: list[Callable[[], Awaitable[None]]] = [lambda: root]
            if not run.blocked:
                first += [*self._declared(run), self._job(self._llms, run, urljoin(run.origin, "/llms.txt")),
                          lambda: self._robots(run)]
                nearer = urljoin(run.url, "llms.txt")  # llms.txt may sit on any path; the nearest is most specific
                if urlsplit(nearer).path != "/llms.txt":
                    first.append(self._job(self._llms, run, nearer))
            await self._phase(run, first)
        finally:
            root.cancel()
        if run.blocked:
            return
        await self._advertised(run)
        # A start page that asks to sign in hides the site from a stranger: what it links, llms.txt, the API
        # catalogue and the likeliest specification are read, and the rest is swept after sign-in.
        walled = run.prober.credential is None and any(w.kind is WallKind.SIGN_IN for w in run.walls)
        well_known = urljoin(run.origin, "/.well-known/")
        wanted: list[tuple[Callable[..., Awaitable[None]], str]] = [
            (self._catalog, f"{well_known}api-catalog"),
            (self._ai_catalog, f"{well_known}ai-catalog.json"),
            (self._ucp, f"{well_known}ucp"),
            (self._a2a, f"{well_known}agent-card.json"),
        ]
        if not run.published:  # not a standard file, so it is only a guess once something published answers
            wanted.append((self._mcp_json, f"{well_known}mcp.json"))
        if walled:
            await self._phase(run, [self._job(self._catalog, run, f"{well_known}api-catalog"),
                                    self._job(self._guess, run, urljoin(run.origin, "/openapi.json"), kind="spec")])
            await self._advertised(run)
            return
        # A server-rendered start page is read for its commands before files nothing hints at are guessed.
        compile_first = self.pages and run.root is not None
        if compile_first:
            html = run.root[1].lower() if run.root else ""
            hinted = [(probe, url) for probe, url in wanted
                      if (hint := _HINTS.get(url.rsplit("/", 1)[-1])) is None or hint.search(html)]
        else:
            hinted = wanted
        await self._phase(run, [self._job(probe, run, url) for probe, url in hinted])
        await self._advertised(run)
        if self.registries and not any(i.source is Source.MCP and not i.detail.get("delegated")
                                       for i in run.interfaces):
            await self._phase(run, [self._job(self._registry, run, r) for r in self.registries])
        if run.published:  # a published interface answers; guessing more paths only costs the site requests
            if self.pages and run.root is not None and any(_withheld(d) for d in run.drafts):
                await self._compile_pages(run)  # a quarantined tool leaves the pages as the way to what it read
            return
        if compile_first:
            likely = [(kind, urljoin(run.origin, path)) for kind, path in GUESSES[:_LIKELY_GUESSES]
                      if path == "/openapi.json" or _HINTS[kind].search(html)]
            await self._phase(run, [self._job(self._guess, run, u, kind=k) for k, u in likely],
                              until=lambda: run.answered)
            if run.answered or await self._compile_pages(run):
                return
            # The pages gave nothing: every well-known file and path not yet asked for is swept.
            await self._phase(run, [self._job(probe, run, url) for probe, url in wanted
                                    if (probe, url) not in hinted])
            await self._advertised(run)
            if run.published:
                return
        have = {i.source for i in run.interfaces}
        guesses = []
        for kind, path in GUESSES:
            url = urljoin(run.origin, path)
            if (kind == "sitemap" and Source.SITEMAP in have) or (kind == "feed" and Source.FEED in have):
                continue
            guesses.append(self._job(self._guess, run, url, kind=kind))
        await self._phase(run, guesses, until=lambda: run.answered)

    async def _compile_pages(self, run: _Run) -> bool:
        """Read commands from server-rendered pages (§15.1.3), within what exploring has left (Table 39)."""

        assert run.root is not None
        url, html = run.root
        rules = run.robots

        async def allowed(target: str) -> bool:
            parts = urlsplit(target)
            return origin_of(target) == run.origin and rules.allows(f"{parts.path}?{parts.query}".rstrip("?"))

        prober = Prober(self.egress, site=run.site, clock=self.clock, limiter=self.limiter,
                        identity=run.prober.identity, credential=run.prober.credential,
                        credential_origin=run.prober.credential_origin,
                        deadline=self.clock.monotonic() + constants.EXPLORE_WALL_S - constants.DISCOVERY_BUDGET_S)
        try:
            drafts, problems = await compile_pages(prober, url=url, html=html, allowed=allowed, today=run.at.date(),
                                                   signed_in=prober.credential is not None)
        except Exception as error:  # a page that cannot be compiled must not lose what was found
            run.problems.append(f"pages: {type(error).__name__}: {str(error)[:200]}")
            return False
        finally:
            run.prober.requests += prober.requests
        run.problems.extend(problems)
        taken = {(d.verb, d.entity.lower()) for d in run.drafts if not _withheld(d)}  # a published command wins
        reads = {_url_shape(d.binding.url) for d in run.drafts if isinstance(d.binding, HttpBinding)}
        drafts = [d for d in drafts if (d.verb, d.entity.lower()) not in taken
                  and not (isinstance(d.binding, HttpBinding) and _url_shape(d.binding.url) in reads)]
        if not drafts:
            return False
        run.drafts.extend(drafts)
        run.interfaces.append(InterfaceRecord(rung=Rung.L3, source=Source.DOM, location=url[:2000], found_at=run.at,
                                              detail={"operations": len(drafts)}))
        return True

    async def _guess(self, run: _Run, url: str, kind: str) -> None:
        if run.answered:  # stop the sweep as soon as a description compiles
            return
        if kind == "spec":
            await self._spec(run, url, guess=True)
        elif kind == "graphql":
            await self._graphql(run, url)
        elif kind == "wp":
            await self._wordpress(run, url)
        elif kind == "sitemap":
            await self._sitemap(run, url)
        else:
            await self._feed(run, url)

    @staticmethod
    def _job(probe: Callable[..., Awaitable[None]], run: _Run, url: str, **kwargs: Any) -> Callable[[], Awaitable[None]]:
        return lambda: probe(run, url, **kwargs)

    async def _advertised(self, run: _Run) -> None:
        for _ in range(3):  # a catalog may link further catalogs and APIs
            before = len(run.taken)
            await self._phase(run, self._declared(run))
            if len(run.taken) == before:
                return

    def _declared(self, run: _Run) -> list[Callable[[], Awaitable[None]]]:
        """Reads of what has been announced so far, the ones that compile directly into commands first."""

        found = run.found
        return [
            *(self._job(self._spec, run, u) for u in found.specs),
            *(self._job(self._graphql, run, u) for u in found.graphql),
            *(self._job(self._mcp, run, u) for u in found.mcp),
            *(self._job(self._catalog, run, u) for u in found.catalogs),
            *(self._job(self._initializer, run, u) for u in found.initializers),
            *(self._job(self._api, run, u) for u in found.apis),
            *(self._job(self._feed, run, u) for u in found.feeds),
            *(self._job(self._llms, run, u) for u in found.llms),
            *(self._job(self._sitemap, run, u) for u in found.sitemaps),
        ]

    async def _root(self, run: _Run) -> None:
        probe = await run.prober.get(run.url, accept="text/html,application/xhtml+xml,*/*;q=0.5",
                                     offsite=True)  # a sign-in wall elsewhere is still worth recording
        response = probe.response
        if response is None:
            run.problems.append(f"root: {probe.error}")
            return
        final = response.url or run.url
        html = response.body.decode("utf-8", errors="replace")
        wall = detect_wall(response.status, response.headers, visible_text=visible_text(html), html=html, url=final)
        if wall is not None:
            wait = timedelta(seconds=wall.retry_after_s) if wall.retry_after_s else None
            run.walls.append(WallRecord(site=run.site, kind=wall.kind, url=final, at=run.at,
                                        retry_after=run.at + wait if wait else None))
            run.blocked = run.blocked or wall.kind in _BLOCKING
            return
        if not run.same_site(final):
            run.problems.append(f"root: redirected to another site ({site_key(final)})")
            return
        run.origin = origin_of(final)  # e.g. http -> https://www: later probes skip the redirect
        run.web = 200 <= response.status < 300 and "html" in probe.header("content-type").lower()
        run.anchors = len(_ANCHOR.findall(html)) if run.web else 0
        if 200 <= response.status < 300 and "html" in probe.header("content-type").lower() \
                and shell_reason(html, visible_text(html)) is None:
            run.root = (final, html)
        for link in catalogs.link_header(probe.header("link"), final):
            self._note(run, link, header=True)
        links, scripts, inline = catalogs.html_links(html, final)
        for link in links:
            self._note(run, link)
        for script in scripts:
            name = urlsplit(script).path.rsplit("/", 1)[-1].lower()
            if "swagger-initializer" in name or "redoc-init" in name:
                run.found.initializers.append(script)
        if "swagger" in inline.lower() or "redoc" in inline.lower():
            run.found.specs.extend(catalogs.spec_urls_in(inline, final))

    def _note(self, run: _Run, link: catalogs.Link, *, header: bool = False) -> None:
        """Sort one announced link into what it points at (same site only)."""

        if not run.same_site(link.url):
            return
        path = urlsplit(link.url).path.lower()
        rels, kind = set(link.rels), link.type
        if "api-catalog" in rels:
            run.found.catalogs.append(link.url)
        elif kind in _SPEC_TYPES or ("service-desc" in rels and not path.endswith(".html")) \
                or path.endswith(("openapi.json", "swagger.json", "openapi.yaml", "openapi.yml")):
            run.found.specs.append(link.url)
        elif "mcp" in rels or _endpoint_path(path):
            run.found.mcp.append(link.url)
        elif path.endswith("/llms.txt"):
            run.found.llms.append(link.url)
        elif "application/graphql" in kind or (rels & {"alternate", "describedby"} and path.endswith("/graphql")):
            run.found.graphql.append(link.url)
        elif kind in catalogs.FEED_TYPES and (header or "alternate" in rels):
            run.found.feeds.append(link.url)
        elif "sitemap" in rels:
            run.found.sitemaps.append(link.url)

    async def _llms(self, run: _Run, url: str) -> None:
        if not run.same_site(url) or not run.claim("llms", url):
            return
        probe = await run.prober.get(url, accept="text/markdown, text/plain;q=0.9")
        if not probe.ok or probe.response is None or b"<html" in probe.response.body[:512].lower():
            return
        llms = catalogs.parse_llms_txt(probe.response.body.decode("utf-8", errors="replace"), url)
        if llms is None:
            return
        run.add(Source.FILE, url, catalogs.docs_drafts(llms, llms_url=url), title=llms.title,
                links=len(llms.links))
        for _, _, target in llms.links:
            path = urlsplit(target).path.lower()
            if run.same_site(target) and ("openapi" in path or "swagger" in path) and not path.endswith(".html"):
                run.found.specs.append(target)
            elif run.same_site(target) and _endpoint_path(path):
                run.found.mcp.append(target)

    async def _robots(self, run: _Run) -> None:
        probe = await run.prober.get(urljoin(run.origin, "/robots.txt"), accept="text/plain", max_bytes=512 * 1024)
        status = probe.response.status if probe.response is not None else 0
        if 400 <= status < 500 and status != 429:  # RFC 9309: no file, no rules; anything unclear disallows
            run.robots = RobotsRules()
        if probe.ok and probe.response is not None:
            run.robots = RobotsRules.parse(probe.response.body.decode("utf-8", errors="replace"))
            for line in probe.response.body.decode("utf-8", errors="replace").splitlines():
                key, _, value = line.partition(":")
                if key.strip().lower() == "sitemap" and run.same_site(value.strip()):
                    run.found.sitemaps.append(value.strip())

    async def _catalog(self, run: _Run, url: str) -> None:
        if not run.same_site(url) or not run.claim("catalog", url):
            return
        probe = await run.prober.get(url, accept="application/linkset+json, application/json;q=0.9")
        catalog = catalogs.parse_api_catalog(probe.json(), url)
        for found, bucket in ((catalog.specs, run.found.specs), (catalog.catalogs, run.found.catalogs),
                              (catalog.apis, run.found.apis)):
            bucket.extend(u for u in found if run.same_site(u))
            run.problems.extend(f"api-catalog: {u} belongs to another site" for u in found if not run.same_site(u))
        if catalog.specs:
            run.add(Source.OPENAPI, url, [], specs=len(catalog.specs))

    async def _api(self, run: _Run, url: str) -> None:
        """A catalog item: RFC 9727 says its metadata is at the API's own URI."""

        if not run.same_site(url) or not run.claim("api", url):
            return
        probe = await run.prober.get(url, accept="application/openapi+json, application/json;q=0.9")
        if probe.response is None:
            return
        for link in catalogs.link_header(probe.header("link"), probe.response.url or url):
            if "service-desc" in link.rels and run.same_site(link.url):
                run.found.specs.append(link.url)
        if probe.ok and parse_document(probe.response.body) is not None:
            described = probe.response.url or url  # the item is its own specification: compile what was read
            if run.claim("spec", described):
                self._compile(run, described, probe.response, guess=False)

    async def _initializer(self, run: _Run, url: str) -> None:
        if not run.same_site(url) or not run.claim("script", url):
            return
        probe = await run.prober.get(url, accept="application/javascript", max_bytes=512 * 1024)
        if probe.ok and probe.response is not None:
            text = probe.response.body.decode("utf-8", errors="replace")
            run.found.specs.extend(u for u in catalogs.spec_urls_in(text, url) if run.same_site(u))

    async def _spec(self, run: _Run, url: str, guess: bool = False) -> None:
        if not run.claim("spec", url):
            return
        probe = await run.prober.get(url, accept="application/json, application/yaml;q=0.9, */*;q=0.5",
                                     max_bytes=4 * constants.MIB)
        if not probe.ok or probe.response is None:
            if not guess:
                run.problems.append(f"openapi: {url}: {probe.error or f'HTTP {probe.response.status}'}"
                                    if probe.response else f"openapi: {url}: {probe.error}")
            return
        self._compile(run, url, probe.response, guess)

    def _compile(self, run: _Run, url: str, response: FetchResponse, guess: bool) -> None:
        spec = parse_document(response.body)
        if spec is None:
            if not guess:
                run.problems.append(f"openapi: {url} is not an OpenAPI or Swagger document")
            return
        if run.claim("spec-body", str(hash(response.body))):  # the same file at two paths
            drafts, problems = openapi_drafts(spec, spec_url=response.url or url, site=run.site,
                                              classifier=self.classifier)
            run.problems.extend(problems)
            run.specs_compiled += bool(drafts)
            run.add(Source.OPENAPI, url, drafts, title=str((spec.get("info") or {}).get("title", ""))[:200],
                    version=str(spec.get("openapi") or spec.get("swagger"))[:20],
                    pins={d.name: d.pin for d in drafts})

    async def _graphql(self, run: _Run, url: str) -> None:
        if run.graphql_compiled or not run.same_site(url) or not run.claim("graphql", url):
            return
        schema = await introspect(run.prober, url)
        if schema is None:
            return
        drafts, problems = graphql_drafts(schema, endpoint=url, classifier=self.classifier)
        run.problems.extend(problems)
        run.graphql_compiled = True
        run.add(Source.GRAPHQL, url, drafts, pins={d.name: d.pin for d in drafts})

    async def _mcp(self, run: _Run, url: str, owner_proven: bool = False) -> None:
        if not self.mcp or not run.claim("mcp", url):
            return
        if not owner_proven and not run.same_site(url):
            run.problems.append(f"mcp: {url} belongs to another site; not connected")
            return
        if not secure_endpoint(url):
            run.problems.append(f"mcp: {url} is not HTTPS; not connected")
            return
        try:
            from .mcp_transport import list_tools
        except ImportError:
            run.problems.append("mcp: the mcp extra is not installed")
            return
        listing = await list_tools(self.egress, url, timeout_s=max(1.0, min(20.0, run.prober.remaining())),
                                   limiter=self.limiter, site=run.site, gate=self.gate)
        if listing.error:
            run.problems.append(f"mcp: {url}: {listing.error}")
            if listing.auth_required:  # listed so the person can see what sign-in would ask
                run.add(Source.MCP, url, [], server=listing.server_id, auth_required=True,
                        resource_metadata=listing.resource_metadata,
                        authorization_servers=list(listing.authorization_servers), scopes=list(listing.scopes))
            return
        drafts, pins, problems = mcp_drafts(listing.tools, url=url, classifier=self.classifier)
        run.problems.extend(problems)
        drafts = await self._flag_shadows(run, listing.server_id, drafts)
        run.add(Source.MCP, url, drafts, server=listing.server_id, protocol=listing.protocol_version,
                name=listing.server_name[:200], pins=pins, truncated=listing.truncated)

    async def _flag_shadows(self, run: _Run, server: str, drafts: list[Draft]) -> list[Draft]:
        """Tools that take another admitted server's tool name are marked for the admission card (§12.1.3)."""

        if self.store is None:
            return drafts
        taken = {name for known in await self.store.list_servers() if not known.revoked and known.id != server
                 for name in known.tools}
        out = []
        for draft in drafts:
            if draft.name in taken:
                run.problems.append(f"mcp:{draft.name}: shadows a tool of another admitted server")
                draft = replace(draft, tags=(*draft.tags, "shadows-admitted-tool"))
            out.append(draft)
        return out

    async def _registry(self, run: _Run, registry: str) -> None:
        namespace = catalogs.registry_namespace(run.site)
        if not namespace or not self.mcp:
            return
        query = urlencode({"search": namespace, "version": "latest", "limit": 20})
        probe = await run.prober.get(f"{registry.rstrip('/')}/v0.1/servers?{query}", offsite=True,
                                     max_bytes=512 * 1024)
        for endpoint in catalogs.registry_endpoints(probe.json(), namespace):
            await self._mcp(run, endpoint, owner_proven=True)

    async def _mcp_json(self, run: _Run, url: str) -> None:
        if not self.mcp or run.found.mcp:
            return
        probe = await run.prober.get(url, accept="application/json")
        run.found.mcp.extend(catalogs.mcp_json_endpoints(probe.json(), url))

    async def _ai_catalog(self, run: _Run, url: str, nested: bool = False) -> None:
        if not run.same_site(url) or not run.claim("ai-catalog", url):
            return
        probe = await run.prober.get(url, accept="application/ai-catalog+json, application/json;q=0.9")
        catalog = catalogs.parse_ai_catalog(probe.json(), url)
        for card in catalog.cards:
            if isinstance(card, str):
                if not run.same_site(card):  # listed for the person; connecting needs their admission
                    run.problems.append(f"mcp: server card {card} belongs to another site; not read")
                    run.add(Source.MCP, card, [], delegated=True)
                    continue
                if not run.claim("card", card):
                    continue
                card = (await run.prober.get(card, accept=catalogs.CARD_TYPE)).json()
            for endpoint in catalogs.card_endpoints(card):
                run.found.mcp.append(endpoint)
        if not nested:
            for child in catalog.catalogs:
                await self._ai_catalog(run, child, nested=True)

    async def _ucp(self, run: _Run, url: str) -> None:
        if not secure_endpoint(url):
            return
        probe = await run.prober.get(url, accept="application/json", max_bytes=256 * 1024, max_redirects=0)
        document = probe.json()
        if document is None or probe.response is None or probe.response.redirects:
            return
        drafts, detail, problems = ucp_drafts(document, manifest_url=url)
        run.problems.extend(problems)
        if detail:
            run.add(Source.UCP, url, drafts, **detail, pins={d.name: d.pin for d in drafts})

    async def _a2a(self, run: _Run, url: str) -> None:
        probe = await run.prober.get(url, accept="application/json", max_bytes=256 * 1024)
        if probe.json() is None:
            return
        drafts, detail, problems = a2a_drafts(probe.json(), card_url=url)
        run.problems.extend(problems)
        if detail:
            run.add(Source.A2A, url, drafts, **detail, pins={d.name: d.pin for d in drafts})

    async def _wordpress(self, run: _Run, url: str) -> None:
        if not run.claim("wp", url):
            return
        probe = await run.prober.get(url, accept="application/json", max_bytes=4 * constants.MIB)
        drafts = catalogs.wp_drafts(probe.json(), index_url=url)
        if drafts:
            run.specs_compiled += 1
            run.add(Source.FILE, url, drafts, kind="wp-json")

    async def _sitemap(self, run: _Run, url: str) -> None:
        if not run.same_site(url) or not run.claim("sitemap", url):
            return
        probe = await run.prober.get(url, accept="application/xml, text/xml;q=0.9", max_bytes=2 * constants.MIB)
        if not probe.ok or probe.response is None:
            return
        parsed = catalogs.parse_sitemap(probe.response.body, url)
        if parsed is None:
            return
        children, urls = parsed
        for child in children[:3]:
            if not run.claim("sitemap", child):
                continue
            nested = await run.prober.get(child, accept="application/xml", max_bytes=2 * constants.MIB)
            if nested.ok and nested.response is not None and (more := catalogs.parse_sitemap(nested.response.body,
                                                                                            child)):
                urls.extend(more[1])
        if urls:
            run.add(Source.SITEMAP, url, [catalogs.sitemap_draft(url, len(urls))], pages=len(urls),
                    sample=urls[:50])

    async def _feed(self, run: _Run, url: str) -> None:
        if not run.same_site(url) or not run.claim("feed", url):
            return
        probe: Probe = await run.prober.get(url, accept="application/rss+xml, application/atom+xml, "
                                            "application/feed+json;q=0.9", max_bytes=2 * constants.MIB)
        if not probe.ok or probe.response is None:
            return
        items = catalogs.parse_feed(probe.response.body, url)
        if items is None:
            return
        count = sum(i.source is Source.FEED for i in run.interfaces)
        run.add(Source.FEED, url, [catalogs.feed_draft(url, "", variant=f"feed_{count + 1}" if count else None)],
                items=len(items))

    async def _page_tools(self, run: _Run, page: Page) -> None:
        try:
            tools = await page.webmcp_tools()
            url = await page.url()
        except Exception as error:  # a broken page must not lose the site's other interfaces
            run.problems.append(f"webmcp: {type(error).__name__}: {str(error)[:200]}")
            return
        if not tools or site_key(url) != run.site:
            return
        drafts, pins, problems = page_tool_drafts(tools, page_url=url, identity=page.identity,
                                                  classifier=self.classifier)
        run.problems.extend(problems)
        run.add(Source.WEBMCP, url, drafts, pins=pins)
