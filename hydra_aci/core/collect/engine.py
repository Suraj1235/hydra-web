"""Intelligent collection (§14.6.3, §14.6.4): every record of a kind a site holds, typed and sourced.

Why one engine instead of a scraper and a crawler: it walks only pages that serve
the request, reads each through the most exact form the site offers, learns one
reader per page shape so no further page needs a model, and says "complete" only
when the site's own links ran out. A second run re-reads what may have changed
and reports what did.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from ..execute.remote import ApiRungs
from ..execute.tables import ColumnType, from_records
from ..model.extractor import QuarantinedExtractor
from ..model.providers import BaseProvider
from ..net.robots import parse_content_usage
from ..ports import EgressError, EgressRefused, FetchRequest, FetchResponse
from ..resolve.htmlpage import singular, slug
from ..resolve.pages import PAGE_SPEC
from ..resolve.walls import detect_wall, shell_reason
from ..safety.vault import Vault, protect_goal
from ..schema import (ActionSummary, Evidence, FreshnessClass, HttpBinding, IdentityMode, Method, Rung, SourceRef,
                      TimedValue, Trust, origin_of, redact_text)
from ..schema.base import thaw_json
from .fields import Field, Spec, coerce, key_for, understand
from .sources import RANK, Link, Page, RecordSet, read

__all__ = ["Collection", "Collector"]

logger = logging.getLogger("hydra_aci.core.collect")

MAX_PAGES = 200  # list pages; a collection asked for by name is larger than a walk inside a goal (§14.6.3)
MAX_DETAILS = 2_000
MAX_SECONDS = 1_500.0
MAX_BYTES = 64 * 1024 * 1024
HUB_PROBES = 12
PROSE_CALLS = 100
DETAIL_MAX_AGE_S = 24 * 3600.0
_VOLATILE = re.compile(r"price|stock|avail|status|seats|balance|amount|total|fee|rate", re.I)
_NAMING = ("name", "title", "text", "quote")


class _Stop(Exception):
    """Why a page could not be read."""


@dataclass
class _Row:
    key: str
    values: dict[str, Any]
    sources: dict[str, str]
    read_at: dict[str, datetime]
    link: str = ""
    listed: str = ""  # a digest of what the list page showed


@dataclass
class Collection:
    status: str  # "complete" or "partial"
    reason: str
    entity: str
    fields: list[str]
    rows: list[dict[str, Any]]
    changes: dict[str, list[str]] | None  # against the last run; None on a first run
    source: str
    requests: int
    reused: int  # pages answered from the last run without reading them again
    model_calls: int
    seconds: float
    text: str = ""  # the main text of the page asked for, kept only for a one-page read

    def to_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "count": len(self.rows)}


@dataclass
class _Run:
    spec: Spec
    job: str
    site: str
    origin: str
    started: float
    cache: dict[str, dict[str, Any]]
    seen: dict[str, tuple[Page, datetime, str]] = field(default_factory=dict)  # url -> page, read time, evidence
    fresh: dict[str, dict[str, Any]] = field(default_factory=dict)  # cache entries to keep
    readers: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)  # shape -> field -> key
    rows: dict[str, _Row] = field(default_factory=dict)
    requests: int = 0
    reused: int = 0
    bytes: int = 0
    model_calls: int = 0
    reasons: list[str] = field(default_factory=list)
    kinds: list[str] = field(default_factory=list)
    render: bool = False
    page_only: bool = False
    text: str = ""


def _words(text: str) -> set[str]:
    return {singular(w) for w in re.findall(r"[a-z]{3,}", text.lower())}


#: Files a walk never fetches: they hold no records.
_ASSETS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".css", ".js", ".woff", ".woff2", ".mp4",
           ".mp3", ".zip", ".exe", ".dmg")


def _family(url: str) -> str:
    """The path (or query key) sibling pages share: ``/category/`` for ``/category/kettles``."""

    parts = urlsplit(url)
    query = parse_qsl(parts.query)
    if query:
        return f"{parts.path}?{query[0][0]}"
    head = parts.path.rstrip("/").removesuffix("/index.html").rsplit("/", 1)[0]
    return head + "/" if head else ""


def _class_of(name: str) -> FreshnessClass:
    if re.search(r"stock|avail|seats", name, re.I):
        return FreshnessClass.LIVE_INVENTORY
    if re.search(r"price|cost|fee|fare|rate", name, re.I):
        return FreshnessClass.PRICE
    if re.search(r"balance|status|amount|total", name, re.I):
        return FreshnessClass.BALANCE_STATUS
    if re.search(r"date|time|due|when", name, re.I):
        return FreshnessClass.SCHEDULE
    return FreshnessClass.SLOW_RECORD


def _stated(value: Any, text: str) -> bool:
    """The quarantined call's answer is kept only if the page's own text states it."""

    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return any(float(n.replace(",", "")) == float(value) for n in re.findall(r"\d+(?:,\d{3})*(?:\.\d+)?", text))
    if isinstance(value, list):
        return bool(value) and all(_stated(v, text) for v in value)
    return bool(str(value).strip()) and str(value).strip().casefold() in text.casefold()


class Collector:
    """Collects over the one egress and keeps rows in the one store."""

    def __init__(self, *, egress: Any, store: Any, clock: Any, model: Any = None, sessions: Any = None,
                 browser: Any = None, interval_s: float = 1.0,
                 explore: Callable[[str], Awaitable[Any]] | None = None) -> None:
        self.egress, self.store, self.clock, self.model = egress, store, clock, model
        self.sessions, self.browser, self.interval_s, self.explore = sessions, browser, interval_s, explore
        self._last: dict[str, float] = {}
        self._api: HttpBinding | None = None
        self._answers: dict[str, FetchResponse] = {}

    # -- one page ----------------------------------------------------------------

    async def _pace(self, host: str) -> None:
        wait = self._last.get(host, -1e9) + self.interval_s - self.clock.monotonic()
        if wait > 0:
            await self.clock.sleep(wait)
        self._last[host] = self.clock.monotonic()

    async def _page(self, run: _Run, url: str) -> tuple[Page, datetime, str]:
        """``(page, read time, evidence id)``; a page is fetched once per run."""

        if url in run.seen:
            return run.seen[url]
        if origin_of(url) != run.origin:
            raise _Stop("a link leaves the site")
        if not await self.egress.robots.allowed(url):
            raise _Stop("robots rules or the site's AI preferences disallow a page")
        cached = run.cache.get(url)
        if run.render:
            page, body_hash, headers = await self._rendered(run, url), "", {}
        else:
            response = await self._fetch(run, url, cached)
            headers = {k.lower(): v for k, v in response.headers.items()}
            if response.status == 304 and cached:
                page, body_hash = Page.from_dict(cached["page"]), cached["hash"]
                run.reused += 1
            else:
                body_hash = hashlib.sha256(response.body).hexdigest()
                if cached and cached["hash"] == body_hash:
                    page = Page.from_dict(cached["page"])
                else:
                    page = read(response.url, response.text(), headers.get("content-type", ""), headers)
                    self._api_next(page, response)
                    if "<script" in response.text() and shell_reason(response.text(), page.text) and self.browser \
                            and not any(len(s.records) > 1 for s in page.sets):
                        run.render = True
                        page = await self._rendered(run, url)
        now = self.clock.now()
        evidence = await self._cite(run, url, now)
        run.seen[url] = (page, now, evidence)
        run.fresh[url] = {"page": page.to_dict(), "hash": body_hash, "at": now.timestamp(),
                          "etag": headers.get("etag") or (cached or {}).get("etag", ""),
                          "modified": headers.get("last-modified") or (cached or {}).get("modified", "")}
        return run.seen[url]

    async def _fetch(self, run: _Run, url: str, cached: Mapping[str, Any] | None) -> FetchResponse:
        headers = {"accept": "text/html,application/json;q=0.9,*/*;q=0.5"}
        if cached and cached.get("etag"):
            headers["if-none-match"] = cached["etag"]
        if cached and cached.get("modified"):
            headers["if-modified-since"] = cached["modified"]
        handle = self.sessions.handle_at(url) if self.sessions is not None else None
        request = FetchRequest(url=url, headers=headers, credential=handle,
                               identity=IdentityMode.PERSON_SESSION if handle else IdentityMode.AGENT)
        for attempt in (1, 2):
            await self._pace(urlsplit(url).netloc)
            run.requests += 1
            try:
                response = await self.egress.fetch(request)
            except (EgressError, EgressRefused) as error:
                raise _Stop(f"a page failed: {error}") from None
            if response.status != 429 or attempt == 2:
                break
            wait = next((v for k, v in response.headers.items() if k.lower() == "retry-after"), "5")
            if not wait.isdigit() or int(wait) > 30:
                break
            await self.clock.sleep(float(wait))
        run.bytes += len(response.body)
        if response.status == 304 and cached:
            return response
        if origin_of(response.url) != run.origin:
            raise _Stop("a page redirects to another site")
        moved = urlsplit(response.url).path != urlsplit(url).path
        if response.status in (401, 403) or moved and re.search(r"log-?in|sign-?in", urlsplit(response.url).path, re.I):
            raise _Stop("the site asks for a sign-in")
        if response.status == 429:
            raise _Stop("the site is rate limiting")
        wall = detect_wall(response.status, response.headers, html=response.text())
        if wall is not None:
            raise _Stop(f"a wall stopped the walk: {getattr(wall.kind, 'value', wall.kind)}")
        if not 200 <= response.status < 300:
            raise _Stop(f"a page answered {response.status}")
        usage = next((v for k, v in response.headers.items() if k.lower() == "content-usage"), "")
        if parse_content_usage(usage).get("ai-use") is False:
            raise _Stop("the site declines AI use of this content")
        if response.truncated:
            run.reasons.append("a page was too large to read whole")
        self._answers[response.url] = response
        return response

    async def _rendered(self, run: _Run, url: str) -> Page:
        """A page that is only a script shell, read after a browser ran it."""

        await self._pace(urlsplit(url).netloc)
        run.requests += 1
        page = await self.browser.open_page(identity=IdentityMode.AGENT, site=urlsplit(url).netloc)
        try:
            await page.goto(url)
            return read(await page.url(), await page.pw.content(), "text/html")
        finally:
            await page.close()

    def _api_next(self, page: Page, response: FetchResponse) -> None:
        """The next page a published interface declares by cursor or page parameter."""

        binding = self._api
        if page.next or binding is None or binding.pagination is None:
            return
        try:
            data = json.loads(response.body)
        except ValueError:
            return
        number = int(dict(parse_qsl(urlsplit(response.url).query)).get(binding.pagination.cursor_param or "", "1")
                     if binding.pagination.style == "page" else 1)
        step = ApiRungs.next_page(binding, response, data, number, True)
        if step is None:
            return
        target, query = step
        if query:
            parts = urlsplit(response.url)
            page.next = urlunsplit(parts._replace(query=urlencode({**dict(parse_qsl(parts.query)), **query})))
        else:
            page.next = urljoin(response.url, target)

    async def _cite(self, run: _Run, url: str, at: datetime) -> str:
        evidence = Evidence(id=f"collect-{uuid.uuid4().hex}", node="collect", step=0, at=at, read_at=at,
                            rung=Rung.L3 if self._api else Rung.L1,
                            action=ActionSummary(verb="read", description="collect"), source=SourceRef(url=url))
        await self.store.append_evidence(f"collect-{run.job}", evidence)
        return evidence.id

    # -- readers -----------------------------------------------------------------

    def _mapping(self, run: _Run, found: RecordSet) -> dict[str, str]:
        """This shape's reader: learned from its first page, extended when a field first appears."""

        reader = run.readers.setdefault((found.kind, found.signature), {})
        if not run.spec.fields:
            for record in found.records:
                for name in record:
                    if not name.startswith("@"):
                        reader.setdefault(name, name)
        for wanted in run.spec.fields:
            if wanted.name not in reader and (key := key_for(wanted, found.records, run.spec.entity)):
                reader[wanted.name] = key
        return reader

    def _choose(self, run: _Run, page: Page, *, weak: bool = False) -> RecordSet | None:
        """The page's record set that holds the request, or None."""

        learned = [s for s in page.sets if (s.kind, s.signature) in run.readers]
        if learned:
            return max(learned, key=lambda s: len(s.records))
        wanted = run.spec.fields
        best: tuple[tuple[float, ...], RecordSet] | None = None
        for found in page.sets:
            if wanted:
                keys = [key_for(f, found.records, run.spec.entity) for f in wanted]
                covered = len({k for k in keys if k})
                enough = covered >= 1 if weak else covered >= max(min(2, len(wanted)), (len(wanted) + 1) // 2)
            else:
                covered = min(len({k for r in found.records for k in r}), 4)
                enough = len(found.records) >= 2
            score = (covered, len(found.records) >= 2, _words(run.spec.entity) <= _words(found.signature),
                     RANK[found.kind], len(found.records))
            if found.records and enough and (best is None or score > best[0]):
                best = (score, found)
        return best[1] if best else None

    def _take(self, run: _Run, url: str, found: RecordSet, read_at: datetime) -> int:
        """Add one page's rows; how many were new."""

        reader, new = self._mapping(run, found), 0
        on_page: dict[str, int] = {}
        kinds = {f.name: f.type for f in run.spec.fields}
        for record, link in zip(found.records, found.links):
            values = {name: value for name, key in reader.items()
                      if (value := coerce(record.get(key), kinds.get(name, ""))) is not None}
            if not values:
                continue
            naming = next((values[n] for n in (*_NAMING, run.spec.entity) if n in values), None)
            identity = json.dumps([link, naming] if link and naming is not None else [link, values],
                                  sort_keys=True, default=str)
            on_page[identity] = on_page.get(identity, 0) + 1  # a site may list two equal things
            key = hashlib.sha256(f"{identity}#{on_page[identity]}".encode()).hexdigest()[:20]
            if key in run.rows:
                continue
            if len(run.rows) >= MAX_DETAILS * 10:
                run.reasons.append("stopped at the row limit")
                return new
            run.rows[key] = _Row(key, values, dict.fromkeys(values, url), dict.fromkeys(values, read_at), link,
                                 hashlib.sha256(json.dumps(record, sort_keys=True, default=str).encode()).hexdigest())
            new += 1
        if new and found.kind not in run.kinds:
            run.kinds.append(found.kind)
        return new

    # -- the walk ----------------------------------------------------------------

    def _over(self, run: _Run, pages: int, max_pages: int, limit: int | None) -> str:
        if limit is not None and len(run.rows) >= limit:
            return f"stopped at the asked limit of {limit}"
        if pages >= max_pages:
            return f"stopped at the {max_pages}-page limit"
        if self.clock.monotonic() - run.started >= MAX_SECONDS:
            return "stopped at the time limit"
        if run.bytes >= MAX_BYTES:
            return "stopped at the byte limit"
        return ""

    async def _seeds(self, run: _Run, start: str, page: Page, what: str) -> list[str]:
        """Where the list is: the start page, or the pages of the site's own links that hold it."""

        if self._choose(run, page) is not None:
            return [start]
        wanted = _words(what) | _words(" ".join(f.name for f in run.spec.fields))
        links = [link for link in page.links
                 if link.url != start and not urlsplit(link.url).path.lower().endswith(_ASSETS)]
        if not links:
            try:  # the site's own list of its pages
                await self._pace(urlsplit(start).netloc)
                run.requests += 1
                listed = await self.egress.fetch(FetchRequest(url=f"{run.origin}/sitemap.xml"))
                if listed.status == 200:
                    links = [Link(u, "") for u in re.findall(r"<loc>\s*([^<\s]+)", listed.text())
                             if origin_of(u) == run.origin][:500]
            except (EgressError, EgressRefused):
                pass
        ranked = sorted(links, key=lambda link: -len(wanted & _words(f"{link.text} {urlsplit(link.url).path}")))
        best: tuple[tuple[int, int], list[str]] | None = None
        probed: set[str] = set()
        probes = 0
        for link in ranked:
            family = _family(link.url)
            family = "" if family == "/" else family
            if probes >= HUB_PROBES or family and family in probed:
                continue
            probes += 1
            try:
                page, _, _ = await self._page(run, link.url)
            except _Stop:
                continue
            found = self._choose(run, page)
            if found is None:
                continue
            probed.add(family)
            siblings = [other.url for other in links if family and _family(other.url) == family]
            seeds = list(dict.fromkeys([link.url, *siblings]))
            covered = len({key_for(f, found.records, run.spec.entity) for f in run.spec.fields} - {None})
            # the site's main list: the most asked fields, then the most records across its sibling pages
            score = (covered, len(found.records) * len(seeds))
            if best is None or score > best[0]:
                best = (score, seeds)
        return best[1] if best else []

    async def _walk(self, run: _Run, seeds: Sequence[str], max_pages: int, limit: int | None, *, weak: bool) -> None:
        queue: deque[tuple[str, bool]] = deque((url, False) for url in seeds)
        queued, pages = set(seeds), 0
        while queue:
            if stop := self._over(run, pages, max_pages, limit):
                run.reasons.append(stop)
                return
            url, chained = queue.popleft()
            try:
                page, read_at, _ = await self._page(run, url)
            except _Stop as error:
                run.reasons.append(str(error))
                continue
            pages += 1
            found = self._choose(run, page, weak=weak)
            if run.page_only:
                run.text = page.text
                if found is None and page.detail:  # a page about one thing is one record
                    found = RecordSet("markup", "detail", [page.detail], [""])
                page.next = ""
            if found is None:
                if chained:
                    run.reasons.append("a next page held no records")
                continue
            if weak:
                self._mapping(run, found)
            new = self._take(run, url, found, read_at)
            if page.next:
                if origin_of(page.next) != run.origin:
                    run.reasons.append("the next link leaves the site")
                elif not new:
                    run.reasons.append("a page held no new records")
                elif page.next in queued:
                    run.reasons.append("the next link repeats a page")
                else:
                    queued.add(page.next)
                    queue.append((page.next, True))

    # -- list and detail ----------------------------------------------------------

    def _missing(self, run: _Run) -> list[Field]:
        rows = run.rows.values()
        return [f for f in run.spec.fields if not f.optional and sum(f.name in r.values for r in rows) * 2 <= len(run.rows)
                or f.type == "stock" and any(r.values.get(f.name) is False for r in rows)]

    def _merge(self, run: _Run, row: _Row, missing: Sequence[Field], record: Mapping[str, Any], url: str,
               read_at: datetime) -> bool:
        found = False
        for wanted in missing:
            key = key_for(wanted, [record], run.spec.entity)
            value = coerce(record.get(key), wanted.type) if key else None
            if value is None:
                continue
            found = True
            held = row.values.get(wanted.name)
            if held is None or wanted.type == "stock" and isinstance(held, bool) and not isinstance(value, bool):
                row.values[wanted.name], row.sources[wanted.name], row.read_at[wanted.name] = value, url, read_at
        return found

    async def _details(self, run: _Run) -> None:
        missing = self._missing(run)
        linked = [r for r in run.rows.values() if r.link and origin_of(r.link) == run.origin]
        if not missing or not linked:
            return
        for probe in linked[:2]:  # does the record's own page state what the list does not?
            try:
                page, _, _ = await self._page(run, probe.link)
            except _Stop as error:
                run.reasons.append(str(error))
                return
            if any(key_for(f, [page.detail], run.spec.entity) for f in missing):
                break
        else:
            return
        volatile = any(_VOLATILE.search(f.name) for f in missing)
        for index, row in enumerate(linked):
            if index >= MAX_DETAILS or self.clock.monotonic() - run.started >= MAX_SECONDS:
                run.reasons.append(f"detail pages stopped after {index} of {len(linked)}")
                return
            cached = run.cache.get(row.link)
            if (cached and row.link not in run.seen and not volatile and cached.get("listed") == row.listed
                    and self.clock.now().timestamp() - cached["at"] < DETAIL_MAX_AGE_S):
                page, read_at = Page.from_dict(cached["page"]), datetime.fromtimestamp(
                    cached["at"], tz=self.clock.now().tzinfo)
                run.fresh[row.link] = cached
                run.reused += 1
            else:
                try:
                    page, read_at, _ = await self._page(run, row.link)
                except _Stop as error:
                    run.reasons.append(str(error))
                    continue
                run.fresh[row.link]["listed"] = row.listed
            self._merge(run, row, missing, page.detail, row.link, read_at)

    async def _prose(self, run: _Run) -> None:
        """Fields no structure holds, through the quarantined call, checked against the text."""

        if not isinstance(self.model, BaseProvider) or not run.rows:
            return
        absent = [f for f in run.spec.fields if not f.optional and not any(f.name in r.values for r in run.rows.values())]
        extractor, calls = QuarantinedExtractor(self.model), 0
        for row in run.rows.values():
            entry = run.fresh.get(row.link)
            if not entry or not absent:
                continue
            answers = entry.setdefault("prose", dict((run.cache.get(row.link) or {}).get("prose", {}))
                                       if (run.cache.get(row.link) or {}).get("hash") == entry["hash"] else {})
            text = entry["page"]["text"]
            for wanted in absent:
                if wanted.name not in answers:
                    if calls >= PROSE_CALLS:
                        run.reasons.append("stopped reading prose at the call limit")
                        return
                    kind = wanted.type if wanted.type in ("number", "integer", "boolean", "array") else "string"
                    answers[wanted.name] = await extractor.extract(text, {"type": kind}, name=wanted.name)
                    calls += 1
                    run.model_calls += 1
                if (value := answers[wanted.name]) is not None and _stated(value, text):
                    row.values[wanted.name], row.sources[wanted.name] = value, row.link
                    row.read_at[wanted.name] = run.seen[row.link][1] if row.link in run.seen else self.clock.now()

    @staticmethod
    def _typed(run: _Run) -> None:
        rows = list(run.rows.values())
        for wanted in run.spec.fields:
            if wanted.type == "stock" and any(type(r.values.get(wanted.name)) is int for r in rows):
                for row in rows:  # "out of stock" beside counts is a count of none
                    if row.values.get(wanted.name) is False:
                        row.values[wanted.name] = 0
        names = [f.name for f in run.spec.fields if not f.type and f.name not in _NAMING]
        for name in names:
            cells = [r.values.get(name) for r in rows]
            if not any(isinstance(c, str) for c in cells) or any(c is not None and not isinstance(c, str)
                                                                   for c in cells):
                continue
            column = from_records([{name: c} for c in cells]).column(name)
            if column.refused or column.type not in (ColumnType.NUMBER, ColumnType.MONEY):
                continue
            for row, value in zip(rows, column.values):
                if value is not None:
                    row.values[name] = int(value) if value.is_integer() else value

    # -- keeping ------------------------------------------------------------------

    async def _kept(self, table: str, site: str) -> dict[str, dict[str, Any]]:
        rows = await self.store.get_rows(site, table=table)
        return {r["_key"].value: {k: thaw_json(v.value) for k, v in r.items() if k != "_key"} for r in rows}

    async def _keep(self, table: str, site: str, rows: Mapping[str, Mapping[str, Any]], evidence: str, *,
                    complete: bool = False) -> None:
        now = self.clock.now()

        def timed(name: str, value: Any, at: datetime) -> TimedValue:
            return TimedValue(name=name, value=value, class_=_class_of(name), read_at=at, evidence=evidence)

        await self.store.put_rows(
            site, None, [{"_key": timed("_key", key, now), **{n: timed(n, v, now) for n, v in row.items()}}
                         for key, row in rows.items()], table=table, key=("_key",), complete=complete)

    async def _source(self, run: _Run, url: str, what: str) -> str:
        """A published interface or the site's own request that lists all the asked fields, else ``url``."""

        self._api = None
        if self.explore is None or not run.spec.fields:
            return url
        try:
            site = (await self.explore(url)).site
        except Exception as error:  # noqa: BLE001 - discovery is a shortcut; the page itself still reads
            logger.info("discovery failed: %s", type(error).__name__)
            return url
        wanted = _words(run.spec.entity) | _words(what)
        for command in await self.store.capabilities_for_site(site):
            binding = command.binding
            if not (isinstance(binding, HttpBinding) and binding.method is Method.GET and not command.side_effect.is_write
                    and command.trust is Trust.PUBLISHED and PAGE_SPEC not in command.output.schema_
                    and "{" not in binding.url and not any(p.required for p in command.params)
                    and origin_of(binding.url) == run.origin and wanted & _words(f"{command.name} {binding.url}")):
                continue
            names: set[str] = set()
            stack: list[Any] = [command.output.schema_]
            while stack:
                node = stack.pop()
                if isinstance(node, Mapping):
                    names |= set(node.get("properties") or {})
                    stack += node.values()
            record = {slug(n): 1 for n in names}
            if all(key_for(Field(f.name, "", f.aliases), [record], run.spec.entity) for f in run.spec.fields):
                self._api = binding
                return binding.url
        return url

    async def collect(self, what: str, url: str, *, schema: Mapping[str, Any] | None = None,
                      limit: int | None = None, max_pages: int = MAX_PAGES,
                      page_only: bool = False) -> Collection:
        """``page_only`` reads the one page asked for and nothing it links to."""

        started = self.clock.monotonic()
        url = url if "://" in url else f"https://{url}"
        job = hashlib.sha256(json.dumps([url, sorted(_words(what)), schema, page_only], sort_keys=True).encode()).hexdigest()[:16]
        site = origin_of(url)
        spec_table, page_table, row_table = (f"collect-{part}:{job}" for part in ("spec", "pages", "rows"))
        stored = await self._kept(spec_table, site)
        calls = 0
        if stored:
            spec = Spec.from_dict(stored["spec"]["spec"])
        else:
            spec, calls = await understand(what, schema, self.model)
        cache = {key: row["entry"] for key, row in (await self._kept(page_table, site)).items()}
        run = _Run(spec, job, site, site, started, cache, model_calls=calls, page_only=page_only)
        evidence = await self._cite(run, url, self.clock.now())
        await self._keep(spec_table, site, {"spec": {"spec": spec.to_dict()}}, evidence)

        start = await self._source(run, url, what)
        try:
            first, _, _ = await self._page(run, start)
        except _Stop as error:
            run.reasons.append(str(error))
        else:
            seeds = [start] if page_only else await self._seeds(run, start, first, what)
            weak = not seeds
            await self._walk(run, seeds or [start], max_pages, limit, weak=weak)
            if limit is not None and len(run.rows) > limit:
                run.rows = dict(list(run.rows.items())[:limit])
                run.reasons.append(f"stopped at the asked limit of {limit}")
            await self._details(run)
            await self._prose(run)
            self._typed(run)
        if not run.rows and not run.reasons:
            run.reasons.append("no records that hold the asked fields were found")
        found = await self._assemble(run, page_table, row_table, evidence)
        if not page_only:  # the person's list of collections (``hydra ui``); rows stay in the row store
            await self.store.put_routine(f"collection:{job}", {
                "job": job, "what": protect_goal(what, Vault())[0][:2000], "url": redact_text(url), "site": site,
                "table": row_table, "status": found.status, "reason": found.reason[:500], "count": len(found.rows),
                "fields": found.fields, "at": self.clock.now().isoformat()})
        return found

    async def _assemble(self, run: _Run, page_table: str, row_table: str, evidence: str) -> Collection:
        if run.rows and (absent := [f.name for f in run.spec.fields
                                    if not f.optional and not any(f.name in r.values for r in run.rows.values())]):
            run.reasons.append(f"no page stated {', '.join(absent)}")
        reason = "; ".join(dict.fromkeys(run.reasons))
        complete = not reason
        names = [f.name for f in run.spec.fields
                 if not f.optional or any(f.name in r.values for r in run.rows.values())] or list(dict.fromkeys(n for r in run.rows.values() for n in r.values))
        previous = await self._kept(row_table, run.site)
        now = {key: {n: row.values.get(n) for n in names} for key, row in run.rows.items()}
        changes = None
        if previous:
            changes = {"added": [k for k in now if k not in previous],
                       "changed": [k for k in now if k in previous and previous[k] != now[k]],
                       "gone": [k for k in previous if k not in now] if complete else []}
        try:
            if now:
                await self._keep(row_table, run.site, now, evidence, complete=complete)
        except ValueError as error:  # the store refuses anything that looks like a secret
            reason = f"{reason}; rows not kept: {error}".strip("; ")
        for url, entry in run.fresh.items():
            try:
                await self._keep(page_table, run.site, {url: {"entry": entry}}, evidence)
            except ValueError:
                continue  # such a page is read again next time
        rows = [{"key": row.key, "values": {n: row.values.get(n) for n in names},
                 "sources": {n: row.sources[n] for n in names if n in row.sources},
                 "read_at": {n: row.read_at[n].isoformat() for n in names if n in row.read_at}}
                for row in run.rows.values()]
        return Collection("complete" if complete else "partial", reason, run.spec.entity, names, rows, changes,
                          "+".join(run.kinds), run.requests, run.reused, run.model_calls,
                          round(self.clock.monotonic() - run.started, 2), run.text)
