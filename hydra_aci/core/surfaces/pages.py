"""Page reads for the first Hydra's data verbs (§25.3): one page as text, links and tables.

Why here and not in the core: the core gives callers typed commands; these old
tools return the page itself. A read goes as a caller may go (§20.5.6): under
Hydra's agent identity with no cookie or sign-in of the person's, to sites the
person granted, redirects included, never to a private address they did not
open, and a walk over many pages obeys the site's robots and AI-use rules
(§16.2). A wall is reported, never worked around. The text is returned as data:
no plan or model of Hydra's reads it.
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

from ...data.document_pipeline import UnsupportedDocumentType, convert_document
from ...data.fetch_ladder import _HTMLToMarkdown
from ...data.provenance import make_provenance
from ..access.archive import ArchivedCopy
from ..access.walls import inspect_response
from ..api import Hydra
from ..net.addresses import AllowList
from ..net.egress import HttpEgress
from ..ports import EgressError, EgressRefused, FetchRequest, FetchResponse
from ..schema import (ActionSummary, Caller, Evidence, Grant, Observation, Rung, SourceRef, TaskRecord,
                      TaskState, origin_of, site_key)
from ..store.clock import UuidIds

__all__ = ["Page", "PageReads", "PageRefused"]

_MAX_BYTES = 5_000_000
_MAX_CHARS = 200_000  # of each rendering
_ACCEPT = "text/html,application/xhtml+xml,text/*;q=0.9,application/json;q=0.8,*/*;q=0.5"
_SITEMAPS = 5  # sitemap files read per site
_SITEMAP_URLS = 5_000
_LOC = re.compile(r"<loc>\s*([^<]+?)\s*</loc>", re.I)
_NOT_PAGES = re.compile(r"\.(?:png|jpe?g|gif|webp|svg|ico|css|js|mjs|woff2?|ttf|mp[34]|webm|avi|mov|zip|gz|tar|exe|"
                        r"dmg|apk|iso)$", re.I)


class PageRefused(Exception):
    """A page was not read: the code, and why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Prose(_HTMLToMarkdown):
    """The page's own words: without the site's navigation, side bars and footer."""

    _SKIP_TAGS = _HTMLToMarkdown._SKIP_TAGS | {"nav", "aside", "footer"}


@dataclass(frozen=True)
class Page:
    url: str  # after redirects
    status: int
    content_type: str
    markdown: str
    prose: str
    html: str
    links: tuple[str, ...]
    metadata: dict[str, str]
    tables: tuple[Any, ...]
    fetched_at: datetime
    evidence: str

    def provenance(self) -> dict[str, Any]:
        return make_provenance("static", self.url, status=self.status, engine="hydra-core",
                               now=self.fetched_at.timestamp).as_dict()


def _rendered(response: FetchResponse) -> tuple[str, str, str, str, tuple[str, ...], dict[str, str], tuple[Any, ...]]:
    """``(content type, markdown, prose, html, links, metadata, tables)`` of a fetched body."""

    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    head = response.body[:200].lstrip().lower()
    if "html" in content_type or head.startswith((b"<!doctype html", b"<html")):
        text = response.text()
        full, prose = _HTMLToMarkdown(base_url=response.url), _Prose(base_url=response.url)
        for parser in (full, prose):
            parser.feed(text)
            parser.close()
        links = tuple(dict.fromkeys(full.links))
        return content_type, full.markdown, prose.markdown, text, links, full.page_metadata, tuple(full.tables)
    if content_type.startswith("text/") or content_type.endswith(("json", "xml")) or not content_type:
        text = response.text()
        return content_type, text, text, "", (), {}, ()
    try:
        document = convert_document(response.body, content_type, source_url=response.url)
    except UnsupportedDocumentType:
        raise PageRefused("unsupported", f"{content_type} is not a page or a document this can read") from None
    return content_type, document.markdown, document.text, "", (), {}, document.tables


@dataclass
class PageReads:
    """The page reads of one tool call by one caller: its grant, no cookies, one evidence record a page."""

    hydra: Hydra
    caller: Caller
    grant: Grant
    allow: AllowList
    tool: str
    resolve: Callable[[str, str], str]  # an argument -> the full address on a granted site, or a refusal
    requests: int = 0
    evidence: list[str] = field(default_factory=list)
    _task: str = ""

    def __post_init__(self) -> None:
        rates = self.hydra.kernel.rates
        self._pages = HttpEgress(allow=self.allow, limiter=rates)
        self._walk = HttpEgress(allow=self.allow, limiter=rates, crawl=True)  # robots and AI-use rules

    @property
    def archive_egress(self) -> HttpEgress:
        """For the public archive: the same address and rate rules."""

        return self._pages

    async def keep_copy(self, url: str, copy: ArchivedCopy) -> str:
        """The text of an archived copy of ``url``, recorded with its capture date."""

        markdown = _rendered(replace(copy.response, url=url))[1]  # links resolve against the page, not the archive
        await self._record(copy.response, datetime.now(timezone.utc), archived_at=copy.captured_at)
        return markdown[:_MAX_CHARS]

    async def __aenter__(self) -> PageReads:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._pages.aclose()
        await self._walk.aclose()

    def allows(self, url: str) -> bool:
        try:
            return self.grant.site(site_key(url)) is not None
        except ValueError:  # mailto:, javascript: and the like
            return False

    async def _fetch(self, url: str, *, walk: bool) -> FetchResponse:
        egress = self._walk if walk else self._pages
        self.requests += 1
        try:
            return await egress.fetch(FetchRequest(url=url, headers={"Accept": _ACCEPT}, max_bytes=_MAX_BYTES))
        except EgressRefused as error:
            raise PageRefused("refused_url", f"{url}: {error}") from None
        except EgressError as error:
            raise PageRefused("unreachable", f"{url}: {error}") from None

    async def read(self, value: str, *, field_name: str = "target", walk: bool = False) -> Page:
        """One page of a granted site; ``walk``: part of a walk over many pages."""

        url = self.resolve(value, field_name)
        response = await self._fetch(url, walk=walk)
        for hop in (*response.redirects, response.url):
            if not self.allows(hop):
                raise PageRefused("not_granted", f"{url} redirects to {origin_of(hop)}, which the person has not "
                                  "granted to this caller")
        now = datetime.now(timezone.utc)
        wall = inspect_response(response, url, now=now)
        if wall is not None:
            raise PageRefused("blocked", f"{url}: {wall.reason}; Hydra does not work around it")
        if response.status >= 400:
            raise PageRefused("http_error", f"{url} answered {response.status}")
        content_type, markdown, prose, markup, links, metadata, tables = _rendered(response)
        evidence = await self._record(response, now)
        return Page(url=response.url, status=response.status, content_type=content_type,
                    markdown=markdown[:_MAX_CHARS], prose=prose[:_MAX_CHARS], html=markup[:_MAX_CHARS], links=links,
                    metadata=metadata, tables=tables, fetched_at=now, evidence=evidence)

    async def sitemap(self, seed: str) -> list[str]:
        """Addresses the site's own sitemaps list: robots.txt's, else /sitemap.xml."""

        origin = origin_of(seed)
        queue: list[str] = []
        try:
            robots = await self._fetch(origin + "/robots.txt", walk=False)
            if robots.status == 200:
                queue += [line.split(":", 1)[1].strip() for line in robots.text().splitlines()
                          if line.lower().startswith("sitemap:")]
        except PageRefused:
            pass
        queue = queue or [origin + "/sitemap.xml"]
        found: list[str] = []
        read = 0
        while queue and read < _SITEMAPS and len(found) < _SITEMAP_URLS:
            url = urljoin(origin + "/", queue.pop(0))
            if not self.allows(url):
                continue
            read += 1
            try:
                response = await self._fetch(url, walk=True)
            except PageRefused:
                continue
            if response.status != 200 or not all(self.allows(h) for h in (*response.redirects, response.url)):
                continue
            text = response.text()
            listed = [html.unescape(found_url) for found_url in _LOC.findall(text)]
            if "<sitemapindex" in text.lower():
                queue += listed
            else:
                found += listed
        return found[:_SITEMAP_URLS]

    async def _record(self, response: FetchResponse, at: datetime, *, archived_at: datetime | None = None) -> str:
        """What this caller was given, kept in the person's record (§20.5.6)."""

        ids = UuidIds()
        if not self._task:
            self._task = ids.new_id("task")
            await self.hydra.store.put_task(TaskRecord(
                id=self._task, goal=f"{self.tool}: {response.url}"[:2000], asked_by=self.caller, attended=False,
                state=TaskState.DONE, created_at=at, updated_at=at))
        evidence = Evidence(
            id=ids.new_id("ev"), node=self._task, step=len(self.evidence), at=at, read_at=at, rung=Rung.L1,
            action=ActionSummary(verb="read", description=self.tool),
            observed=Observation(kind="page", status=response.status,
                                 value={"sha256": hashlib.sha256(response.body).hexdigest(),
                                        "bytes": len(response.body)}),
            source=SourceRef(url=response.url, archived_at=archived_at))
        await self.hydra.store.append_evidence(self._task, evidence)
        self.evidence.append(evidence.id)
        return evidence.id


def normal(url: str) -> str:
    """One page's key in a walk: no fragment, no trailing slash."""

    return urldefrag(url)[0].rstrip("/")


def is_page(url: str) -> bool:
    """A web address worth walking to: not an image, style sheet, script or archive."""

    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and not _NOT_PAGES.search(parts.path)
