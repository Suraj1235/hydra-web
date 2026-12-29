"""The explore loop (§15.1): look before deciding, read-only and bounded.

Why: a person looks for the search box and the filters before planning; the
planner should see a site as a few typed commands, not a raw page. Discovery
goes first (a published interface ends exploring for what it covers); then the
best-ranked pages are opened, their requests templated, and a search form is
submitted once with the goal's own values. Every candidate read is run again in
a fresh session and compared with what the page showed before it is trusted.
A write the goal asks for, stated by no interface, is learned from the records
the reads list: the forms their pages hold, else the buttons beside them,
pressed on a page that holds every write (:mod:`.buttons`).

What it never does (LRN-14..16): send a state-changing request (pages have no
write gate, so the runtime holds it), sign in, open account, payment or
settings pages, accept terms, use the person's session, or leave the site.
Snapshots stay on the device; no model is called.
"""

from __future__ import annotations

import heapq
import json
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from ..page.press import Pressing, press_through
from ..ports import (BrowserHost, CapturedRequest, Clock, CommandStore, Discovery, ElementCandidate, Event, EventSink,
                     EventType, IdSource, Page, ProfileStore, RateLimiter, Retriever, Snapshot)
from ..schema import (Availability, Budget, Capability, DescriptorState, EndpointFinding, GraphQlBinding, HttpBinding,
                      IdentityMode, Layout, Method, PageState, QueryParam, SiteProfile, Source, SourcePolicy,
                      ValidationKind, Verb, WallKind, WallObservation, WallRecord, WebMcpBinding, canonical_entity,
                      constants, is_credential_name, site_key)
from ..resolve.schemas import infer_schema, safe_schema
from .acts import Act, VerifiedPath
from .admit import Admitter
from .buttons import carries, compile_press, shown_as
from .compiler import Compiler, labelled, option_labels, param_map
from .forms import FormDriver, find_forms, replay
from .lifecycle import validation_kind
from .protocols import InputReader, fresh_pages
from .text import fold, is_iso_date, path_template
from .validate import Validator

if TYPE_CHECKING:
    from ..spine.interfaces import Exploration

logger = logging.getLogger("hydra_aci.core.learn")

SHAPE_TIMEOUT_S = 10.0

# Goal values a plan applies to typed rows itself (or that say where to look), so a command need not take them.
FILTERABLE = frozenset({"max_price", "min_price", "currency", "to_currency", "sort", "order", "count", "limit",
                        "time_after", "time_before", "nonstop", "max_stops", "url"})

# Who the person is: what a write takes, not the search that lists what it acts on.
_PERSONAL = ("person_name", "email", "phone")

# Links never followed: accounts, money, settings, terms and anything that changes state.
_NEVER_FOLLOW = re.compile(
    r"\b(log ?in|log ?out|sign ?in|sign ?out|sign ?up|register|account|accounts|password|checkout|payment|payments|"
    r"billing|settings|preferences|profile|delete|remove|unsubscribe|subscribe|cancel|terms|accept|agree|pay)\b")


def _told_to_wait(requests: Sequence[CapturedRequest]) -> float | None:
    """Seconds a rate-limited request said to wait, at most ten; None when none was limited."""

    limited = next((r for r in requests if r.status == 429), None)
    if limited is None:
        return None
    headers = {k.lower(): v for k, v in limited.response_headers.items()}
    stated = headers.get("retry-after", "").strip()
    return min(float(stated), 10.0) if stated.isdigit() else 2.0


class ExploreStore(CommandStore, ProfileStore, Protocol):
    """The parts of the store exploring reads and writes."""


@dataclass(frozen=True)
class ExploreLimits:
    """Table 39; ``per_template`` (ours) visits two pages of one kind, not every record."""

    wall_s: float = constants.EXPLORE_WALL_S
    discovery_s: float = constants.DISCOVERY_BUDGET_S
    pages: int = constants.EXPLORE_MAX_PAGES
    depth: int = constants.EXPLORE_MAX_DEPTH
    captured: int = constants.EXPLORE_MAX_CAPTURED_REQUESTS
    per_template: int = 2


@dataclass
class _Candidate:
    capability: Capability
    args: dict[str, Any] | None  # None: some input has no value, so it cannot be validated now
    page_text: str
    rows: int | None
    requests: tuple[CapturedRequest, ...] = ()


@dataclass
class _Browse:
    site: str
    goal: str
    inputs: Mapping[str, Any]
    deadline: float
    facts: Mapping[str, Any] = field(default_factory=dict)  # the goal reader's own result
    candidates: dict[str, _Candidate] = field(default_factory=dict)
    walls: list[WallRecord] = field(default_factory=list)
    layouts: list[Layout] = field(default_factory=list)
    requests: dict[tuple[str, str], CapturedRequest] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)  # captured request ids already read
    probed: set[str] = field(default_factory=set)  # forms already tried
    options: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # select name -> (value, label)
    admitted: dict[str, Capability] = field(default_factory=dict)  # already admitted and validated
    tools: list[Capability] = field(default_factory=list)  # the pages' own (published) tools
    pages: int = 0
    dead: int = 0
    opened: list[str] = field(default_factory=list)
    verbs: tuple[str, ...] = ()  # the goal's writing verbs; empty when it only reads
    links: dict[str, None] = field(default_factory=dict)  # this site's links seen, in order (for writes)


class HydraExplorer:
    """The spine's ``Explorer``; :meth:`truth` is the validator's page oracle."""

    def __init__(self, *, store: ExploreStore, browser: BrowserHost, compiler: Compiler, admitter: Admitter,
                 clock: Clock, ids: IdSource, validator: Validator | None = None,
                 discovery: Discovery | None = None, retriever: Retriever | None = None,
                 inputs: InputReader | None = None, limiter: RateLimiter | None = None,
                 robots: Callable[[str], Awaitable[bool]] | None = None, events: EventSink | None = None,
                 limits: ExploreLimits = ExploreLimits()) -> None:
        self.store = store
        self.browser = browser
        self.compiler = compiler
        self.admitter = admitter
        self.clock = clock
        self.ids = ids
        self.validator = validator
        self.discovery = discovery
        self.retriever = retriever
        self.inputs = inputs
        self.limiter = limiter
        self.robots = robots
        self.events = events
        self.limits = limits
        self.driver = FormDriver()
        self._entries: dict[str, str] = {}  # site -> the URL exploring started at

    # -- the loop ---------------------------------------------------------------------

    async def explore(self, site: str, goal: str, *, url: str | None = None, budget: Budget,
                      background: bool = False) -> Exploration:
        """Read-only discovery and probing; never a POST, never a sign-in (§15.1.5)."""

        from ..spine.interfaces import Exploration

        if background and self.robots is None:
            logger.info("background exploring of %s needs a robots check; skipped", site)
            return Exploration()
        wall_s = min(budget.wall_seconds, constants.EXPLORE_BACKGROUND_S if background else self.limits.wall_s)
        deadline = self.clock.monotonic() + wall_s
        start = url or f"https://{site}/"
        self._entries[site] = start
        profile = await self.store.get_profile(site)
        published: tuple[Capability, ...] = ()
        walls: list[WallRecord] = []
        if self.discovery is not None and (profile is None or profile.is_stale(self.clock.now())):
            found = await self.discovery.discover(start, budget_s=min(self.limits.discovery_s,
                                                                      deadline - self.clock.monotonic()))
            published, walls = found.capabilities, list(found.walls)
            if covers(goal, published):
                return Exploration(capabilities=published, walls=tuple(walls))
        facts = self.inputs(goal) if self.inputs is not None else {}
        state = _Browse(site, goal, dict(facts), deadline, walls=walls, facts=facts)
        intent = getattr(facts, "intent", None)
        if getattr(intent, "requested", None) and not background:
            state.verbs = tuple(getattr(intent, "verbs", ()))
        await self._browse(state, start, background=background)
        commands = await self._admit(state)
        commands += await self._learn_writes(state, start, commands, published)
        await self._remember(state, commands)
        await self._say(f"explored {state.pages} pages of {site}: {len(commands)} commands")
        replaced = await self._replace_empty_readings(site, commands)
        known = {c.id for c in commands} | replaced
        extra = [c for c in (*state.tools, *published) if c.id not in known]
        return Exploration(capabilities=tuple(commands) + tuple(dict((c.id, c) for c in extra).values()),
                           dead_probes=state.dead, walls=tuple(state.walls), replaced=frozenset(replaced))

    async def _browse(self, state: _Browse, start: str, *, background: bool) -> None:
        frontier: list[tuple[float, int, int, str]] = [(-1.0, 0, 0, start)]
        visited: set[str] = set()
        templates: dict[str, int] = {}
        counter = 0
        page = await self.browser.open_page(identity=IdentityMode.AGENT, site=state.site)  # no write gate
        try:
            while frontier and state.pages < self.limits.pages and self.clock.monotonic() < state.deadline \
                    and len(state.requests) < self.limits.captured:
                _, depth, _, url = heapq.heappop(frontier)
                key = url.split("#", 1)[0]
                template = path_template(url)
                if key in visited or templates.get(template, 0) >= self.limits.per_template:
                    continue
                if (background and self.robots is not None and not await self.robots(url)):
                    continue
                visited.add(key)
                templates[template] = templates.get(template, 0) + 1
                if self.limiter is not None:
                    await self.limiter.acquire(state.site, IdentityMode.AGENT, page_load=True)
                snapshot = await self._open(state, page, url)
                if snapshot is None:
                    continue
                await self._page_tools(state, page, snapshot)
                if tools_cover(state.goal, state.tools):
                    break  # a published interface ends exploring for what it covers (§15.1.3)
                loaded = await self._new_requests(state, page)
                if depth == 0 and not state.tools and not any(r.resource_type == "script" for r in loaded) \
                        and await self.store.capabilities_for_site(state.site):
                    break  # a page with no script is server-rendered: discovery compiled its HTML already
                await self._read_page(state, page, snapshot, loaded)
                if await self._covered(state):
                    break  # the goal has a command; another page would only cost time and requests
                if depth < self.limits.depth:
                    for score, link in await self._links(state, snapshot):
                        counter += 1
                        heapq.heappush(frontier, (-score, depth + 1, counter, link))
        finally:
            await page.close()

    async def _open(self, state: _Browse, page: Page, url: str) -> Snapshot | None:
        report = await page.goto(url)
        state.pages += 1
        state.opened.append(url.split("#", 1)[0])
        if report.state is PageState.ERROR:
            state.dead += 1
            return None
        await page.settle()
        snapshot = await page.snapshot()
        if snapshot.state in (PageState.WALL, PageState.LOGIN):
            kind = WallKind.SIGN_IN if snapshot.state is PageState.LOGIN else WallKind.OTHER
            state.walls.append(WallRecord(site=state.site, kind=kind, url=snapshot.url, at=self.clock.now()))
            state.dead += 1
            return None
        if snapshot.layout is not None and snapshot.layout not in state.layouts:
            state.layouts.append(snapshot.layout)
        return snapshot

    async def _new_requests(self, state: _Browse, page: Page) -> list[CapturedRequest]:
        found = [r for r in await page.captured_requests() if r.id not in state.seen]
        state.seen.update(r.id for r in found)
        for request in found:
            key = (request.method, path_template(request.url))
            if key not in state.requests or state.requests[key].status == 429:
                state.requests[key] = request
        return found

    async def _page_tools(self, state: _Browse, page: Page, snapshot: Snapshot) -> None:
        """WebMCP tools the page registered become published commands (§12.1.4)."""

        if self.discovery is None or not await page.webmcp_tools():
            return
        found = await self.discovery.discover(snapshot.url, page=page)
        known = {c.id for c in state.tools}
        for tool in found.capabilities:
            if isinstance(tool.binding, WebMcpBinding) and tool.id not in known:
                state.tools.append(await self._shape(state, page, tool, tool.binding.tool))

    async def _shape(self, state: _Browse, page: Page, tool: Capability, name: str) -> Capability:
        """A read tool that says nothing about its answer is run once, so a plan can name its fields.

        Only with the goal's own values, on this page without a write gate (a write is held).
        """

        offered = getattr(state.facts, "candidates", None)
        if tool.side_effect.is_write or tool.output.schema_ or offered is None:
            return tool
        args = {p.name: found[0].value for p in tool.params if (found := offered(p)) and found[0].strength >= 2}
        if any(p.required and p.name not in args for p in tool.params):
            return tool
        try:
            reply = await page.call_webmcp(name, args, timeout_s=SHAPE_TIMEOUT_S)
        except Exception as error:  # noqa: BLE001 - the plan then works without the shape
            logger.info("%s did not answer while exploring: %s", name, error)
            return tool
        if not isinstance(reply, (dict, list)):
            return tool
        shaped = tool.evolve(output=tool.output.evolve(schema_=safe_schema(infer_schema(reply))))
        await self.store.put_capability(shaped)
        return shaped

    async def _options(self, state: _Browse, page: Page, snapshot: Snapshot) -> None:
        """What each of the page's selects offers, so a request's code (ZRH) is read with its label."""

        read = getattr(page, "select_options", None)
        for element in snapshot.elements:
            name = element.descriptor.attrs.get("name")
            if read is not None and name and element.options and name not in state.options:
                if pairs := await read(element.handle):
                    state.options[name] = pairs

    async def _read_page(self, state: _Browse, page: Page, snapshot: Snapshot,
                         loaded: Sequence[CapturedRequest]) -> None:
        await self._options(state, page, snapshot)
        await self._note_links(state, page)
        self._propose(state, loaded, snapshot)
        if not state.inputs or await self._covered(state):
            return
        for form in find_forms(snapshot):
            key = f"{urlsplit(snapshot.url).path}|{[f.descriptor.name for f in form.fields]}"
            if key in state.probed or state.pages >= self.limits.pages or self.clock.monotonic() >= state.deadline:
                continue
            state.probed.add(key)
            entry = snapshot.url
            state.pages += 1  # the probe loads the page again for a clean form
            for attempt in range(2):
                if self.limiter is not None:
                    await self.limiter.acquire(state.site, IdentityMode.AGENT, page_load=True)
                await page.goto(entry)
                await page.settle()
                acts = await self.driver.fill(page, form, state.inputs)
                if acts is None:
                    break
                final = await page.snapshot()
                requests = await self._new_requests(state, page)
                wait = _told_to_wait(requests)
                if wait is None or attempt or self.clock.monotonic() + wait >= state.deadline:
                    break
                await self.clock.sleep(wait)  # the site said when to ask again (§14.8)
            if acts is None:
                continue
            await self._note_links(state, page)
            if final.state in (PageState.WALL, PageState.LOGIN, PageState.ERROR):
                state.dead += 1
                continue
            opening = Act(verb=Verb.OPEN, url_before=entry, url_after=entry)
            path = VerifiedPath(node="explore", goal=state.goal, inputs=state.inputs, acts=(opening, *acts),
                                requests=tuple(requests), options=state.options)
            compiled = self.compiler.compile_path(path, layout=snapshot.layout, snapshot=final)
            if not compiled:
                state.dead += 1
            for command in compiled:
                self._keep(state, command, requests, final)

    async def _covered(self, state: _Browse) -> bool:
        """Whether a request command already takes what the goal names; it is admitted and checked now."""

        for candidate in list(state.candidates.values()):
            command = candidate.capability
            if command.id in state.admitted:
                if state.admitted[command.id].validation.state is not DescriptorState.CANDIDATE \
                        or not command.output.source_paths:
                    return True
                continue
            wanted = {k: v for k, v in state.inputs.items() if not (state.verbs and k in _PERSONAL)}
            if command.binding is None or candidate.args is None or not takes(command, candidate.requests, wanted):
                continue
            stored = await self._admit_one(state, candidate)
            state.admitted[command.id] = stored
            if stored.validation.state is DescriptorState.VALIDATED or not command.output.source_paths:
                return True
        return False

    def _propose(self, state: _Browse, requests: Sequence[CapturedRequest], snapshot: Snapshot) -> None:
        """The page's own requests as candidate reads."""

        if not requests:
            return
        for command in self.compiler.from_requests(requests, state.inputs, snapshot, state.options):
            if command.site == state.site and not command.side_effect.is_write:
                self._keep(state, command, requests, snapshot)

    def _keep(self, state: _Browse, command: Capability, requests: Sequence[CapturedRequest],
              snapshot: Snapshot) -> None:
        candidate = _Candidate(command, args_for(command, requests, state.inputs), snapshot.text,
                               result_rows(command, requests), tuple(requests))
        held = state.candidates.get(command.id)
        if held is None or (held.args is None, not held.capability.output.source_paths) \
                > (candidate.args is None, not command.output.source_paths):
            state.candidates[command.id] = candidate

    async def _links(self, state: _Browse, snapshot: Snapshot) -> list[tuple[float, str]]:
        """Same-site links ranked by their text and target against the goal (tier 2)."""

        links: list[tuple[ElementCandidate, str]] = []
        for element in snapshot.elements:
            d = element.descriptor
            if d.role != "link" or not d.target:
                continue
            target = urljoin(snapshot.url, d.target)
            parts = urlsplit(target)
            if parts.scheme not in ("http", "https") or site_key(target) != state.site:
                continue
            if _NEVER_FOLLOW.search(fold(f"{d.name} {parts.path.replace('/', ' ')} {parts.query}")):
                continue
            links.append((element, target))
        if not links:
            return []
        scores: dict[str, float] = {}
        if self.retriever is not None:
            for element, score in await self.retriever.ground(state.goal, [e for e, _ in links]):
                scores[element.handle] = score
        words = set(fold(state.goal).split())
        ranked = []
        for element, target in links:
            target_words = set(fold(urlsplit(target).path.replace("/", " ").replace("-", " ")).split())
            overlap = len(words & target_words) / (len(words) or 1)
            ranked.append((scores.get(element.handle, 0.0) + overlap, target))
        return ranked

    # -- writes the reads lead to -------------------------------------------------------

    async def _note_links(self, state: _Browse, page: Page) -> None:
        """This site's links, below the fold too: a result row's own page may hold the write."""

        items = getattr(page, "items", None)
        if not state.verbs or items is None:
            return
        here = await page.url()
        for item in await items(viewport=False, structural=False, roles=("link",)):
            target = item.descriptor.target
            if item.descriptor.role == "link" and target and site_key(link := urljoin(here, target)) == state.site:
                state.links.setdefault(link, None)

    async def _learn_writes(self, state: _Browse, start: str, commands: Sequence[Capability],
                            published: Sequence[Capability]) -> list[Capability]:
        """A write no interface or form states yet, from the records the reads list (§15.1.8)."""

        if not state.verbs or self.clock.monotonic() >= state.deadline:
            return []
        known = [*commands, *published, *state.tools, *await self.store.capabilities_for_site(state.site)]
        if any(c.side_effect.is_write for c in known):
            return []
        listed = [(c, rows) for c in commands if (held := state.candidates.get(c.id)) is not None
                  and (rows := _records(c, held.requests))]
        if not listed:
            return []
        return await self._record_forms(state, listed) or await self._press_writes(state, start, listed)

    async def _record_forms(self, state: _Browse,
                            listed: Sequence[tuple[Capability, list[dict[str, Any]]]]) -> list[Capability]:
        """The forms a listed record's own page holds or links to (a flight's fare and passenger pages)."""

        compile_ = getattr(self.discovery, "record_forms", None)
        if compile_ is None:
            return []
        for command, rows in listed:
            ids = {str(r["id"]) for r in rows}
            named = [(link, record) for link in state.links if (record := _named_record(link, ids)) is not None]
            best = str(_best(rows, state)["id"])
            named.sort(key=lambda pair: pair[1] != best)
            for link, record in named[:2]:  # the first may be sold out
                if self.clock.monotonic() >= state.deadline:
                    return []
                if self.limiter is not None:
                    await self.limiter.acquire(state.site, IdentityMode.AGENT, page_load=True)
                writes = await compile_(link, record=record, noun=command.op_key.entity.lower(), read=command)
                if writes:
                    await self._say(f"found {', '.join(c.name for c in writes)} on a result's own pages")
                    return list(writes)
        return []

    async def _press_writes(self, state: _Browse, start: str,
                            listed: Sequence[tuple[Capability, list[dict[str, Any]]]]) -> list[Capability]:
        """The write a button beside a listed record sends, pressed on a page that holds every write."""

        command, rows = max(listed, key=lambda pair: _score(_best(pair[1], state), state))
        row = _best(rows, state)
        record_id = str(row["id"])
        goal = Pressing(
            wanted=lambda request: carries(request, record_id),
            record={name: forms for name, value in row.items() if name != "id" and (forms := shown_as(value))},
            dates=tuple(form for name, value in row.items() if "date" in name.lower() for form in shown_as(value)),
            verbs=state.verbs,
            values={key: (None, str(state.inputs[key])) for key in _PERSONAL if key in state.inputs})
        if self.limiter is not None:
            await self.limiter.acquire(state.site, IdentityMode.AGENT, page_load=True)
        page = await self.browser.open_page(identity=IdentityMode.AGENT, site=state.site)  # no write gate
        try:
            budget = max(0.0, min(30.0, state.deadline - self.clock.monotonic()))
            found = await press_through(page, start, goal, budget_s=budget)
        finally:
            await page.close()
        if found is None:
            return []
        try:
            compiled = compile_press(found, record=row, noun=command.op_key.entity.lower(), read_name=command.name,
                                     inputs=state.inputs, verbs=state.verbs, page_url=start, site=state.site,
                                     at=self.clock.now(), classifier=self.compiler.classifier)
        except ValueError as error:  # a secret in the request, or a shape no command can hold
            logger.info("the button on %s could not become a command: %s", state.site, error)
            return []
        if compiled is None:
            return []
        await self._say(f"learned {compiled.name} by pressing the page's buttons; nothing was sent")
        return [await self.admitter.admit(compiled, at=self.clock.now())]

    # -- keeping what was found ---------------------------------------------------------

    async def _admit(self, state: _Browse) -> list[Capability]:
        commands: list[Capability] = []
        for key, candidate in state.candidates.items():
            commands.append(state.admitted.get(key) or await self._admit_one(state, candidate))
        return commands

    async def _admit_one(self, state: _Browse, candidate: _Candidate) -> Capability:
        stored = await self.admitter.admit(candidate.capability, at=self.clock.now())
        if self.validator is not None and candidate.args is not None and not stored.side_effect.is_write \
                and stored.validation.state is not DescriptorState.VALIDATED \
                and self.clock.monotonic() < state.deadline:
            stored = await self._validate(stored, candidate)
        return stored

    async def _replace_empty_readings(self, site: str, commands: Sequence[Capability]) -> set[str]:
        """Retire HTML readings that found no fields, once the page's own request gives the data.

        A page that fills itself from a request leaves its server HTML empty; the
        site's own request ranks above page structure (§12).
        """

        if not any(c.source is Source.OBSERVED_REQUEST and not c.side_effect.is_write for c in commands):
            return set()
        retired: set[str] = set()
        for command in await self.store.capabilities_for_site(site):
            if command.source in (Source.FORM, Source.DOM) and not command.side_effect.is_write \
                    and command.binding is not None and _reads_no_fields(command):
                await self.store.put_capability(command.evolve(availability=Availability.RETIRED))
                retired.add(command.id)
        return retired

    async def _validate(self, command: Capability, candidate: _Candidate) -> Capability:
        assert self.validator is not None and candidate.args is not None
        outcome = await self.validator.validate_read(command, candidate.args, candidate.page_text,
                                                     expected_rows=candidate.rows)
        if not outcome.passed or validation_kind(command) is not ValidationKind.WORKFLOW_READS:
            return outcome.capability
        other = varied(candidate.args)
        if other is None:
            return outcome.capability
        return (await self.validator.validate_variant(outcome.capability, other, self.truth)).capability

    async def truth(self, capability: Capability, args: Mapping[str, Any]) -> str | None:
        """What the site shows for these inputs: the command's steps on a fresh page."""

        page = await fresh_pages(self.browser)(IdentityMode.AGENT, capability.site)
        try:
            return await replay(page, capability, args, base_url=self._entries.get(capability.site))
        finally:
            await page.close()

    async def _remember(self, state: _Browse, commands: Sequence[Capability]) -> None:
        now = self.clock.now()
        profile = await self.store.get_profile(state.site) or SiteProfile(site=state.site, last_explored=now)
        expires = now + timedelta(days=constants.PROFILE_MAX_AGE_DAYS)
        endpoints = {(e.method, e.url_template): e for e in profile.dossier.endpoints}
        for opened in state.opened:  # which pages were looked at: an unseen one is explored when asked for
            endpoints[(Method.GET, opened)] = EndpointFinding(source="page", found_at=now, expires_at=expires,
                                                              method=Method.GET, url_template=opened)
        for command in commands:
            binding = command.binding
            url = binding.url if isinstance(binding, HttpBinding) else \
                binding.endpoint if isinstance(binding, GraphQlBinding) else None
            if url is None:
                continue
            method = binding.method if isinstance(binding, HttpBinding) else Method.POST
            endpoints[(method, url)] = EndpointFinding(source="explore", found_at=now, expires_at=expires,
                                                       method=method, url_template=url)
        walls = tuple(profile.walls) + tuple(WallObservation(kind=w.kind, at=w.at, url=w.url) for w in state.walls)
        await self.store.put_profile(profile.evolve(
            last_explored=now,
            commands=tuple(dict.fromkeys((*profile.commands, *(c.id for c in commands)))),
            layouts=tuple(dict.fromkeys((*profile.layouts, *state.layouts))),
            walls=walls[-50:],
            dossier=profile.dossier.evolve(endpoints=tuple(endpoints.values())[-200:])))

    async def _say(self, line: str) -> None:
        if self.events is not None:
            await self.events.emit(Event(type=EventType.STEP, at=self.clock.now(), line=line))


def _records(command: Capability, requests: Sequence[CapturedRequest]) -> list[dict[str, Any]]:
    """The rows with ids that the request command's own reply listed when it was learned."""

    binding = command.binding
    if command.side_effect.is_write or not isinstance(binding, HttpBinding):
        return []
    wanted = path_template(binding.url.split("?")[0].replace("{", "").replace("}", ""))
    for request in reversed(requests):
        if path_template(request.url.split("?")[0]) != wanted or not request.response_body:
            continue
        try:
            data = json.loads(request.response_body)
        except ValueError:
            return []
        lists = [data] if isinstance(data, list) else [v for v in data.values() if isinstance(v, list)] \
            if isinstance(data, dict) else []
        if len(lists) != 1:
            return []
        return [r for r in lists[0] if isinstance(r, dict) and r.get("id") not in (None, "")]
    return []


def _score(row: Mapping[str, Any], state: _Browse) -> int:
    """How many of a row's values the goal's own words and values name."""

    said = f" {fold(state.goal)} "
    values = {str(v) for v in state.inputs.values() if not isinstance(v, (dict, list))}
    return sum(1 for v in row.values()
               if str(v) in values or any(f" {fold(form)} " in said for form in shown_as(v) if fold(form)))


def _best(rows: Sequence[dict[str, Any]], state: _Browse) -> dict[str, Any]:
    """The row the goal names most."""

    return max(rows, key=lambda row: _score(row, state))


def _named_record(url: str, ids: Collection[str]) -> str | None:
    """The listed record a link's address names, in its path or a query value."""

    parts = urlsplit(url)
    values = [unquote(s) for s in parts.path.split("/")] + [v for _, v in parse_qsl(parts.query)]
    return next((v for v in values if v in ids), None)


def covers(goal: str, commands: Sequence[Capability]) -> bool:
    """A published read about a thing the goal names."""

    named = {canonical_entity(w) for w in fold(goal).split()} - {None}
    return any(not c.side_effect.is_write and c.op_key.entity in named for c in commands)


def tools_cover(goal: str, tools: Sequence[Capability]) -> bool:
    """Whether a page tool is about a thing the goal names, by its entity or what it says it does."""

    named = {canonical_entity(w) for w in fold(goal).split()} - {None}
    return any(named & ({canonical_entity(c.op_key.entity)}
                        | {canonical_entity(w) for w in fold(c.description).split()}) for c in tools)


def takes(command: Capability, requests: Sequence[CapturedRequest], inputs: Mapping[str, Any]) -> bool:
    """Whether the command takes every place, name and date the goal gave."""

    if command.side_effect.is_write or not command.params:
        return False
    mapping = param_map(command, requests, inputs)
    free = {p.name: option_labels(p) for p in command.params if p.name not in mapping.values()}
    dated = any(p.ty.get("format") == "date" or any(re.fullmatch(r"\d{4}-\d{2}", str(v))
                                                   for v in p.ty.get("enum") or ()) for p in command.params)
    wanted = 0
    for key, value in inputs.items():
        if key in FILTERABLE:
            continue
        wanted += 1
        if key in mapping or is_iso_date(value) and dated or value == 1:  # one of a thing is the usual default
            continue
        name = next((n for n, labels in free.items() if any(labelled(v, value) for v in labels.values())), None)
        if name is None:
            return False
        free.pop(name)
    return wanted > 0


def _reads_no_fields(command: Capability) -> bool:
    items = (command.output.schema_.get("properties") or {}).get("items") or {}
    return items.get("type") == "array" and not (items.get("items") or {}).get("properties")


def args_for(command: Capability, requests: Sequence[CapturedRequest],
             inputs: Mapping[str, Any]) -> dict[str, Any] | None:
    """The values this command was taught with, by parameter; None when one is unknown.

    A value the goal did not give is the one the page's own request carried.
    """

    mapping = param_map(command, requests, inputs)
    args = {param: inputs[key] for key, param in mapping.items() if key in inputs}
    for param in command.params:
        if param.source_policy is SourcePolicy.PAGE_OPTION or (param.required and param.name not in args):
            sent = _sent(command, param.name, requests)
            if sent is not None:
                args[param.name] = sent
    missing = [p for p in command.params if p.required and p.name not in args]
    if missing or any(is_credential_name(p.name) for p in command.params):
        return None
    return args


def _sent(command: Capability, name: str, requests: Sequence[CapturedRequest]) -> Any:
    """What the page's own request put in this query parameter, as the parameter's type."""

    binding = command.binding
    if not isinstance(binding, HttpBinding):
        return None
    param = next(p for p in command.params if p.name == name)
    keys = [r.key for r in param.maps_to if isinstance(r, QueryParam) and r.encoding.kind in ("raw", "date")
            and r.encoding.format in (None, "%Y-%m-%d")]
    path = path_template(binding.url.split("?")[0].replace("{", "").replace("}", ""))
    for request in reversed(requests):
        parts = urlsplit(request.url)
        if path_template(request.url.split("?")[0]) != path:
            continue
        for key, value in parse_qsl(parts.query):
            if key in keys:
                return int(value) if param.ty.get("type") == "integer" and value.isdigit() else value
    return None


def result_rows(command: Capability, requests: Sequence[CapturedRequest]) -> int | None:
    """How many items the taught run's answer listed."""

    binding = command.binding
    if not isinstance(binding, HttpBinding):
        return None
    wanted = path_template(binding.url.split("?")[0].replace("{", "").replace("}", ""))
    for request in reversed(requests):
        if path_template(request.url.split("?")[0]) != wanted or not request.response_body:
            continue
        try:
            data = json.loads(request.response_body)
        except ValueError:
            return None
        if isinstance(data, list):
            return len(data)
        lists = [v for v in data.values() if isinstance(v, list)] if isinstance(data, dict) else []
        return len(lists[0]) if len(lists) == 1 else None
    return None


def varied(args: Mapping[str, Any], keep: Collection[str] = ()) -> dict[str, Any] | None:
    """The same inputs with one date a day later or one count raised, for a second run."""

    changed = dict(args)
    for name, value in args.items():
        if name in keep:
            continue
        if is_iso_date(value):
            changed[name] = (date.fromisoformat(value) + timedelta(days=1)).isoformat()
            return changed
    for name, value in args.items():
        if name not in keep and isinstance(value, int) and not isinstance(value, bool) and value < 100:
            changed[name] = value + 1
            return changed
    return None


__all__ = ["FILTERABLE", "ExploreLimits", "HydraExplorer", "args_for", "covers", "result_rows", "takes", "varied"]
