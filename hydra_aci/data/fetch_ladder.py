"""
hydra_aci.data.fetch_ladder — the structured-first fetch ladder (Task 13).

``HydraSDK.scrape``/``extract``/``map``/``crawl`` are, today, browser-first:
every call launches a full Playwright page even when the target is a plain
server-rendered HTML page or a JSON API the SDK already knows how to call
structurally. That is the single biggest efficiency/speed gap versus
Firecrawl (browser_launched=False for its scrape/extract) and Crawl4AI.

``FetchLadder.fetch`` resolves a URL's content by trying, IN THIS ORDER,
stopping at the first rung that succeeds:

    1. CACHE            — a fresh, verified Head 8 content snapshot. Zero
       network, zero browser.
    2. DISCOVERED-API   — a structured API endpoint already known to Head 1
       scout / the capability registry that yields the wanted data (JSON),
       with NO browser and (for ``extract``) no LLM call needed.
    3. STATIC HTTP       — a cheap ``httpx`` GET. If the response is real
       server-rendered HTML (not a JS-only shell), it is converted to
       markdown + links + metadata WITHOUT a browser.
    4. BROWSER            — the last resort: a full Playwright page via
       ``HydraSDK._with_page`` (rendering + Head 2 AXTree compile), or
       ``run_probe_loop`` when the page's data arrives over observed XHR.

Every rung is required to return a ``FetchResult`` (or ``None`` to fall
through to the next rung) and to tag its result with a
``hydra_aci.data.provenance.Provenance`` record so callers and Track C's
independent verifiers can confirm which rung actually served the content
— this is the contract that makes "browser_launched=False when possible"
a measurable, not asserted, property.

Wave 1 (this module): the api/static/browser rungs are real:

    - ``_from_api``/``_from_static`` share ONE plain HTTP GET per
      ``fetch()`` call (via a private per-call cache) so a page that turns
      out not to be JSON is not fetched twice and does not double-charge
      the per-domain rate limiter. Both honor
      ``hydra_aci.compliance.RobotsPolicy``/``RateLimiter`` and go through
      ``hydra_aci.egress.EgressPolicy`` (the same SSRF-safe pinned-DNS
      request path used elsewhere in the codebase) rather than a bare
      ``httpx.AsyncClient``.
    - ``_from_api`` wins when the response's ``Content-Type`` is JSON —
      the direct "hit a discovered/known JSON endpoint" structured-first
      win. It does not (yet) perform Head-1-scout-driven discovery of an
      *alternate* API for a non-API page; that is a documented deferral
      (see the module docstring above the class).
    - ``_from_static`` wins when the response is real HTML and
      ``_looks_like_spa`` says it is not a JS-only shell; the HTML is
      converted to markdown + absolute links + title/description using a
      small stdlib ``html.parser`` based converter (no new dependency).
    - ``_from_browser`` is the unconditional last resort: it drives a real
      Playwright page via ``sdk._with_page`` + Head 2's
      ``AXTreeCompiler.compile_tree``/``to_markdown`` — the exact same
      composition ``HydraSDK.scrape`` already uses — so it never falls
      through itself; any failure propagates instead of being swallowed,
      since there is no further rung to fall back to.
    - ``_from_cache`` stays conservative: it only serves a Head 8
      ``get_content_snapshot`` when ``sdk.freshness_checker`` is configured
      AND a live ``check_liveness`` re-probe actually confirms freshness —
      never the cache's own stored fingerprint/age alone. Absent a
      configured freshness checker (the default for a bare ``HydraSDK()``),
      this rung always falls through, which is the safe direction.

Wave 2 (Task 13b): ``HydraSDK._cache_scrape_snapshot`` now POPULATES the
Head 8 content snapshot ``_from_cache`` reads, on every genuine (non-cache)
``"static"`` hit produced by ``HydraSDK._fetch_document_via_ladder`` — so a
repeat ``scrape()``/``extract()`` of the same URL actually hits this rung
instead of it being real-but-permanently-cold.

``"replay"`` was considered for this rung (``HydraSDK._try_replay_fast_path``)
and deliberately NOT wired in: that method replays a *goal-driven action
sequence* (``execute()``'s domain) and returns an execution-trace-shaped
result (``steps``/``trace``/``verification``), which has no honest mapping
onto this ladder's ``FetchResult`` contract (``markdown`` prose or
schema-shaped ``data``) — there is no schema-conformant "data" or
document-shaped "markdown" a replayed click-sequence naturally produces.
Wiring it in here would mean either fabricating a shape or silently
dropping ``want``/``schema``, neither of which is safe.
``HydraSDK.execute()`` already calls ``_try_replay_fast_path`` directly —
that remains the one real, live wiring point for replay. This ladder never
advertises or produces ``method="replay"``.

WHICH ENTRYPOINT PRODUCTION ACTUALLY USES (measured 2026-08-16, by grep over
the whole package). ``fetch()`` — the four-rung ladder described above — has
**no production caller**. Every real read enters through one of the two
narrower siblings:

    fetch_document()   action_executor.py (`_web_read`, `_harvest_paginated`),
                       orchestrator.py (browserless rescue + its one hop,
                       `_fetch_document_via_ladder`), sdk.py
                       (`_direct_structured_fetch`), runtime/target_resolver.py
                       (grounding)
    fetch_structured() orchestrator.py (api fallback for a wall), sdk.py

``fetch()`` is called only from tests. Two consequences worth stating rather
than leaving to be rediscovered:

  * ``_from_browser`` — "rung 4, the unconditional last resort" above — does
    not run in production. The browser is still reached, but by
    ``sdk.mount``/``navigate``, never by this ladder. The rung is kept because
    ``fetch()`` is public API and because the escalation it completes is real;
    it is NOT kept because anything ships through it.
  * ``_reader_proxy_should_decline`` is therefore INERT in production: it is
    gated on ``_shared["browser_rung_follows"]``, which only ``fetch()`` sets.
    The R03 failure it documents (4,930 chars of chrome served as a read) is
    live on every production read. Enabling it for ``fetch_document`` was
    considered and REJECTED: the proxy exists precisely to render JS (see
    ``_from_reader_proxy``'s own docstring), so declining every page the static
    rung called a shell would suppress a rung that returns real content —
    a capability regression traded for a narrower one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import mimetypes
import os
import pathlib
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

from .document_pipeline import UnsupportedDocumentType, convert_document, printable_ratio
from .provenance import Provenance, status_is_servable
from .table_model import Table, names_a_delimited_file

logger = logging.getLogger("hydra_aci.data.fetch_ladder")

#: Byte cap for the static rung's GET. Sized for real documents rather than for
#: pages: reports and filings routinely run past the 2 MB default, and since the
#: cap is applied to a body httpx has already read in full it costs nothing to
#: raise. See ``_fetch_raw_uncached``.
_MAX_DOCUMENT_BYTES = 32_000_000

#: DOC-43, and the bound is stated rather than implied. The rung above raises
#: the size cap to 32 MB precisely because it expects large documents, and a
#: large document is exactly what a slow host takes a long time to serve -- but
#: httpx's ``timeout`` bounds the gap between two chunks, not the request, so
#: until this existed a host trickling bytes could hold this GET open for as
#: long as it chose (MEASURED: 61.3s against a nominal 10.0s, and that was only
#: thirty chunks).
#:
#: 90s is 32 MB at ~360 KB/s -- slower than any host in the corpus and still a
#: number a human can defend. It matches ``DOCUMENT_ADAPTER_TIMEOUT_SECONDS``,
#: which bounds the CONVERSION of the same bytes, so the two halves of "read a
#: document" have one budget between them rather than two unrelated guesses.
_DOCUMENT_TOTAL_TIMEOUT_SECONDS = 90.0

#: What the local-file rung (``_from_local_file``) is allowed to read off disk.
#: See ``FetchLadder._local_read_is_permitted`` for why this is an allowlist and
#: not a denylist -- the short version is that ``fetch()`` also receives URLs
#: harvested from a page, and a hostile page must not be able to name
#: ``file:///…/.secrets.env``. Every entry here is a format this ladder can
#: actually parse, which is exactly the capability users ask for.
_LOCAL_READABLE_SUFFIXES = frozenset(
    {
        ".pdf", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt",
        ".odt", ".ods", ".odp", ".rtf", ".epub",
        ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv",
        ".json", ".xml", ".html", ".htm",
    }
)

#: ITEM 59 -- the ``Provenance.engine`` label rung 0 answers with.
#:
#: Every other rung already says which one it is (``method="cache"``/``"api"``/
#: ``"static"``/``"reader_proxy"``/``"browser"``), but the local rung reuses the
#: shared ``_document_result``/``_structured_text_result`` builders and so came
#: back stamped ``engine="httpx", status=200`` -- an HTTP round-trip that never
#: happened, for bytes read off the disk. ``method`` stays ``"static"`` because
#: its TIER is right (browserless, no LLM, and ``tier_for_method`` ranks it
#: there); ``engine`` is the field whose documented job is naming "the mechanism
#: used WITHIN the method", so ``(method, engine)`` distinguishes all six rungs
#: without a second, parallel field. Before this, ``sdk.py`` had to consult
#: ``metadata["local_file"]`` to tell a disk read from a network one.
_LOCAL_FILE_ENGINE = "local-file"


@dataclass
class _LocalFileResponse:
    """The response shape the document/text branches already consume, over
    bytes that came off the disk instead of off the wire.

    Reusing the existing branches -- rather than a second local-only parser --
    is the point: a local PDF gets the identical printable-ratio guard, the
    identical truncation disclosure and the identical metadata a fetched one
    does.
    """

    body: bytes
    url: str
    truncated: bool = False
    status_code: int = 200
    headers: Dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

#: Below this many characters of extracted visible text (script/style
#: excluded), a page is treated as a JS-only SPA shell rather than real
#: server-rendered content. See ``FetchLadder._looks_like_spa``.
_SPA_TEXT_THRESHOLD = 25

#: What a page SAYS when it is refusing rather than answering. A soft block is a
#: 200 by design -- the server would rather show a human a page than return an
#: error -- so the status gate (`provenance.status_is_servable`) cannot see it.
#:
#: Deliberately NOT reusing `auth/sessions.py`'s refusal list: that one is about
#: a LOGIN outcome ("invalid password", "session expired") and dragging it into
#: the data plane would refuse pages that merely failed to authenticate.
_SOFT_BLOCK_PHRASES = (
    "access denied",
    "you have been blocked",
    "attention required",
    "verify you are human",
    "are you a robot",
    "unusual traffic",
    "pardon our interruption",
    "request unsuccessful",
    "your request has been blocked",
    "enable javascript and cookies to continue",
    # MEASURED, not imagined. The first version of this list was written from
    # memory and missed the dominant real blocker outright: both g2.com (403,
    # 1,704 bytes) and wine.com (403, 768 bytes) serve DataDome's interstitial,
    # and its entire visible text is 43 characters --
    #
    #     'Please enable JS and disable any ad blocker'
    #
    # -- which none of the phrases above matches. `_looks_like_spa` rule 3
    # already targets "please enable JavaScript", but only inside <noscript>,
    # and DataDome does not use one; this completes that intent for the visible
    # text of a content-light page.
    "enable js",
    "disable any ad blocker",
)

#: A refusal phrase alone is not a block -- a page ABOUT access control contains
#: one. This is the module's own existing idiom, the same pairing rule 3 of
#: `_looks_like_spa` already uses ("data-reactroot" ... and len(visible) < 400):
#: a signal PLUS a content-light page. Above this, the page has real content and
#: is an article that mentions the phrase.
_SOFT_BLOCK_MAX_VISIBLE = 400

#: Bug #4(a): a page can have plenty of surrounding chrome (nav/footer) and
#: still be an AJAX-loading shell whose actual content never arrived -- the
#: bare visible-text-length check above does not catch that. These two
#: signals are checked in combination: an element bearing an id/class that
#: IS (exactly, as a whole token) a loading/spinner marker -- e.g.
#: ``id="loading"`` (quotes.toscrape.com/scroll, scrapethissite.com/pages/
#: ajax-javascript both use exactly this) or ``class="spinner-border"`` --
#: together with a designated data-mount container (``<div class="quotes">
#: </div>``, ``<tbody id="table-body"></tbody>``) that is completely empty.
_LOADING_MARKER_TOKENS = frozenset({"loading", "spinner", "spinner-border", "loader"})
_ATTR_VALUE_RE = re.compile(r'(?:\bid|\bclass)\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)
_EMPTY_CONTAINER_RE = re.compile(
    r'<([a-zA-Z][\w-]*)\b[^>]*\b(?:id|class)\s*=\s*["\']([^"\']*)["\'][^>]*>\s*</\1\s*>',
    re.IGNORECASE,
)
_DATA_CONTAINER_MARKERS = (
    "quote", "result", "item", "list", "table-body", "card", "data", "grid", "record", "row",
)

#: Bug #4(b): bounded (capped) wait, in milliseconds, the browser rung gives
#: a JS-delayed page (e.g. quotes.toscrape.com/js-delayed/, whose artificial
#: delay is a documented 10s ``setTimeout``) to render past a bare
#: boilerplate shell before extraction. See ``wait_for_rendered_content``.
_BROWSER_RENDER_WAIT_TIMEOUT_MS = 10_000
#: The body's visible-text length the wait polls for -- comfortably more
#: than a bare shell (quotes.toscrape.com's undelayed boilerplate shell is
#: ~579 chars per the bug report), so a genuinely rendered page reliably
#: clears it while a still-loading shell does not.
_RENDERED_TEXT_MIN_LENGTH = 700

#: Bound, in milliseconds, for the GOAL-VALUE settle (``wait_for_goal_value``).
#: MEASURED live on ticketmaster.com event pages, three samples, 2026-08-12:
#: ``networkidle`` fired at 3.7s / 7.3s / never, and the body's visible text
#: passed ``_RENDERED_TEXT_MIN_LENGTH`` within ~1s of the navigation -- while the
#: first ticket PRICE appeared in that text at 26.1s / 16.2s / (page in
#: maintenance).  Both existing settle signals were therefore satisfied 9-19s
#: before the value the goal asked for existed on the page, so the AXTree was
#: compiled over a page that genuinely had no price and no extractor downstream
#: could have found one.
_GOAL_VALUE_WAIT_TIMEOUT_MS = 20_000
#: Poll interval for that wait. Half a second is far below the 9-19s gap it
#: closes, and a poll is one ``page.evaluate`` of the body's innerText.
_GOAL_VALUE_POLL_MS = 500
#: The single expression used to read a page's visible text. Named so the wait
#: has exactly one way to ask, and so a test double can recognise it.
PAGE_TEXT_JS = "() => ((document.body && document.body.innerText) || '')"


async def wait_for_goal_value(
    page: Any,
    goal: str,
    *,
    timeout_ms: int = _GOAL_VALUE_WAIT_TIMEOUT_MS,
    poll_ms: int = _GOAL_VALUE_POLL_MS,
) -> bool:
    """Bounded wait for the VALUE KIND(s) *goal* implies to appear in the page.

    ``wait_for_rendered_content`` asks "has this page rendered past a bare
    shell", and ``networkidle`` asks "has the network gone quiet". Neither asks
    the only question a value read actually cares about: *is the thing I was
    sent for here yet.* A heavy SPA satisfies both signals with a hydrated
    chrome-and-nav shell and then streams the answer in seconds later, so the
    page is declared settled while the value is still absent.

    The kinds come from :func:`hydra_aci.text_scoring.goal_value_types` and the
    shapes from ``VALUE_PATTERNS`` -- the same owner every other value-aware
    mechanism in the codebase reads, so a kind added there is waited for here
    with no second table to keep in step.

    Waits for EVERY implied kind, not the first: ``retain_value_lines`` keeps one
    line per implied kind because a goal that asks for a price *and* a date needs
    both, and returning as soon as the date (already in the shell) appeared would
    settle on exactly the page this exists to stop reading.

    Returns True when every implied kind is present (including immediately, when
    the goal implies no kind at all, or the page cannot be read -- there is then
    nothing to wait for), False when *timeout_ms* expired with one still missing.
    Best-effort and NEVER raises: the caller proceeds either way, exactly as it
    does today.
    """
    from ..text_scoring import VALUE_PATTERNS, goal_value_types

    kinds = [k for k in goal_value_types(goal or "") if k in VALUE_PATTERNS]
    if not kinds:
        return True
    evaluate = getattr(page, "evaluate", None)
    if not callable(evaluate):
        return True

    deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
    missing: List[str] = list(kinds)
    while True:
        try:
            text = await evaluate(PAGE_TEXT_JS)
        except Exception as exc:  # noqa: BLE001 - navigating/detached page: proceed
            logger.debug("FetchLadder: goal-value wait could not read the page: %s", exc)
            return True
        text = text if isinstance(text, str) else ""
        missing = [k for k in kinds if not VALUE_PATTERNS[k].search(text)]
        if not missing:
            return True
        if time.monotonic() >= deadline:
            logger.debug(
                "FetchLadder: goal-value wait expired with %s still absent after %.1fs",
                missing, timeout_ms / 1000.0,
            )
            return False
        await asyncio.sleep(max(0.0, poll_ms / 1000.0))


async def wait_for_rendered_content(
    page: Any,
    *,
    timeout_ms: int = _BROWSER_RENDER_WAIT_TIMEOUT_MS,
    min_text_length: int = _RENDERED_TEXT_MIN_LENGTH,
) -> None:
    """Bug #4(b): bounded wait for a browser page to render past a bare
    loading/boilerplate shell before its content is extracted.

    Navigation already waits for ``networkidle`` (``HydraSDK.
    _execute_browser_navigation``'s default ``load_state``) -- that alone
    is not enough for a page whose real content is injected by a
    ``setTimeout``-style JS delay with no further network activity (e.g.
    quotes.toscrape.com/js-delayed/'s 10-second artificial delay):
    ``networkidle`` is satisfied long before the delayed content renders.
    This adds one more short, CAPPED (``timeout_ms``) poll for the body's
    visible text growing past *min_text_length*.

    Shared by both ``FetchLadder._from_browser`` and ``HydraSDK.scrape``'s
    own inline browser session (the latter is what a default-format
    ``scrape()`` call actually uses, since ``"prose"`` is in ``scrape``'s
    default formats and the ladder's fast path only ever produces
    ``"markdown"``/``"links"``/``"metadata"``/``"html"`` -- see ``scrape``'s
    structured-first fast-path gate in ``sdk.py``) so both entry points to
    the browser rung share one wait implementation.

    Best-effort and NEVER raises: a genuinely short real page, or one whose
    content simply takes longer than the cap, just proceeds with whatever
    ``page.content()`` subsequently returns -- extraction always runs
    regardless of the outcome. Silently returns immediately if *page* does
    not expose ``wait_for_function`` (e.g. a test double / stub page).
    """
    wait_for_function = getattr(page, "wait_for_function", None)
    if wait_for_function is None:
        return
    try:
        await wait_for_function(
            "(n) => ((document.body && document.body.innerText) || '').length > n",
            arg=min_text_length,
            timeout=timeout_ms,
        )
    except Exception as exc:  # noqa: BLE001 - timeout or navigation edge case: proceed as-is
        logger.debug(
            "FetchLadder: bounded render-wait did not resolve before timeout/error: %s", exc
        )


@dataclass
class FetchResult:
    """The uniform result shape produced by every rung of the ladder.

    Parameters
    ----------
    content_html:
        Raw HTML of the fetched page/document, when available (e.g. the
        static or browser rungs). ``None`` for API-rung / data-only
        results.
    markdown:
        Markdown rendering of the content (AXTree outline or prose),
        when the caller asked for ``want="markdown"``.
    links:
        Absolute URLs harvested from the content, when available.
    metadata:
        A dict of page metadata (title, description, canonical, etc.).
    data:
        Structured data payload (e.g. parsed JSON from the API rung, or
        a schema-validated extraction result). ``None`` when the rung
        only produced document-shaped content.
    provenance:
        The ``Provenance`` record describing which rung served this
        result and how.
    """

    content_html: Optional[str] = None
    markdown: Optional[str] = None
    links: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    data: Any = None
    provenance: Optional[Provenance] = None
    #: Typed tables parsed from the content (C-TABLES). ADDITIVE and separate
    #: from ``data`` on purpose: ``data`` drives ``sdk._extract_via_fetch_ladder``'s
    #: structured-first fast path, and populating it for every table-shaped HTML
    #: page would let a read short-circuit with a structured-but-wrong answer.
    #: Empty list means "no table was modelled" -- which is why nothing
    #: downstream may report a row count from a page with no entry here.
    tables: List[Table] = field(default_factory=list)


#: Named bounds for table capture (unattended-loop discipline). A pathological
#: page (a nav mega-menu built from tables, a generated report) must not turn a
#: read into an unbounded allocation.
_MAX_TABLES_PER_PAGE = 50
#: Set high on purpose. A table this large means the HTML we ALREADY hold in
#: `content_html` is enormous, so the model is not the runaway; and the bound is
#: enforced by DECLINING (build() returns None -> `table_unmodelled`), never by
#: silently keeping the first N rows. A capped table would report a row count
#: for rows it never read, which is exactly the confident-wrong-answer this
#: cluster exists to kill.
_MAX_ROWS_PER_TABLE = 20000
#: A one-column "table" is a layout artefact far more often than it is data, and
#: modelling it would let `n_rows` answer "how many entries" with a paragraph
#: count. Two columns is the minimum at which a table carries a join.
_MIN_TABLE_COLS = 2


class _TableBuilder:
    """Accumulates one ``<table>`` into a rectangular grid.

    ``rowspan``/``colspan`` are expanded by WRITING THE CELL INTO EVERY
    COORDINATE IT COVERS, so a later cell in the same row is placed at the next
    genuinely free column rather than at "one past the previous cell". Without
    that, one merged cell shifts every value to its left for the rest of the
    table and a lookup silently returns its neighbour's number -- silent
    wrongness in its purest form (DATA-16).
    """

    def __init__(self) -> None:
        self._grid: Dict[tuple, str] = {}
        self._row = -1
        self._max_col = -1
        self._col_cursor = 0
        self._row_cell_tags: List[List[str]] = []
        self._open: Optional[tuple] = None
        self._buf: List[str] = []

    # -- SAX-ish feed --------------------------------------------------------

    @staticmethod
    def _span(raw: Any) -> int:
        try:
            n = int(str(raw).strip())
        except (TypeError, ValueError):
            return 1
        # Real pages ship colspan="0" (meaning "to the end", per an obsolete
        # HTML4 rule) and absurd values. Clamp rather than trust.
        return n if 1 <= n <= 1000 else 1

    def start_row(self) -> None:
        self.close_cell()
        self._row += 1
        self._col_cursor = 0
        self._row_cell_tags.append([])

    def start_cell(self, tag: str, attrs_d: Dict[str, Any]) -> None:
        self.close_cell()
        if self._row < 0:
            # A <td> outside any <tr> -- malformed but common. Open a row for it
            # rather than dropping the cell.
            self.start_row()
        col = self._col_cursor
        while (self._row, col) in self._grid:
            col += 1
        self._open = (
            self._row,
            col,
            self._span(attrs_d.get("colspan")),
            self._span(attrs_d.get("rowspan")),
            tag,
        )
        self._buf = []

    def add_text(self, text: str) -> None:
        if self._open is not None and text:
            self._buf.append(text)

    def close_cell(self) -> None:
        if self._open is None:
            return
        row, col, colspan, rowspan, tag = self._open
        text = " ".join(" ".join(self._buf).split())
        for dr in range(rowspan):
            for dc in range(colspan):
                self._grid[(row + dr, col + dc)] = text
        if 0 <= row < len(self._row_cell_tags):
            self._row_cell_tags[row].append(tag)
        self._col_cursor = col + colspan
        self._max_col = max(self._max_col, col + colspan - 1)
        self._open = None
        self._buf = []

    # -- build ---------------------------------------------------------------

    def build(self, source: str) -> Optional["Table"]:
        """The finished ``Table``, or ``None`` when nothing resolvable was seen.

        ``None`` is the honest answer for an empty or single-column ``<table>``:
        the caller records no table and therefore REPORTS NO COUNT, rather than
        publishing a count of a thing it never modelled.
        """
        self.close_cell()
        n_rows = self._row + 1
        n_cols = self._max_col + 1
        if n_rows <= 0 or n_cols < _MIN_TABLE_COLS:
            return None
        if n_rows > _MAX_ROWS_PER_TABLE:
            # DECLINE, do not truncate: keeping the first N rows and publishing
            # `n_rows = N` would state a count for rows nobody read.
            logger.debug(
                "_TableBuilder: declining a %d-row table (bound %d)",
                n_rows,
                _MAX_ROWS_PER_TABLE,
            )
            return None
        grid = [
            [self._grid.get((r, c), "") for c in range(n_cols)]
            for r in range(n_rows)
        ]
        headers: List[str] = []
        body = grid
        tags = self._row_cell_tags
        # A HEADER ROW IS A ROW OF <th>. Not "the first row" -- promoting a data
        # row to a header deletes a record and mislabels every column with a
        # value. If the page did not mark one, the table honestly has none.
        if tags and tags[0] and all(t == "th" for t in tags[0]) and grid:
            headers = grid[0]
            body = grid[1:]
        rows = [r for r in body if any(c.strip() for c in r)]
        if not headers and not rows:
            return None
        return Table(headers=headers, rows=rows, source=source, origin="html")


class _HTMLToMarkdown(HTMLParser):
    """Minimal, dependency-free HTML->markdown converter (stdlib
    ``html.parser`` only — no ``markdownify``/``html2text``/``bs4`` added).

    Extracts:
      - ``title``   -- the ``<title>`` text.
      - ``description`` -- ``<meta name="description">`` /
        ``og:description`` content, when present.
      - ``page_metadata`` -- the FULL head contract every rung owes a caller:
        title/description plus the OpenGraph set (``og_title``,
        ``og_description``, ``og_image``), the ``canonical`` URL and the
        document ``language``. REG-READ33: these used to exist only on the
        browser rung's ``page.evaluate`` metadata JS, so routing a page to
        the browserless static rung silently returned FEWER fields.
      - ``links``   -- absolute hrefs from every ``<a href>``, resolved
        against *base_url*.
      - ``markdown`` -- a readable rendering of the visible text: headings
        become ``#``..``######`` lines, list items become ``- `` lines,
        anchors become ``[text](href)``, block elements are newline
        separated. ``<script>``/``<style>``/``<head>``/``<noscript>``
        content is never emitted.

    Good enough for the structured-first static rung's contract (markdown
    must cover the page's visible text + links + a title) without pulling
    in a third-party dependency.
    """

    # NOTE: "head" is intentionally NOT in this set -- <title>/<meta> live
    # inside <head> and must still be captured; script/style content within
    # <head> is still excluded via the "script"/"style" entries below.
    _SKIP_TAGS = {"script", "style", "noscript"}
    _HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
    _BLOCK_TAGS = {
        "p", "div", "tr", "table", "thead", "tbody", "ul", "ol", "li",
        "section", "article", "header", "footer", "main", "body", "br",
    }

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._skip_depth = 0
        self._in_title = False
        self._current_href: Optional[str] = None
        #: Depth of open <table> elements, and the cell index within the current
        #: <tr>. A CSS-grid layout that merely LOOKS like a table has neither, so
        #: the cell delimiter follows the TAG and never the appearance -- gluing
        #: separators into div soup would join unrelated neighbouring text.
        self._table_depth = 0
        self._cell_index = 0
        self._parts: List[str] = []
        self.title = ""
        self.description = ""
        #: Head metadata that has no text node: the OpenGraph properties, the
        #: <link rel="canonical"> href and <html lang>. Captured here rather
        #: than only in the browser rung's JS so a browserless read of the SAME
        #: page returns the SAME fields (REG-READ33).
        self._og: Dict[str, str] = {}
        self._canonical = ""
        self._language = ""
        self.links: List[str] = []
        #: TYPED TABLES (C-TABLES). The structure below was already tracked and
        #: then DISCARDED -- the "| " separator was the only trace a table ever
        #: left, so recovering a column downstream meant splitting markdown on
        #: pipes, which is a guess and not a model. These stacks keep it.
        #: Strictly ADDITIVE: `markdown` is byte-identical with or without them
        #: (pinned by test_markdown_is_byte_compatible_with_the_pre_table_renderer),
        #: because this parser is on the hot path of EVERY static fetch.
        self._table_stack: List[_TableBuilder] = []
        self.tables: List["Table"] = []
        #: ORDERED-LIST COUNTERS, innermost last. One entry per open <ol>; None
        #: is pushed for a <ul> so nesting stays aligned and a bulleted list
        #: inside a numbered one does not inherit its numbering.
        #:
        #: MEASURED at ba607c6: every <li> emitted "\n- " regardless of parent,
        #: so <ol> and <ul> rendered BYTE-IDENTICALLY and no HTML ordered list
        #: ever yielded a numeral in any Hydra capture, on any site. A run
        #: reading "the Top 100" never saw a 3, so no browserless read could
        #: answer "what is #3" -- and a driver handed a flat list can
        #: confidently miscount it, which is worse than not knowing.
        self._list_counters: List[Optional[int]] = []

    def _emit_semantic_attrs(self, tag: str, attrs_d: dict) -> None:
        """Emit attribute/class-encoded meaning that has no text node, so it is
        not lost in the markdown: aria-label/title labels, <img alt>, and
        CSS-sprite rating classes (``star-rating Four`` -> ``star-rating
        Four``). Generic; keeps tier-D reads goal-sufficient for pages that
        encode data in attributes rather than text."""
        for key in ("aria-label", "title"):
            val = attrs_d.get(key)
            if val and val.strip():
                self._parts.append(" " + val.strip() + " ")
        if tag == "img":
            alt = (attrs_d.get("alt") or "").strip()
            if alt:
                self._parts.append(" " + alt + " ")
                # A cell whose whole content is an image (a flag column, a
                # status icon) has no text node; without the alt it models as
                # an empty cell and the column reads as missing data.
                if self._table_stack:
                    self._table_stack[-1].add_text(alt)
        cls = attrs_d.get("class") or ""
        if "star-rating" in cls.lower():
            levels = [t for t in cls.split() if t.lower() != "star-rating"]
            if levels:
                self._parts.append(" star-rating " + levels[0] + " ")

    def _absolutize(self, href: str) -> str:
        """Resolve *href* against the base URL; ``""`` when it cannot be.

        ONE MALFORMED LINK USED TO DISCARD THE WHOLE PAGE. `urljoin` raises a
        `ValueError` for a bracket in the HOST component, and these calls sit
        inside `handle_starttag` -- so a single bad href made `parser.feed()`
        raise, `_from_static` caught it and returned **None for the entire
        document**, and the caller then explained the absence as "blocked,
        robots-disallowed, or a JS-only page" about a page that was served 200
        and parsed correctly except for that one link. A confident, specific,
        false diagnosis.

        MEASURED -- the trigger is narrow, and knowing where it is not matters
        as much as where it is:

            '//[hostname]/x'    RAISES     '?filter[type]=a'   fine
            'https://ex.com]/a' RAISES     '/path/[id]/edit'   fine

        Only a bracket in the host. So this fires on an unrendered template
        placeholder (`https://[domain]/...`) or a stray `]`. It is guarded
        because the COST is total, not because the trigger is common.

        Returns ``""`` rather than the raw value on purpose: an unresolvable
        href handed onward is a URL that is not a URL, and every caller here
        already treats an empty string as "the page does not say".
        """
        try:
            return urllib.parse.urljoin(self._base_url, href)
        except ValueError:
            logger.debug(
                "FetchLadder: skipping unresolvable href %r against %s",
                href[:120],
                self._base_url,
            )
            return ""

    def handle_starttag(self, tag: str, attrs: List[tuple]) -> None:
        attrs_d = dict(attrs)
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        # Surface semantic data that lives in ATTRIBUTES, not text nodes, so the
        # tier-D markdown does not silently drop it. Common cases: aria-label /
        # title (accessibility labels), <img alt>, and CSS-sprite ratings whose
        # value is encoded ONLY in a class (e.g. books.toscrape's
        # ``<p class="star-rating Four">`` has no text child -- the "Four" is
        # otherwise lost, so the reasoner cannot filter by rating). Generic:
        # no target- or site-specific branch.
        self._emit_semantic_attrs(tag, attrs_d)
        if tag == "title":
            self._in_title = True
            return
        if tag == "meta":
            name = (attrs_d.get("name") or attrs_d.get("property") or "").lower()
            content = attrs_d.get("content") or ""
            if name in ("description", "og:description") and not self.description:
                self.description = content
            # FIRST declaration wins, matching `description` above and the
            # browser rung's `querySelector`.
            if name in _OPEN_GRAPH_PROPERTIES and content and not self._og.get(name):
                self._og[name] = content
            return
        if tag == "link":
            rels = (attrs_d.get("rel") or "").lower().split()
            href = attrs_d.get("href")
            if "canonical" in rels and href and not self._canonical:
                self._canonical = self._absolutize(href)
            return
        if tag == "html" and not self._language:
            self._language = (attrs_d.get("lang") or "").strip()
        if tag == "a":
            href = attrs_d.get("href")
            if href:
                abs_href = self._absolutize(href)
                # An href that cannot be resolved is skipped, not emitted: a raw
                # unresolvable value handed to a caller is a URL that is not a
                # URL. The anchor's TEXT still renders -- losing the page's words
                # because one of its links was malformed is the defect this
                # guards, not a fix for it.
                if abs_href:
                    self.links.append(abs_href)
                    self._current_href = abs_href
                self._parts.append(" [")
            return
        if tag in self._HEADING_TAGS:
            self._parts.append("\n" + ("#" * int(tag[1])) + " ")
            return
        if tag in ("ol", "ul"):
            # THE DOCUMENT DECLARES THE NUMBERS, never the parse position: a
            # ranking's second page is <ol start="31">, and renumbering it from
            # 1 would state a rank the page never made.
            start: Optional[int] = None
            if tag == "ol":
                try:
                    start = int(str(attrs_d.get("start") or "1").strip())
                except (TypeError, ValueError):
                    start = 1
            self._list_counters.append(start)
            return
        if tag == "li":
            # `value` overrides the running counter for this item and the ones
            # after it, exactly as a browser renders it.
            if self._list_counters and self._list_counters[-1] is not None:
                try:
                    override = attrs_d.get("value")
                    if override is not None:
                        self._list_counters[-1] = int(str(override).strip())
                except (TypeError, ValueError):
                    pass
                self._parts.append(f"\n{self._list_counters[-1]}. ")
                self._list_counters[-1] += 1
            else:
                # A <ul> item, or an orphan <li> with no list parent -- normal on
                # the real web, and it must not acquire a number it was never
                # given.
                self._parts.append("\n- ")
            return
        if tag == "table":
            self._table_depth += 1
            if len(self.tables) + len(self._table_stack) < _MAX_TABLES_PER_PAGE:
                self._table_stack.append(_TableBuilder())
        elif tag == "tr":
            self._cell_index = 0
            if self._table_stack:
                self._table_stack[-1].start_row()
        elif tag in ("td", "th") and self._table_depth > 0:
            if self._table_stack:
                self._table_stack[-1].start_cell(tag, attrs_d)
            # A ROW IS A JOIN. Cells were concatenated by the single trailing
            # space `handle_data` appends, so a row arrived as
            # "22 Jod 2024-04-24 Active LTS" with nothing marking which
            # substring is the version and which the codename. Every
            # key-column -> value-column lookup on the web has this shape --
            # price-by-date, spec-by-model, rate-by-currency, changelog rows,
            # comparison matrices, infoboxes -- and losing the boundary loses
            # the join.
            if self._cell_index:
                self._parts.append("| ")
            self._cell_index += 1
        if tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "title":
            self._in_title = False
            return
        if tag == "a" and self._current_href is not None:
            self._parts.append(f"]({self._current_href})")
            self._current_href = None
            return
        if tag in ("ol", "ul") and self._list_counters:
            self._list_counters.pop()
            return
        if tag in ("td", "th") and self._table_stack:
            self._table_stack[-1].close_cell()
        if tag == "table":
            self._table_depth = max(0, self._table_depth - 1)
            if self._table_stack:
                built = self._table_stack.pop().build(self._base_url)
                if built is not None:
                    self.tables.append(built)
        if tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title += data
            return
        text = data.strip()
        if text:
            self._parts.append(text + " ")
            # Typed capture rides the SAME text nodes the markdown uses, so the
            # two renderings can never disagree about what a cell said.
            if self._table_stack:
                self._table_stack[-1].add_text(text)

    @property
    def markdown(self) -> str:
        raw = "".join(self._parts)
        lines = [ln.strip() for ln in raw.splitlines()]
        collapsed: List[str] = []
        prev_blank = True
        for ln in lines:
            if ln:
                collapsed.append(ln)
                prev_blank = False
            elif not prev_blank:
                collapsed.append("")
                prev_blank = True
        return "\n".join(collapsed).strip()

    @property
    def visible_text(self) -> str:
        """Visible text only (no markdown punctuation), used by
        ``FetchLadder._looks_like_spa`` to size the page's real content.
        """
        return " ".join("".join(self._parts).split())

    @property
    def page_metadata(self) -> Dict[str, str]:
        """The page's head metadata, in the shape every rung must return.

        Every key is ALWAYS present (``""`` when the page does not declare
        it), so a consumer never has to branch on which rung answered -- a
        short metadata dict reads as "the page does not say", and that must
        not silently mean "this rung cannot see".
        """
        def _abs(value: str) -> str:
            return self._absolutize(value) if value else ""

        return {
            "title": self.title.strip(),
            "description": self.description,
            "og_title": self._og.get("og:title", ""),
            "og_description": self._og.get("og:description", ""),
            "og_image": _abs(self._og.get("og:image", "")),
            # A page may state its canonical URL as `og:url` INSTEAD of a
            # <link rel="canonical"> (github.com does exactly this), and
            # reporting "" there would claim the page declares none.
            "canonical": self._canonical or _abs(self._og.get("og:url", "")),
            "language": self._language,
        }


#: OpenGraph properties `_HTMLToMarkdown` keeps. `og:url` is kept as the
#: canonical fallback rather than surfaced under its own key.
_OPEN_GRAPH_PROPERTIES = frozenset({"og:title", "og:description", "og:image", "og:url"})


def extract_page_metadata(html: str, base_url: str) -> Dict[str, str]:
    """Head metadata for *html* -- title/description/OpenGraph/canonical/
    language -- with no browser.

    The ONE producer of this dict: the fetch ladder's static rung and
    ``HydraSDK.scrape``'s browser rung both go through it, so a page cannot
    report different fields depending on which rung reached it. Unparsable
    HTML yields the full key set with empty values, never a short dict.
    """
    parser = _HTMLToMarkdown(base_url=base_url)
    try:
        parser.feed(html or "")
        parser.close()
    except Exception as exc:  # noqa: BLE001 - unparsable HTML has no metadata
        logger.debug("extract_page_metadata: parse failed for %s: %s", base_url, exc)
    return parser.page_metadata


def canonical_page_key(url: str) -> str:
    """The identity of a PAGE, as a string.

    ``scheme://netloc/path?query`` with a trailing slash and any ``#fragment``
    dropped. This is the single owner of "are these the same page?" -- both
    :func:`_same_page` (the cache rung's guard) and Head 8's permanent content
    archive key on it, so a watcher and the cache can never disagree about
    which page a stored body belongs to.

    An unparsable URL is returned unchanged rather than coerced: two identical
    unparsable strings still match each other, and nothing else.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:  # noqa: BLE001 - an unparsable URL is its own key
        return url
    if not parsed.scheme and not parsed.netloc:
        return url
    path = parsed.path.rstrip("/")
    tail = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme}://{parsed.netloc}{path}{tail}"


def _same_page(stored_url: Optional[str], requested_url: str) -> bool:
    """Do two URLs address the same page?

    Used to decide whether a domain-keyed content snapshot may be served for
    *requested_url*. Deliberately strict -- a differing path or query is a
    different page -- but not pedantic: a trailing slash and a ``#fragment``
    never change what the server returns, and throwing the cache away over
    either would cost the amortized-speed win for nothing.
    """
    if not stored_url:
        return False
    return canonical_page_key(stored_url) == canonical_page_key(requested_url)


class FetchLadder:
    """Resolves a URL's content via the structured-first fetch ladder.

    Usage::

        ladder = FetchLadder()
        result = await ladder.fetch(
            url, sdk=sdk, session_id=None, want="markdown",
        )
        result.provenance.method  # "cache" | "api" | "static" | "reader_proxy" | "browser"
        # ("replay" is a valid Provenance.method value elsewhere in the data
        # plane, but this ladder never produces it -- see the module
        # docstring's Wave 2 note for why.)

    WHICH RUNG ANSWERED (item 59) is ``(method, engine)``, not ``method``
    alone -- the local-file rung and the network static rung are both
    ``method="static"`` because they share a tier, and are told apart by
    ``engine``:

        rung 0  local file     ("static", "local-file")     status None
        rung 1  cache          ("cache", "h8-archive")      status None
        rung 2  api            ("api", "httpx")             live status
        rung 3  static         ("static", "httpx")          live status
        rung 3.5 reader proxy  ("reader_proxy", "reader_proxy")
        rung 4  browser        ("browser", "chromium")

    ``provenance.tier_for_method`` maps the ``method`` half onto the
    monotonic ladder rank; the ``engine`` half names the mechanism within
    it. A rung that pays for no HTTP round-trip carries no status.

    Parameters to ``fetch`` are keyword-only (except *url*) to keep the
    call-site self-describing at every call.

    One ``FetchLadder`` instance may be reused across many ``fetch()``
    calls (e.g. across the pages of a crawl): its ``RobotsPolicy``/
    ``RateLimiter``/``EgressPolicy`` are created lazily and cached on
    ``self`` so per-origin robots.txt fetches and rate-limit buckets are
    shared, not re-created, across calls.
    """

    def __init__(self) -> None:
        self._robots: Optional[Any] = None
        self._rate_limiter_inst: Optional[Any] = None
        self._egress_policy: Optional[Any] = None
        # Task 3A seam (off by default, zero behavior change): a future
        # stage can flip this to a name accepted by
        # ``hydra_aci.data.content_backends.extract_content(..., backend=...)``
        # instead of ``_from_static``'s inline ``_HTMLToMarkdown`` call.
        # Landing the parameter now, as a no-op pass-through, documents the
        # wiring point without changing today's HTML->markdown behavior.
        self._content_backend: str = "builtin"

    async def fetch(
        self,
        url: str,
        *,
        sdk: Any,
        session_id: Optional[str] = None,
        want: str = "markdown",
        schema: Optional[Any] = None,
        authenticated: bool = False,
    ) -> FetchResult:
        """Resolve *url* by trying each rung in order, stopping at the
        first non-``None`` result.

        Parameters
        ----------
        url:
            The fully-qualified URL (or bare domain) to fetch.
        sdk:
            The owning ``HydraSDK`` instance — rungs reach into it for
            Head 8 (archive/replay), Head 1 (scout/capabilities), and
            the browser (``_with_page``) as needed.
        session_id:
            An existing kernel session id to reuse, when the caller
            already has one (e.g. mid-crawl). ``None`` lets a rung that
            needs a session create its own.
        want:
            ``"markdown"`` (document-shaped: markdown/links/metadata) or
            ``"data"`` (structured-shaped: populate ``FetchResult.data``
            against *schema* when provided).
        schema:
            Optional Pydantic model / JSON-Schema dict describing the
            desired structured shape, used by the api/browser rungs when
            ``want="data"``.
        authenticated:
            Passed through to whichever rung ends up serving the
            request, so Head 6 credential/redaction behavior is
            preserved regardless of which rung wins.

        Returns
        -------
        FetchResult
            The first rung's non-``None`` result.
        """
        # A per-call scratch dict threaded through every rung so
        # ``_from_api``/``_from_static`` can share the single plain HTTP GET
        # they both may need (see ``_get_raw``) instead of issuing two live
        # requests (and double-charging the rate limiter) for one URL.
        # Tells `_from_reader_proxy` that a rung which can actually RENDER sits
        # behind it, so standing aside for a JS shell escalates rather than
        # strands. `fetch_document()` sets no such flag: its ladder ends at the
        # proxy, so there the proxy must serve whatever it can.
        shared: Dict[str, Any] = {"browser_rung_follows": True}
        walled = False
        # `_from_local_file` is rung 0 and stands aside for every web URL: a
        # local path is not a cacheable, robots-governed, rate-limited egress,
        # so asking the network rungs about it first would only mean four
        # failures before the read.
        for rung in (self._from_local_file, self._from_cache, self._from_api, self._from_static, self._from_reader_proxy, self._from_browser):
            result = await rung(
                url,
                sdk=sdk,
                session_id=session_id,
                want=want,
                schema=schema,
                authenticated=authenticated,
                _shared=shared,
            )
            if result is None:
                continue
            if self._result_is_a_wall(result):
                walled = True
                self._log_wall(rung, url, result)
                continue
            return result
        if walled:
            # A DIFFERENT TERMINAL, because it is a different fact. The message
            # below tells whoever reads the trace that a fall-through "indicates
            # a bug" -- true when the browser rung simply produced nothing, and a
            # confident wrong diagnosis when every rung reached the site and the
            # site refused us. Naming the wall is what lets a caller route to an
            # API/alternate source instead of hunting a phantom ladder bug.
            raise RuntimeError(
                f"FetchLadder.fetch: every rung for {url!r} answered with a "
                "challenge interstitial rather than the page -- the site is "
                "walled, which is the web refusing us and not a ladder bug"
            )
        raise RuntimeError(
            f"FetchLadder.fetch: no rung produced a result for {url!r} "
            "(the browser rung is unconditional and should never fall "
            "through -- this indicates a bug)"
        )

    async def fetch_document(
        self,
        url: str,
        *,
        sdk: Any,
        authenticated: bool = False,
        skip_cache: bool = False,
    ) -> Optional[FetchResult]:
        """Cache + static rungs ONLY -- never the api or browser rung.

        A narrower sibling of :meth:`fetch` for call-sites that want a
        document-shaped (markdown/links/metadata) fast path but must NOT
        risk launching a browser as a side effect of the check itself: the
        caller decides what to do (e.g. fall back to its own existing
        browser-based flow) when this returns ``None``, rather than the
        ladder silently launching the browser rung to answer the question.
        Used by ``HydraSDK.scrape``'s structured-first fast path and by
        ``HydraSDK.extract``'s "feed the LLM real content without opening a
        browser" step.

        *skip_cache* drops the cache rung for this call. A change-watcher
        (Head 8's content archive) asks "is this page different from the last
        body I stored?" -- and our own stored body is exactly what the cache
        rung would hand back, so answering from it would report "unchanged"
        forever, however much the page really moved. Every other caller wants
        the cache and keeps it.
        """
        rungs: Tuple[Any, ...] = (
            (self._from_local_file, self._from_static, self._from_reader_proxy)
            if skip_cache
            else (self._from_local_file, self._from_cache, self._from_static, self._from_reader_proxy)
        )
        shared: Dict[str, Any] = {}
        for rung in rungs:
            result = await rung(
                url,
                sdk=sdk,
                session_id=None,
                want="markdown",
                schema=None,
                authenticated=authenticated,
                _shared=shared,
            )
            if result is None:
                continue
            if self._result_is_a_wall(result):
                self._log_wall(rung, url, result)
                continue
            return result
        return None

    async def fetch_structured(
        self,
        url: str,
        *,
        sdk: Any,
        schema: Optional[Any] = None,
        authenticated: bool = False,
    ) -> Optional[FetchResult]:
        """Cache + api rungs ONLY -- never the static or browser rung.

        The structured-first, no-LLM, no-browser check used by
        ``HydraSDK.extract``: resolves *url* directly to structured
        ``FetchResult.data`` (e.g. a discovered JSON API response) without
        ever risking a browser launch as a side effect of the check.
        Returns ``None`` when neither rung can serve structured data, in
        which case the caller falls back to its own LLM/browser-based
        extraction.
        """
        shared: Dict[str, Any] = {}
        for rung in (self._from_cache, self._from_api):
            result = await rung(
                url,
                sdk=sdk,
                session_id=None,
                want="data",
                schema=schema,
                authenticated=authenticated,
                _shared=shared,
            )
            if result is None:
                continue
            if self._result_is_a_wall(result):
                self._log_wall(rung, url, result)
                continue
            return result
        return None

    # ------------------------------------------------------------------
    # The serving boundary: a wall is not content, whichever rung produced it
    # ------------------------------------------------------------------

    @staticmethod
    def _wall_signals() -> Tuple[Tuple[str, ...], int]:
        """The two signals that separate a wall from a page, from their OWNERS.

        Imported rather than restated. Both were derived from live measurement
        and both already have a home in ``hydra_aci.runtime.orchestrator``:

        * ``_CHALLENGE_MARKERS`` -- the prose a wall says. It is the RENDERED
          TEXT of an interstitial and never a script path: Cloudflare ships
          ``/cdn-cgi/challenge-platform/`` on ordinary 200 pages across its
          whole customer base, and matching that would decline the real web.
        * ``_BROWSERLESS_RESCUE_MIN_CHARS`` -- the length below which a
          browserless read is another wall rather than the page. Its own
          docstring carries the measurement: "The Cloudflare interstitial that
          prompted this is 824 chars; the real Cambridge entry behind it is
          36,739."

        Imported lazily because ``runtime`` sits ABOVE ``data`` and imports it
        (``action_executor`` -> ``data.table_model``); doing it at call time
        keeps the dependency one-directional at module load. The right end
        state is for the constants to live here and for the orchestrator to
        read them off this module -- that edit belongs to whoever owns
        ``orchestrator.py``, and duplicating them meanwhile would be the
        second-mechanism mistake this codebase has repeatedly paid for.
        """
        from ..runtime.orchestrator import (  # noqa: PLC0415 - see docstring
            _BROWSERLESS_RESCUE_MIN_CHARS,
            _CHALLENGE_MARKERS,
        )

        return _CHALLENGE_MARKERS, _BROWSERLESS_RESCUE_MIN_CHARS

    def _result_is_a_wall(self, result: Optional[FetchResult]) -> bool:
        """True when a rung's result is a challenge interstitial, not the page.

        THE STATUS DIMENSION WAS ALREADY OWNED AND IS NOT ENOUGH.
        ``status_is_servable`` refuses a non-2xx body and three call sites ask
        it; every one of them asks what number the server put on the response.
        A SOFT BLOCK PUTS 200 ON IT. Measured and recorded at
        ``runtime/orchestrator.py``: "the walled Stack Overflow page came back
        200 with 158 bytes reading 'Just a moment...'", and the reader proxy
        stamps its own 200 on exactly such a body. Nothing on the read path
        looked at it -- ``_looks_walled`` is reachable only from a navigation
        FAILURE and from the profile-escalation check, never from a successful
        ``read_web_page`` -- so the interstitial reached the driver as content
        and the run answered the user's question out of it.

        THE FIFTH INSTANCE OF ONE CLASS in this file, and the first fixed at the
        SEAM rather than inside a rung. The other four (403 block page served as
        static content; a rendering of an unrendered SPA shell; the proxy's own
        "I got nothing" envelope; the proxy's own "not yet fully loaded")
        each live in the rung that happened to be measured, which is precisely
        why there are four. A wall is not content whichever rung produced it, so
        this is asked once, in the loop every entrypoint shares, and declining
        there escalates -- which is what every later rung was built for.

        CONJOINED, so the common path cannot move. A page long enough to BE a
        page is served however much it discusses blocking (an article about
        Cloudflare, a dictionary entry for "blocked"), and a short page is
        served unless it also speaks in a wall's voice. Absence of evidence is
        never a decline: a result with no markdown at all -- the api rung's
        ``data`` payload -- is untouched, and ``data`` is deliberately NOT
        scanned, since a legitimate JSON record containing one of these phrases
        is a record, not a refusal.
        """
        markdown = getattr(result, "markdown", None) if result is not None else None
        if not isinstance(markdown, str):
            return False
        body = markdown.strip()
        if not body:
            return False
        markers, min_chars = self._wall_signals()
        if len(body) >= min_chars:
            return False
        lowered = body.lower()
        return any(marker in lowered for marker in markers)

    @staticmethod
    def _log_wall(rung: Any, url: str, result: Optional[FetchResult]) -> None:
        """Say which rung served a wall, at INFO -- a silent decline is how a
        capability regression hides for a whole board."""
        logger.info(
            "FetchLadder: %s answered %s with a %d-char challenge interstitial "
            "rather than the page -- escalating past it",
            getattr(rung, "__name__", str(rung)),
            url,
            len(str(getattr(result, "markdown", "") or "")),
        )

    # ------------------------------------------------------------------
    # Rung 0: the local filesystem
    # ------------------------------------------------------------------

    @staticmethod
    def _local_file_path(url: str) -> Optional[pathlib.Path]:
        """The local file *url* names, or ``None`` if it names a web resource.

        Two forms, because both are what a user actually types when they mean
        "read this PDF on my computer":

        * a ``file://`` URL, which ``egress.normalize_url`` rejects outright
          (only http/https are allowed) -- correctly, since a local read is not
          an egress at all; and
        * a plain ABSOLUTE path (``C:\\reports\\q3.pdf``, ``/home/me/q3.pdf``,
          ``~/q3.pdf``). Relative paths are deliberately NOT accepted: the
          ladder also takes bare domains, and a file called ``example.com``
          sitting in the working directory must never shadow the site.

        A UNC/authority form (``file://server/share/x``) is refused: that is a
        network fetch over SMB wearing a local scheme, and it would bypass
        every egress control this ladder has.
        """
        if not isinstance(url, str) or not url.strip():
            return None
        candidate = url.strip()
        if candidate.lower().startswith("file:"):
            parts = urllib.parse.urlsplit(candidate)
            if parts.netloc and parts.netloc.lower() not in {"localhost", ""}:
                return None
            path = urllib.request.url2pathname(parts.path)
            if not path:
                return None
            return pathlib.Path(path)
        if "://" in candidate:
            return None
        expanded = os.path.expanduser(candidate)
        if expanded == candidate and not os.path.isabs(candidate):
            return None
        if not os.path.isabs(expanded):
            return None
        return pathlib.Path(expanded)

    @staticmethod
    def _local_read_is_permitted(path: pathlib.Path) -> bool:
        """Whether the local-file rung may read *path*.

        THE BOUND, and it is the whole reason this is an allowlist rather than
        an open read. ``fetch()`` is also called with URLs the run DISCOVERED
        -- an ``href`` on a page it just read -- so a rung that reads anything
        on disk turns ``<a href="file:///home/me/.ssh/id_rsa">`` on a hostile
        page into an exfiltration primitive. Serving only the document and
        plain-text formats this ladder can actually parse keeps the capability
        ("read my PDF") and drops the primitive: a credential file, a key, a
        database and a dotfile are all outside it.
        """
        name = path.name
        if not name:
            return False
        # THE LEAF WAS THE ONLY THING CHECKED, and the promise above is broader
        # than that: "a credential file, a key, a database and a dotfile are all
        # outside it". MEASURED, they were not -- every one of these has an
        # ORDINARY filename with an ALLOWED suffix and hides by living in a
        # dot-DIRECTORY, so `name.startswith(".")` never saw it:
        #
        #     ~/.hydra/auth.json                      <- HYDRA'S OWN AUTH FILE
        #     ~/.docker/config.json                   <- registry credentials
        #     ~/.config/gcloud/service_account.json   <- a private key
        #     ~/.mozilla/firefox/*/logins.json        <- saved logins
        #
        # END-TO-END before this line existed, real file, real `file://` url:
        # `fetch_document()` on ~/.hydra/auth.json returned the token in full.
        # And it is reachable -- `fetch_document` is called with the url the
        # DRIVER names (`action_executor.py:3097`) and the driver reads page
        # text. (The page-discovered *link* channel is not the hole:
        # `_goal_relevant_links` requires `host == base_host` and a `file:` url
        # has no hostname, so it is dropped there.)
        #
        # `..` is refused by the same rule, deliberately: the caller of this
        # predicate has already required an ABSOLUTE path, which has no honest
        # use for a traversal component.
        if any(part.startswith(".") for part in path.parts):
            return False
        return path.suffix.lower() in _LOCAL_READABLE_SUFFIXES

    async def _from_local_file(
        self,
        url: str,
        *,
        sdk: Any,
        session_id: Optional[str],
        want: str,
        schema: Optional[Any],
        authenticated: bool,
        _shared: Optional[Dict[str, Any]] = None,
    ) -> Optional[FetchResult]:
        """Rung 0: read a document off the local filesystem.

        ``convert_document`` was fed exclusively from network-fetched bytes, so
        "read this PDF on my computer" -- the most ordinary document request
        there is -- had no path through the ladder at all. It never fetches
        anything itself and the bytes are right here, so this rung is the same
        parser over a different source of bytes: NO browser, no egress, no
        network of any kind.

        Returns ``None`` for every web URL, so an ordinary fetch pays one
        cheap string check for it.
        """
        path = self._local_file_path(url)
        if path is None:
            return None
        if not self._local_read_is_permitted(path):
            logger.info(
                "FetchLadder: refusing to read local path %s -- the local rung serves "
                "documents and plain text, not arbitrary files",
                path.name,
            )
            return None
        try:
            if not path.is_file():
                return None
            size = path.stat().st_size
            with path.open("rb") as handle:
                body = handle.read(_MAX_DOCUMENT_BYTES)
        except OSError as exc:
            logger.info("FetchLadder: cannot read local file %s: %s", path, exc)
            return None
        if not body:
            return None

        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        response = _LocalFileResponse(
            body=body,
            url=path.as_uri(),
            truncated=size > len(body),
        )
        result = self._document_result(response, content_type)
        if result is None:
            # Not a binary document. A .txt/.md/.csv/.json on disk is still a
            # thing a user asks to be read, and refusing it would be a carve-out.
            if self._body_is_binary(response):
                return None
            try:
                text = response.text
            except Exception:  # noqa: BLE001 - undecodable bytes are not text
                return None
            if not text.strip():
                return None
            result = self._structured_text_result(response, content_type)
        # SAY WHICH RUNG ANSWERED (item 59). The builders above are SHARED with
        # the network static rung, so the correction belongs here -- at the one
        # rung whose bytes never crossed the wire -- and nowhere else. A missing
        # status stays servable by `status_is_servable`'s own rule (the cache
        # rung carries none either), so no gate downstream changes outcome.
        if result.provenance is not None:
            result.provenance = replace(
                result.provenance,
                engine=_LOCAL_FILE_ENGINE,
                status=None,
                ua_escalated=False,
            )
        result.metadata["local_file"] = True
        result.metadata["local_path"] = str(path)
        if response.truncated:
            result.metadata["truncated"] = True
        return result

    # ------------------------------------------------------------------
    # Rung 1: cache / replay
    # ------------------------------------------------------------------

    async def _from_cache(
        self,
        url: str,
        *,
        sdk: Any,
        session_id: Optional[str],
        want: str,
        schema: Optional[Any],
        authenticated: bool,
        _shared: Optional[Dict[str, Any]] = None,
    ) -> Optional[FetchResult]:
        """Rung 1: serve from a fresh, verified Head 8 content snapshot.

        Conservative by design: only serves ``want="markdown"`` (a stored
        content snapshot is prose text, never schema-shaped ``data``), and
        only when ``sdk.freshness_checker`` is configured AND a live
        ``check_liveness`` re-probe actually confirms freshness — never the
        cache's own stored age/fingerprint alone (reusing the Task 12
        freshness contract in ``hydra_aci.memory.freshness``). Any missing
        piece (no archive, no snapshot, no freshness checker, a probe
        failure) falls through to the next rung rather than risking a
        stale result.
        """
        if want == "data":
            return None
        archive = getattr(sdk, "archive", None)
        freshness_checker = getattr(sdk, "freshness_checker", None)
        if archive is None or freshness_checker is None:
            return None

        parsed = urllib.parse.urlparse(url)
        domain = parsed.netloc or url
        tenant_fn = getattr(sdk, "_archive_tenant", None)
        tenant = tenant_fn() if callable(tenant_fn) else "default"

        try:
            snapshot = archive.get_content_snapshot(domain, tenant=tenant)
        except Exception as exc:  # noqa: BLE001 - a broken cache read falls through
            logger.debug("FetchLadder: get_content_snapshot failed for %s: %s", domain, exc)
            return None
        if not snapshot or not snapshot.get("content_text"):
            return None

        # The snapshot row is keyed by DOMAIN and holds exactly ONE page. Serving
        # it for a different URL on the same domain returned the homepage as the
        # content of every deep page -- live, `github.com`'s Copilot marketing
        # text came back as `github.com/facebook/react/releases`, and because the
        # rung short-circuits, the static rung (which fetches that page fine)
        # never ran. A row with no recorded source URL predates the column: its
        # provenance is unknown, so it is never served.
        if not _same_page(snapshot.get("source_url"), url):
            return None

        try:
            from ..memory.freshness import CachedValidators, FreshnessPolicy, SourceType
        except Exception:  # noqa: BLE001
            return None

        observed_at = None
        parse_ts = getattr(sdk, "_parse_archive_timestamp", None)
        if callable(parse_ts):
            try:
                observed_at = parse_ts(snapshot.get("updated_at"))
            except Exception:  # noqa: BLE001
                observed_at = None

        policy = FreshnessPolicy(source_type=SourceType.DOM.value, observed_at=observed_at)
        try:
            verdict = await freshness_checker.check_liveness(url, CachedValidators(), policy=policy)
        except Exception as exc:  # noqa: BLE001 - a broken probe falls through, never fakes freshness
            logger.debug("FetchLadder: cache freshness probe failed for %s: %s", url, exc)
            return None
        if not getattr(verdict, "fresh", False):
            return None

        return FetchResult(
            markdown=snapshot["content_text"],
            metadata={},
            provenance=Provenance(
                method="cache",
                source_url=url,
                fetched_at=time.time(),
                engine="h8-archive",
            ),
        )

    # ------------------------------------------------------------------
    # Rung 2: discovered API (structured-first, no browser, no LLM)
    # ------------------------------------------------------------------

    async def _from_api(
        self,
        url: str,
        *,
        sdk: Any,
        session_id: Optional[str],
        want: str,
        schema: Optional[Any],
        authenticated: bool,
        _shared: Optional[Dict[str, Any]] = None,
    ) -> Optional[FetchResult]:
        """Rung 2: serve *url* directly when it is itself a JSON API
        response — the structured-first win: no browser, no LLM.

        Shares the single plain HTTP GET with ``_from_static`` via
        ``_get_raw`` (keyed on *_shared*) so a non-JSON page does not pay
        for two live requests. Wins whenever the response's
        ``Content-Type`` is JSON, regardless of *want* (a JSON API is
        structured-first content even if the caller only asked for
        ``want="markdown"`` — see ``test_every_rung_result_carries_provenance``).

        Deferral: this rung recognizes *url* as an API endpoint from its
        own response shape; it does not (yet) perform Head-1-scout-driven
        discovery of an *alternate* API endpoint for a different
        (non-API) page URL passed in.
        """
        response = await self._get_raw(url, sdk, _shared)
        if response is None:
            return None
        content_type = self._response_header(response, "content-type")
        if "json" not in content_type.lower():
            return None
        try:
            data = json.loads(response.text)
        except Exception:  # noqa: BLE001 - malformed JSON falls through
            return None

        provenance = Provenance(
            method="api",
            source_url=response.url,
            fetched_at=time.time(),
            status=response.status_code,
            engine="httpx",
            ua_escalated=bool(getattr(response, "ua_escalated", False)),
        )
        # A 4xx/5xx JSON BODY IS A REFUSAL, NOT CONTENT. This rung checked the
        # content-type and that the body parsed, and never the status -- so
        # `GET https://api.github.com/user` (401, `{"message": "Requires
        # authentication"}`) was served as `FetchResult.data`, MEASURED live.
        # Every rate-limited or unauthorized API read returned the refusal as
        # the answer, which is the shape that twice left board class C1 unscored.
        #
        # `status_is_servable` is the named owner of this rule (provenance.py:164)
        # -- its docstring calls it "ONE owner for a rule two paths need" and
        # names this exact case. `_from_static` already calls it in spirit at
        # :1382-1388; this is the third path that needed it. Reused rather than
        # re-implemented, so a MISSING status stays servable (the cache rung
        # carries none, the reader proxy stamps its own 200).
        if not status_is_servable(provenance):
            return None

        # A JSON API is where pagination matters MOST, and this rung returns
        # before the static rung's branch is ever reached -- so the first cut of
        # `_with_next_page` never saw an API response at all.
        return self._with_next_page(
            FetchResult(
                data=data,
                metadata={"content_type": content_type},
                provenance=provenance,
            ),
            response,
        )

    # ------------------------------------------------------------------
    # Rung 3: static HTTP (cheap httpx GET, no browser)
    # ------------------------------------------------------------------

    async def _from_static(
        self,
        url: str,
        *,
        sdk: Any,
        session_id: Optional[str],
        want: str,
        schema: Optional[Any],
        authenticated: bool,
        _shared: Optional[Dict[str, Any]] = None,
    ) -> Optional[FetchResult]:
        """Rung 3: serve a plain ``httpx``-backed GET of *url*, converted
        to markdown/links/metadata WITHOUT a browser — only when the
        response is real server-rendered HTML and ``_looks_like_spa``
        says it is not a JS-only shell.

        Bug #5 fix: a non-HTML response that is itself already a bare
        structured/text payload (JSON/XML/RSS/Atom/plain text -- see
        ``_is_structured_text_content_type``) is also served here,
        browserless: escalating to a full Playwright browser buys nothing
        for content a browser cannot render any differently, and paying for
        one was the wasteful-browser bug (``scrape(formats=("markdown",))``
        against a bare JSON/RSS/XML endpoint launching a full browser
        session). This only fires when ``_from_api`` (rung 2, JSON-only)
        did not already resolve *url* -- i.e. for non-JSON structured/text
        content, and for callers (like ``fetch_document``) that never reach
        the api rung at all.
        """
        response = await self._get_raw(url, sdk, _shared)
        if response is None:
            return None
        # A WALL IS NOT CONTENT. This rung checked the content-type and whether
        # the body was a JS shell, and never once looked at the status code -- so
        # any wall answering in HTML became "content".
        #
        # MEASURED on dictionary.cambridge.org:
        #     md_len 824, provenance status=403, engine='httpx'
        #     "Sorry, you have been blocked. You are unable to access ..."
        # returned as the successful fetch, with the 403 sitting in its own
        # provenance, so the browser rung that exists for exactly this case was
        # never reached. The run then answered the user's Cambridge question from
        # api.dictionaryapi.dev instead.
        #
        # Same class as 8050446 (a JS-only SPA shell accepted as a static fetch):
        # a rung accepting a non-answer and starving the rungs behind it.
        #
        # Status is the signal, deliberately NOT the words -- a dictionary entry
        # for "blocked" must still be served. Only 2xx is content; everything
        # else returns None so the ladder escalates, which is what every later
        # rung was built for.
        status = getattr(response, "status_code", 200)
        if isinstance(status, int) and not (200 <= status < 300):
            logger.debug(
                "FetchLadder: static rung declining HTTP %s for %s -- escalating",
                status, url,
            )
            return None
        content_type = self._response_header(response, "content-type")
        lowered_content_type = content_type.lower()
        if "html" not in lowered_content_type:
            # BINARY DOCUMENTS FIRST, and the order is load-bearing: the OOXML
            # content-types contain the substring "xml" (inside
            # "openxmlformats"), so the structured-text branch below matched a
            # .docx/.xlsx and served its raw zip bytes as decoded text -- not a
            # decline the ladder could escalate past, but mojibake returned as
            # though it were the document's content.
            document = self._document_result(response, content_type)
            if document is not None:
                return self._with_next_page(document, response)
            if self._is_structured_text_content_type(lowered_content_type) and not (
                self._body_is_binary(response)
            ):
                return self._with_next_page(
                    self._structured_text_result(response, content_type), response
                )
            return None

        html_text = response.text
        if self._looks_like_spa(html_text):
            return None
        # ...and a refusal wearing a 200 is not the page either. The status gate
        # cannot see it, and the SPA gate measures only size, so without this a
        # block page is served as content and the run answers from it.
        if self._looks_like_soft_block(html_text):
            logger.debug("FetchLadder: static rung refused a soft-block body for %s", url)
            return None

        parser = _HTMLToMarkdown(base_url=response.url)
        try:
            parser.feed(html_text)
            parser.close()
        except Exception as exc:  # noqa: BLE001 - unparsable HTML falls through
            logger.debug("FetchLadder: HTML->markdown parse failed for %s: %s", url, exc)
            return None

        # Counts go in metadata as PLAIN INTS so a trace/log reader sees them
        # without touching the model; the model itself rides `tables`. A page
        # whose <table>s were all unresolvable (layout soup, one column, no
        # cells) says so and REPORTS NO COUNT rather than inventing one.
        table_meta: Dict[str, Any] = {}
        if parser.tables:
            table_meta["table_count"] = len(parser.tables)
            table_meta["table_shapes"] = [
                [t.n_rows, t.n_cols] for t in parser.tables
            ]
        elif "<table" in html_text.lower():
            table_meta["table_unmodelled"] = True

        # HTML pagination is the COMMON case -- forum threads, search results, a
        # docs index -- and it was the one the first cut of this left out.
        return self._with_next_page(FetchResult(
            content_html=html_text,
            markdown=parser.markdown,
            links=parser.links,
            tables=parser.tables,
            metadata={
                # The FULL head contract (REG-READ33): title/description plus
                # the OpenGraph set, canonical and language. This rung used to
                # emit only the first two, so a page the ladder could serve
                # browserlessly came back with fewer fields than the same page
                # routed to the browser -- a capability cliff the caller could
                # neither see nor ask about.
                **parser.page_metadata,
                **table_meta,
            },
            provenance=Provenance(
                method="static",
                source_url=response.url,
                fetched_at=time.time(),
                status=response.status_code,
                engine="httpx",
                ua_escalated=bool(getattr(response, "ua_escalated", False)),
            ),
        ), response)

    # ------------------------------------------------------------------
    # Rung 3.5: rendering proxy (browserless anti-bot/SPA bypass)
    # ------------------------------------------------------------------

    #: UA for the reader-proxy request. Uses Agent-Reach web.py's exact partial
    #: shape (no Chrome/Safari version suffix): r.jina.ai serves 200 for this and
    #: a bare UA, but 403s a full "...Chrome/120 Safari/537.36" UA. The proxy,
    #: not Hydra, fetches the target.
    _READER_PROXY_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

    async def _from_reader_proxy(
        self,
        url: str,
        *,
        sdk: Any,
        session_id: Optional[str],
        want: str,
        schema: Optional[Any],
        authenticated: bool,
        _shared: Optional[Dict[str, Any]] = None,
    ) -> Optional[FetchResult]:
        """Rung 3.5: a browserless rendering-proxy fallback. When the direct
        static rung could not serve *url* (anti-bot 403 / SPA-only shell /
        transport failure), route the READ through a configurable reader proxy
        (default ``https://r.jina.ai/{url}``) that renders JS + defeats basic
        anti-bot and returns clean markdown -- so a heavy/defended page still
        resolves WITHOUT launching a browser (the Agent-Reach ``web.py`` pattern,
        MIT).

        Scope + policy: only document reads (``want="markdown"``); operator-gated
        (``config.reader_proxy_enabled``, default on). RESPECTS robots.txt by
        default -- a target the site's robots disallows is NOT proxied
        (preserving Hydra's honest-refusal posture), so this bypasses ANTI-BOT,
        not robots. Returns ``None`` (never raises) whenever it cannot serve, so
        the caller falls through to the browser rung.
        """
        if want != "markdown":
            return None
        # AN AUTHENTICATED URL IS ITSELF THE SECRET, so it can never be handed to
        # a third party to fetch. This rung renders a page by asking someone else
        # to retrieve it -- `proxy_url = template.replace("{url}", target)` below,
        # against `https://r.jina.ai/{url}` by default -- which discloses the
        # whole target: path, query string, and any session or token inside it.
        #
        # The `authenticated` flag was threaded into this signature and NEVER
        # READ: the identifier appeared exactly once in this function, on its own
        # parameter line. And it is not decorative -- production sets it, at
        # `sdk.py:4295` (crawl) and `sdk.py:4464` (export_to_pydantic) -- so a
        # user crawling or extracting from a signed-in page had every one of
        # those URLs disclosed, by default, in a product badged local-first.
        # Wave Zero Z8.
        #
        # A REFUSAL, not a redaction: there is no safe way to ask someone else to
        # fetch a private URL. Checked FIRST, before robots or the proxy template,
        # so nothing is even computed from the secret. The ladder falls through to
        # the rungs that keep the request inside this process -- local_file,
        # cache, static, and the browser -- so an authenticated read still has
        # every route that does not leak.
        if authenticated:
            logger.info(
                "FetchLadder: not routing an authenticated URL through the "
                "reader proxy -- the url itself would be disclosed to %s",
                str(
                    getattr(getattr(sdk, "config", None), "reader_proxy_url", "")
                    or ""
                ).split("/{url}")[0]
                or "a third party",
            )
            return None
        # A page the static rung declined AS A JS SHELL cannot be rescued by
        # fetching the same server HTML through a proxy: whatever only exists
        # after JavaScript runs is absent from both. Serving it here ends the
        # ladder and strands the page one rung short of the browser that would
        # have rendered it -- measured on R03, 4,930 chars of chrome accepted as
        # content while `browser=False` and the population never appeared.
        # ...but ONLY when something behind this rung can render. `fetch()` ends
        # with `_from_browser`; `fetch_document()` is (cache, static,
        # reader_proxy) and returns None if this rung declines.
        #
        # ⚠ THE FLAG IS INERT IN PRODUCTION, and the sentence that used to sit
        # here -- "declining there strands the read entirely" -- is false as a
        # matter of measured fact. `fetch()` is the only setter of
        # `browser_rung_follows` and has NO production caller (see the module
        # docstring), so this branch never runs outside tests. And every one of
        # the six production callers of `fetch_document` ESCALATES or degrades
        # on None rather than stranding: `_web_read` returns a refusal that
        # names `navigate`, `_direct_structured_fetch` falls through to the
        # browser tiers, the browserless rescue moves on to the API fallback.
        # What declining there would really cost is a driver round trip, not the
        # read -- and what it would cost EVERYWHERE is every SPA page the proxy
        # renders correctly, which is why it is still not enabled here.
        if _shared is not None and _shared.get("browser_rung_follows") and (
            self._reader_proxy_should_decline(_shared)
        ):
            logger.info(
                "FetchLadder: %s is a JS shell -- standing aside for the browser "
                "rung rather than proxying the same unrendered html", url,
            )
            return None
        config = getattr(sdk, "config", None)
        if not bool(getattr(config, "reader_proxy_enabled", False)):
            return None
        template = str(getattr(config, "reader_proxy_url", "") or "")
        if "{url}" not in template:
            return None
        target = url if url.startswith(("http://", "https://")) else ("https://" + url)

        # Respect robots on the TARGET (not the proxy host): bypass anti-bot, not
        # robots. A disallow here falls through -- same posture as the static rung.
        robots = self._get_robots_policy(sdk)
        try:
            if not await robots.allowed(target):
                logger.info(
                    "FetchLadder: robots.txt disallows %s -- not routing through "
                    "the reader proxy", target
                )
                return None
        except Exception as exc:  # noqa: BLE001 - robots fails open, mirror static rung
            logger.debug("FetchLadder: reader-proxy robots check raised for %s: %s", target, exc)

        proxy_url = template.replace("{url}", target)
        try:
            egress = self._get_egress_policy(sdk)
            response = await egress.fetch(
                "GET",
                proxy_url,
                headers={"User-Agent": self._READER_PROXY_UA, "Accept": "text/plain"},
                # A rendering proxy renders JS before responding, so it needs a
                # longer budget than a plain GET (the 10s default times out on a
                # heavy page -- Agent-Reach's web.py uses 30s).
                timeout=30.0,
            )
        except Exception as exc:  # noqa: BLE001 - any transport failure falls through
            logger.debug("FetchLadder: reader-proxy fetch failed for %s: %s", target, exc)
            return None
        if getattr(response, "status_code", 0) != 200:
            return None
        text = getattr(response, "text", "") or ""
        if self._proxy_returned_nothing(text):
            return None
        # The proxy renders nothing and the proxy renders PARTIALLY are two
        # different self-reports, and only the first was being read. See
        # `_proxy_declared_incomplete`.
        if self._proxy_declared_incomplete(text):
            logger.info(
                "FetchLadder: the reader proxy declared its render of %s incomplete "
                "-- declining %d chars rather than serving a partial page",
                target, len(text),
            )
            return None
        # ...and the proxy can also fail to render while claiming nothing at all.
        # Judged on the OUTPUT against the shell we already hold: see
        # `_proxy_added_nothing`. This is the R03 case -- 4,220 chars of chrome
        # served for a page whose answer only exists after JS, which ENDED the
        # ladder and kept the browser from ever running.
        if self._proxy_added_nothing(text, _shared):
            logger.info(
                "FetchLadder: the reader proxy returned no more of %s than its own "
                "unrendered shell already contained -- declining %d chars so a rung "
                "that can render it gets the chance",
                target, len(text),
            )
            return None
        # THE PROXY'S MARKDOWN CARRIES ITS LINKS -- parse them out. This rung
        # returned `links=[]` unconditionally while the static and browser rungs
        # both populate them, so a page served here reached the agent with no
        # navigable next hop at all. MEASURED: dictionary.cambridge.org's
        # homepage came back through this rung with 0 links, and a run that had
        # been asked for a specific word therefore reported "the retrieved
        # content does not provide" it while the entry sat one link away.
        #
        # The proxy emits ordinary markdown, so the links are already there in
        # `[text](url)` form -- this recovers what was being thrown away rather
        # than fetching anything more.
        # THE ENVELOPE IS THE PROXY TALKING ABOUT THE PAGE, NOT THE PAGE.
        # Serving it as markdown meant a third party's metadata arrived as
        # content, and the same page read through the static rung came back a
        # different SHAPE. MEASURED end to end on R03: the answer to "India's
        # total population for the most recent year" was
        # "Published Time: Mon, 29 Jun 2026 11:56:45 GMT", status=completed.
        page_markdown, envelope = self._strip_proxy_envelope(text)
        # ...but the TITLE is the page, not the framing.
        #
        # ⚠ REGRESSION THIS BLOCK'S FIRST VERSION SHIPPED. Stripping the envelope
        # moved the title into `metadata`, and `llm_policy._snippet_text` renders
        # `content · text · extracted_data · markdown · data · answer · value ·
        # result · details` -- NOT `metadata`. So the title stopped reaching the
        # driver at all. MEASURED A/B on the real https://example.com/, whose only
        # occurrence of its own heading was the envelope's Title: line:
        #     before the strip  367 chars, "Example Domain" PRESENT
        #     after the strip   150 chars, "Example Domain" ABSENT
        #
        # `URL Source:` / `Published Time:` / `Markdown Content:` are the proxy
        # talking about the page. The title is the page's own, and every other
        # rung's markdown carries it (the static rung renders the h1), so it goes
        # back as a heading -- restoring the rung's parity, not adding a flourish.
        proxy_title = envelope.get("title") or ""
        if proxy_title and proxy_title.lower() not in page_markdown[:300].lower():
            page_markdown = f"# {proxy_title}\n\n{page_markdown}"
        proxy_links = [
            match.group(1)
            for match in re.finditer(r"\]\((https?://[^\s)]+)\)", page_markdown)
        ]
        deduped: list[str] = []
        seen_links: set[str] = set()
        for link in proxy_links:
            if link not in seen_links:
                seen_links.add(link)
                deduped.append(link)
        return FetchResult(
            content_html=None,
            markdown=page_markdown,
            links=deduped,
            metadata={
                "reader_proxy": proxy_url,
                "reader_proxy_target": target,
                # Lifted, never discarded: a title is real information, it just
                # is not the page's own first line.
                **envelope,
            },
            provenance=Provenance(
                method="reader_proxy",
                source_url=target,
                fetched_at=time.time(),
                status=getattr(response, "status_code", 200),
                engine="reader_proxy",
            ),
        )

    # ------------------------------------------------------------------
    # Rung 4: browser (last resort, unconditional)
    # ------------------------------------------------------------------

    async def _from_browser(
        self,
        url: str,
        *,
        sdk: Any,
        session_id: Optional[str],
        want: str,
        schema: Optional[Any],
        authenticated: bool,
        _shared: Optional[Dict[str, Any]] = None,
    ) -> Optional[FetchResult]:
        """Rung 4 (last resort, unconditional): drive a full Playwright
        page via ``sdk._with_page`` + Head 2's ``AXTreeCompiler`` — the
        same composition ``HydraSDK.scrape`` already uses. Never itself
        returns ``None``: there is no further rung to fall back to, so a
        failure here propagates as an exception rather than being
        silently swallowed.

        Bug #4(b): navigation (``HydraSDK._execute_browser_navigation``)
        already waits for ``networkidle``, but that is not enough for a
        page whose real content is injected by a ``setTimeout``-style JS
        delay with no further network activity (e.g.
        quotes.toscrape.com/js-delayed/) -- ``networkidle`` is satisfied
        long before the delayed content renders. ``wait_for_rendered_content``
        adds one more short, CAPPED poll for the body's visible text
        growing past a bare-shell size before extraction.
        """
        async with sdk._with_page(url, "fetch_ladder") as (page, _sid):
            await wait_for_rendered_content(page)
            html_text = await page.content()

            markdown_text: Optional[str] = None
            compiler = getattr(sdk, "compiler", None)
            if compiler is not None:
                tree_results = await compiler.compile_tree(page)
                simplified = tree_results.get("simplified")
                if simplified is not None:
                    markdown_text = compiler.to_markdown(simplified)

            links: List[str] = []
            executor = getattr(sdk, "executor", None)
            if executor is not None:
                try:
                    links = await executor._extract_links(page)
                except Exception as exc:  # noqa: BLE001 - best-effort links
                    logger.debug("FetchLadder: browser link extraction failed for %s: %s", url, exc)
                    links = []

            try:
                title = await page.title()
            except Exception:  # noqa: BLE001
                title = ""

        return FetchResult(
            content_html=html_text,
            markdown=markdown_text,
            links=links,
            metadata={"title": title},
            provenance=Provenance(
                method="browser",
                source_url=url,
                fetched_at=time.time(),
                engine="chromium",
            ),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _looks_like_soft_block(self, html: Optional[str]) -> bool:
        """Whether *html* is a refusal wearing a 200.

        `status_is_servable` (`provenance.py:164`) owns "may this body be served,
        given its STATUS", and its docstring records the case it was built for:
        g2.com answering 403 with 1,704 bytes and 43 visible chars, enough that
        the SPA check called it a real page. That fix covered a 403.

        A **200** carrying the same refusal has no check at all: on a 2xx the
        static rung's only content-quality gate is `_looks_like_spa`, which
        measures visible-text SIZE and nothing else -- and a block page has more
        than the 25 characters that gate needs, so it is served as the page. The
        run does not fail; it answers from the blocker's words, which is the
        worst outcome available.

        ⚠ THE FALSE WALL IS THE BIGGER RISK AND SHAPES THIS RULE. A page ABOUT
        access control legitimately contains "access denied", and refusing it
        would turn a working read into a wall -- worse than the defect. So the
        rule is a refusal phrase AND a content-light page, which is this
        function's own existing idiom rather than a new invention.

        Fails OPEN on anything it cannot parse: absence of evidence is not
        evidence of a block, and here a false positive is a wall.
        """
        if not html:
            return False
        parser = _HTMLToMarkdown(base_url="about:blank")
        try:
            parser.feed(html)
            parser.close()
        except Exception:  # noqa: BLE001 - unparsable input is not a block
            return False
        visible = parser.visible_text or ""
        if len(visible) > _SOFT_BLOCK_MAX_VISIBLE:
            # Real content. A phrase in here is a page discussing refusals.
            return False
        lowered = visible.lower()
        return any(phrase in lowered for phrase in _SOFT_BLOCK_PHRASES)

    def _looks_like_spa(self, html: Optional[str]) -> bool:
        """Return ``True`` if *html* looks like a JS-only SPA shell (an
        (almost) empty body / a root ``<div>`` plus ``<script>`` tags and
        little else), OR an AJAX-loading placeholder shell whose real
        content never arrived server-side, rather than real server-rendered
        content.

        Several independent heuristics, any of which is sufficient:

        1. (Original) Strip ``<script>``/``<style>``/``<head>``/
           ``<noscript>`` and measure the remaining visible text; a real
           server-rendered page (even a sparse one) has meaningfully more
           than a bare root-div shell, whose visible text is empty or
           near-empty.
        2. A well-known framework mount rendered EMPTY in the static HTML,
           a content-light framework-attribute page, a "please enable
           JavaScript" ``<noscript>`` fallback, or a script-heavy/
           content-light page (the real data lives in an inline
           ``<script>`` that dwarfs the rendered text).
        3. (Bug #4a) A page can have substantial surrounding chrome
           (nav/footer) and still be a loading shell: BOTH a loading/spinner
           marker element (e.g. ``id="loading"``) AND an empty designated
           data-mount container (e.g. ``<div class="quotes"></div>``,
           ``<tbody id="table-body"></tbody>``) are present -- exactly what
           quotes.toscrape.com/scroll and
           scrapethissite.com/pages/ajax-javascript each serve
           server-side. Requiring BOTH signals (rather than either alone)
           keeps this from mis-flagging a real content-rich page that merely
           happens to use a "loading" class/id for an unrelated widget.
        """
        if not html:
            return True
        parser = _HTMLToMarkdown(base_url="about:blank")
        try:
            parser.feed(html)
            parser.close()
        except Exception:  # noqa: BLE001 - unparsable input is not confidently a SPA
            return False
        visible = parser.visible_text
        # (1) Near-empty body -> a bare shell (the original signal).
        if len(visible) < _SPA_TEXT_THRESHOLD:
            return True

        lowered = html.lower()
        # (2) A well-known framework mount rendered EMPTY in the static HTML
        #     (React/Next/Vue/Nuxt/Angular/Svelte/Quasar) -> content is JS-injected.
        for _mount in ("root", "app", "__next", "__nuxt", "q-app", "svelte", "__layout"):
            if re.search(
                r'<div[^>]*id=["\']' + _mount + r'["\'][^>]*>\s*</div>', lowered
            ):
                return True
        # A framework attribute on a content-light page (SSR-disabled shell).
        if ("data-reactroot" in lowered or "ng-version" in lowered or "ng-app" in lowered) and len(visible) < 400:
            return True
        # (3) A "please enable JavaScript" <noscript> fallback -> JS-required,
        #     but ONLY on a content-light page. A genuine JS-only shell pairs
        #     the notice with (near-)empty server-rendered content; a
        #     content-rich server-rendered page (Wikipedia, MDN, and countless
        #     others carry a <noscript> "enable JavaScript" notice for an
        #     optional widget while shipping hundreds of KB of real text) is
        #     NOT a shell. Without this ``visible < 400`` ceiling -- the same
        #     one heuristics (2b)/(4) already use -- this branch mis-flagged
        #     every such page as an SPA and forced tier D to concede to a
        #     browser (the C7/C8 divergence: a server-rendered docs/article
        #     page that the static rung must serve browserlessly).
        if len(visible) < 400 and "<noscript" in lowered and "javascript" in lowered and any(
            w in lowered for w in ("enable", "required", "turn on", "activate")
        ):
            return True
        # (4) Script-heavy / content-light: the real data lives in an inline
        #     <script> (a data array + a DOM-building loop) that dwarfs the
        #     rendered text. The visible<400 ceiling keeps content-rich static
        #     pages (lots of real text) from ever tripping this.
        if len(visible) < 400:
            script_len = sum(
                len(m)
                for m in re.findall(
                    r"<script[^>]*>(.*?)</script>", html, re.DOTALL | re.IGNORECASE
                )
            )
            if script_len > 2000:
                return True
        # (5) Bug #4a: an AJAX-loading placeholder shell -- a loading/spinner
        #     marker AND an empty designated data-mount container, together.
        #
        #     BOUNDED, like every other heuristic here. A loading shell is a
        #     page whose content never ARRIVED; a page carrying a page's worth
        #     of text is not one, however many lazy widgets it also ships. Both
        #     of this branch's signals are near-certain on a large site:
        #     `class="loading"` is an ordinary CSS hook, and
        #     `_has_empty_data_container` matches its markers as SUBSTRINGS, so
        #     an empty `<i class="searchBarForm_arrowDown">` icon glyph matches
        #     "row" and `mainNavSubItem_icon` matches "item".
        #
        #     MEASURED live: wine.com's archived capture -- 3,174,473 bytes of
        #     html surfacing 47,428 visible chars of real catalogue -- was
        #     discarded here as "content that never arrived", so the caller saw
        #     None and read it as an empty site. en.wikipedia.org/wiki/Wine
        #     (216,781 visible) ALREADY matches the empty-container half; only
        #     its absent spinner saves it. The two real shells this branch was
        #     built for measure 165 (quotes.toscrape.com/scroll) and 863
        #     (scrapethissite.com ajax-javascript) visible chars live, both
        #     comfortably under the bound.
        #
        #     The bound is `_BROWSERLESS_RESCUE_MIN_CHARS`, this project's
        #     EXISTING definition of "too thin to be the answer" -- not a new
        #     constant, and not a second definition of thin.
        if (
            len(visible) < self._wall_signals()[1]
            and self._has_loading_indicator(html)
            and self._has_empty_data_container(html)
        ):
            return True
        # (6) A MODERN framework shell ships real nav/footer chrome, so every
        #     heuristic above -- all gated on visible<400 -- is blind to it.
        #     Measured on real pages: kayak 1,540,950 bytes of html for 2,373
        #     visible chars (ratio 0.0015, id="root"); cleartrip 322,428 for
        #     10,105 (0.0313, id="__next"). Both were accepted as server-rendered,
        #     so the browser rung never ran and the answer came from the menus.
        #
        #     Absolute length cannot separate these -- cleartrip carries MORE
        #     text than books.toscrape (1,863), which IS the whole page. The
        #     visible/html RATIO does, and it is only ever consulted for a page
        #     that also carries a framework mount marker, so a server-rendered
        #     page (no marker) can never be dragged into the browser rung by it.
        if self._framework_mount_ratio_shell(html, visible):
            return True
        return False

    #: Below this share of html bytes surfacing as visible text, a page that also
    #: carries a framework mount marker is a shell whose content never rendered.
    #: Measured separation: shells 0.0015-0.0313, server-rendered 0.0363-0.1206.
    _SPA_TEXT_HTML_RATIO = 0.034

    #: Marks a page as framework-mounted. Consulted ONLY together with the ratio
    #: above -- a marker alone would drag server-rendered Next.js into the browser.
    _FRAMEWORK_MOUNT_MARKERS = (
        'id="root"', "id='root'", 'id="__next"', "id='__next'",
        "data-reactroot", "data-reactid", 'id="app"', "id='app'",
        "ng-version", "ng-app", "data-v-app",
    )

    def _framework_mount_ratio_shell(self, html: str, visible: str) -> bool:
        """A framework-mounted page whose visible text is a rounding error."""
        if not html:
            return False
        lowered = html.lower()
        if not any(marker in lowered for marker in self._FRAMEWORK_MOUNT_MARKERS):
            return False
        return (len(visible) / len(html)) < self._SPA_TEXT_HTML_RATIO

    @staticmethod
    def _has_loading_indicator(html: str) -> bool:
        """Return ``True`` if *html* contains an element whose ``id`` or
        ``class`` attribute has a token that IS (exactly, not merely a
        substring match) a known loading/spinner marker."""
        for match in _ATTR_VALUE_RE.finditer(html):
            tokens = match.group(1).split()
            if any(token.lower() in _LOADING_MARKER_TOKENS for token in tokens):
                return True
        return False

    @staticmethod
    def _has_empty_data_container(html: str) -> bool:
        """Return ``True`` if *html* contains a completely empty element
        (no text, no child tags between its open and close tag) whose
        ``id``/``class`` names a data-ish container (e.g. ``quotes``,
        ``table-body``, ``results``)."""
        for _tag, attr_value in _EMPTY_CONTAINER_RE.findall(html):
            lowered = attr_value.lower()
            if any(marker in lowered for marker in _DATA_CONTAINER_MARKERS):
                return True
        return False

    #: The rendering proxy's envelope. It emits `Markdown Content:` followed by
    #: the page, so an empty body after this marker means the fetch produced
    #: nothing -- whatever the reason it gives above it.
    _PROXY_BODY_MARKER = "Markdown Content:"

    @classmethod
    def _proxy_returned_nothing(cls, text: Optional[str]) -> bool:
        """True when the proxy answered 200 but rendered no page.

        MEASURED live 2026-08-08 on the two classes this project had written off
        as anti-bot terminals. Both answer HTTP 200 with a body like:

            Title: github.com
            URL Source: https://github.com/signup
            Warning: This page maybe requiring CAPTCHA, please make sure you
                     are authorized to access this page.
            Markdown Content:

        179 bytes for github.com/signup, 187 for wine.com -- and `Markdown
        Content:` is EMPTY. The proxy is reporting that it got nothing. The
        rung only checked `status_code != 200` and `not text.strip()`, and this
        is 200 and non-empty (a header plus a warning), so it was served as the
        page. A rung that returns a result ends the ladder, so `_from_browser`
        -- which sits immediately after and can actually render -- never ran.

        THIRD INSTANCE OF ONE CLASS in this file: `_from_static` returned a 403
        block page as content (607901d), this rung served a rendering of an
        unrendered SPA shell (`_reader_proxy_should_decline`), and now this.
        Each hides the need for the next rung, because non-empty content looks
        like success to every downstream check -- which is exactly how
        C17b/C18 came to be recorded as "IP reputation, only CDP attach can
        help" when the browser rung had simply never been reached.

        Judged on the ENVELOPE rather than the warning text, so it catches any
        empty render and not just today's CAPTCHA wording. A response carrying
        real content after the marker is untouched even if it also warns, and a
        response with no marker at all is untouched -- absence of evidence never
        declines.
        """
        body = str(text or "")
        if not body.strip():
            return True
        marker = body.rfind(cls._PROXY_BODY_MARKER)
        if marker == -1:
            return False
        return not body[marker + len(cls._PROXY_BODY_MARKER):].strip()

    #: What the proxy says when it knows it did not finish rendering. Kept as the
    #: load-bearing PHRASE rather than the whole sentence: the surrounding advice
    #: ("consider explicitly specify a timeout") is upstream's to reword, but a
    #: renderer cannot say "not yet fully loaded" and mean anything else.
    _PROXY_INCOMPLETE_MARKERS = ("not yet fully loaded",)

    @classmethod
    def _proxy_declared_incomplete(cls, text: Optional[str]) -> bool:
        """True when the proxy's OWN envelope says the render never finished.

        MEASURED live 2026-08-13 on ``https://quotes.toscrape.com/js/``. The
        static rung fetched 5,806 bytes (254 visible chars), ``_looks_like_spa``
        said True and it correctly declined -- and the quote text the task wanted
        was in those bytes. This rung then served 526 chars whose header reads,
        verbatim::

            Warning: This page maybe not yet fully loaded, consider explicitly
                     specify a timeout.

        followed by 256 chars of nav chrome and no quote. The upstream is TELLING
        us the render is incomplete and we published it as the page.

        Sibling of :meth:`_proxy_returned_nothing`, not a widening of it: that
        one asks "is the body after the marker EMPTY", and here it is not, so it
        answers False and the shell goes out. Same class though -- the fourth in
        this file -- and the same failure mode every time: a rung accepting an
        upstream's report of its own failure as content, which ends the ladder
        and starves the rung behind it that could have rendered the page.

        UNCONDITIONAL, like its sibling, because the selectivity was measured
        rather than assumed: eight live URLs through r.jina.ai on 2026-08-13
        produced this marker exactly ONCE -- on the one page whose content was
        missing. quotes.toscrape.com/scroll, books.toscrape.com, wikipedia,
        news.ycombinator.com, python.org/downloads, github.com/python/cpython and
        MDN all came back with 1,064-188,977 body chars and no header warning at
        all. Declining on it therefore costs the common path nothing.

        Judged on the ENVELOPE -- the header region above the FIRST
        ``Markdown Content:`` -- so a page whose own prose quotes the phrase is
        untouched, and a response with no envelope at all is untouched. The other
        warning that rides the same response, "This is a cached snapshot", is
        about STALENESS and is deliberately not disqualifying: a stale page is
        still a rendered page.
        """
        body = str(text or "")
        header, marker, _rest = body.partition(cls._PROXY_BODY_MARKER)
        if not marker:
            return False
        lowered = header.lower()
        return any(m in lowered for m in cls._PROXY_INCOMPLETE_MARKERS)

    def _reader_proxy_should_decline(self, shared: Optional[Dict[str, Any]]) -> bool:
        """True when the shared raw HTML is a JS shell, so the proxy must stand aside.

        MEASURED live on R03 (data.worldbank.org): html=1,161,755 visible=6,498
        ratio=0.0056, `_looks_like_spa` True, and `_from_static` correctly
        declined. `_from_reader_proxy` then served markdown of THAT SAME
        UNRENDERED HTML -- 4,930 chars of chrome with no population in it -- and
        because a rung that returns a result ends the ladder, `_from_browser`
        never ran. The run answered "the corresponding population value is
        missing" in 4 steps with browser=False.

        A proxy that fetches the same server HTML cannot conjure content that
        only exists after JavaScript runs. Serving its output for a known shell
        does not merely fail to help -- it HIDES the need for the browser,
        because non-empty content looks like success to every downstream check.

        Uses `_looks_like_spa`, the same predicate that made `_from_static`
        decline one rung earlier: one opinion about what a shell is, not two.
        Absence of evidence is never a decline -- with no raw HTML on the shared
        dict this returns False and the rung behaves exactly as it always did.
        """
        html = self._shared_html(shared)
        return self._looks_like_spa(html) if html else False

    @staticmethod
    def _shared_html(shared: Optional[Dict[str, Any]]) -> str:
        """The raw shell HTML this ladder call already fetched, or ``""``.

        One owner for "what HTML do we already hold", used by both the input-level
        decline and the output-level one below, so the two can never disagree
        about whether there is anything to judge.
        """
        if not shared:
            return ""
        response = shared.get("raw")
        html = getattr(response, "text", None) if response is not None else None
        if not isinstance(html, str) or not html.strip():
            raw_html = shared.get("raw_html")
            html = raw_html if isinstance(raw_html, str) else None
        return html if isinstance(html, str) and html.strip() else ""

    #: Envelope header fields worth keeping. `url_source` is deliberately absent
    #: -- `provenance.source_url` already owns where the content came from, and a
    #: second copy under a different name is exactly how two sources of truth start.
    _PROXY_ENVELOPE_FIELDS = {"title": "title", "published time": "published_time"}

    @classmethod
    def _strip_proxy_envelope(cls, text: str) -> tuple[str, Dict[str, str]]:
        """Split the proxy's header block off the page it rendered.

        Returns ``(page_markdown, envelope_fields)``. The boundary is the proxy's
        own ``Markdown Content:`` marker -- the SAME constant
        `_proxy_returned_nothing` already treats as the end of the envelope, so
        there is one opinion about where the page begins, not two.

        Only the region ABOVE the marker is the proxy's. A page whose own prose
        says "Title:" after the marker keeps it, and a response with no marker at
        all is returned unchanged, byte for byte -- the proxy does not always emit
        an envelope, and a rung must not invent one to strip.
        """
        if not isinstance(text, str) or cls._PROXY_BODY_MARKER not in text:
            return (text if isinstance(text, str) else ""), {}
        head, _, body = text.partition(cls._PROXY_BODY_MARKER)
        fields: Dict[str, str] = {}
        for line in head.splitlines():
            key, sep, value = line.partition(":")
            if not sep:
                continue
            mapped = cls._PROXY_ENVELOPE_FIELDS.get(key.strip().lower())
            if mapped and value.strip() and mapped not in fields:
                fields[mapped] = value.strip()
        return body.lstrip("\n"), fields

    def _proxy_added_nothing(
        self, text: Optional[str], shared: Optional[Dict[str, Any]]
    ) -> bool:
        """True when the proxy came back with no more than the shell we ALREADY had.

        The fifth instance of this module's stated class -- a rung accepting an
        upstream's report of its own failure as content -- and the first judged on
        the rung's OUTPUT rather than its input.

        MEASURED LIVE on R03, `data.worldbank.org/indicator/SP.POP.TOTL`:
        html=1,158,592, shell visible=7,060, `_looks_like_spa` True, and the proxy
        returned 4,220 chars containing **zero** occurrences of "India". The
        population figure the read existed to find was simply absent, and because a
        rung that returns a result ends the ladder, the browser never ran.

        ⚠ WHY THIS IS NOT `_reader_proxy_should_decline` AGAIN. That one decides on
        the INPUT ("the shell is a JS shell, stand aside") and is deliberately inert,
        because its premise contradicts this rung's own docstring: the proxy DOES
        render JS, and declining every static-declared shell would suppress a rung
        that returns real content on every SPA it renders correctly. R03 shows the
        proxy SOMETIMES fails to render, not that it cannot.

        So the shell's own visible text becomes the floor the proxy has to clear. A
        proxy that really did render the page clears it easily; one that re-rendered
        the same chrome cannot. That is what makes this safe to run live where the
        input check was not.

        The floor is the shell's VISIBLE text, never its HTML -- R03's HTML is 1.1MB
        of script, and comparing against that would decline every page this rung has
        ever served. Absence of evidence is never a decline: with no shell HTML the
        rung behaves exactly as it always did.
        """
        html = self._shared_html(shared)
        if not html or not self._looks_like_spa(html):
            return False
        if not isinstance(text, str) or not text.strip():
            return False
        parser = _HTMLToMarkdown(base_url="about:blank")
        try:
            parser.feed(html)
            parser.close()
        except Exception:  # noqa: BLE001 - unparsable shell gives us no floor
            return False
        floor = len(parser.visible_text.strip())
        if floor <= 0:
            return False
        body = text
        if self._PROXY_BODY_MARKER in body:
            body = body.split(self._PROXY_BODY_MARKER, 1)[1]
        return len(body.strip()) <= floor

    async def _get_raw(
        self, url: str, sdk: Any, shared: Optional[Dict[str, Any]]
    ) -> Optional[Any]:
        """Perform (at most once per ``fetch()`` call) a plain HTTP GET of
        *url*, honoring ``RobotsPolicy``/``RateLimiter``, via
        ``hydra_aci.egress.EgressPolicy`` (the same SSRF-safe pinned-DNS
        request path used elsewhere, rather than a bare
        ``httpx.AsyncClient``).

        Cached in *shared* (keyed ``"raw"``) so ``_from_api`` and
        ``_from_static`` never issue two live GETs — and never double-
        charge the per-domain rate limiter — for the same URL within one
        ``fetch()`` call. Returns ``None`` (never raises) on a
        robots-disallow or any fetch failure; both rungs treat that as
        "fall through to the next rung".
        """
        if shared is not None and "raw" in shared:
            return shared["raw"]
        result = await self._fetch_raw_uncached(url, sdk)
        if shared is not None:
            shared["raw"] = result
        return result

    async def _fetch_raw_uncached(self, url: str, sdk: Any) -> Optional[Any]:
        robots = self._get_robots_policy(sdk)
        try:
            if not await robots.allowed(url):
                logger.info("FetchLadder: robots.txt disallows %s -- skipping static/api rungs", url)
                return None
        except Exception as exc:  # noqa: BLE001 - RobotsPolicy itself fails open; mirror that here
            logger.debug("FetchLadder: robots check raised for %s: %s", url, exc)

        limiter = self._get_rate_limiter(sdk)
        parsed = urllib.parse.urlparse(url)
        domain = parsed.netloc or url

        try:
            await limiter.acquire(domain)
            egress_policy = self._get_egress_policy(sdk)
            # ONE request. A refused identity is retried by `EgressPolicy`
            # itself, which is where the User-Agent is chosen, so every caller
            # gets it -- the executor's api path did not, back when this rung
            # owned its own retry.
            #
            # What used to sit here retried a 403 with
            # `Mozilla/5.0 (compatible; HydraACI-Fetcher/1.0; ...)`. MEASURED
            # across ten hosts, that string scored IDENTICALLY to the default on
            # every one of them (500/500, 403/403, 404/404, 200/200): it is the
            # default wearing a different product name, and a WAF that refuses
            # one bot string refuses the next. It cost an extra request per
            # refusal and never changed an outcome.
            # A document-sized cap. The default 2 MB was already cutting real
            # files (arXiv 1706.03762 is 2,215,244 bytes). Truncation past this
            # point is reported, not silent.
            #
            # ⚠ THIS CAP DOES NOT BOUND MEMORY, and raising it is not what made
            # that true. `EgressPolicy._fetch_unbounded` (egress.py:948-949)
            # does `bytes(response.content[:limit])` -- httpx has ALREADY read
            # the whole body into memory before the slice runs -- so `max_bytes`
            # discards bytes the fetch has finished paying for and never lowers
            # peak allocation. A hostile host can therefore force an allocation
            # bounded only by `_DOCUMENT_TOTAL_TIMEOUT_SECONDS` times its own
            # bandwidth: 90s on a fast link is hundreds of MB, per request.
            #
            # Nothing at THIS layer can fix it -- the allocation happens inside
            # egress, and passing a smaller number here would only discard more
            # of a body already in RAM. The fix is a streaming read
            # (`aiter_bytes` with a running total that aborts at the cap) in
            # `_fetch_unbounded`, which is that module's to make. Recorded here
            # because this is the caller that asks for 32 MB and would otherwise
            # look like the one that made the cap meaningless.
            response = await egress_policy.fetch(
                "GET",
                url,
                max_bytes=_MAX_DOCUMENT_BYTES,
                # A 32 MB budget with no clock on it is an unbounded await on a
                # stranger's cooperation. See _DOCUMENT_TOTAL_TIMEOUT_SECONDS.
                total_timeout=_DOCUMENT_TOTAL_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - any transport failure falls through
            logger.debug("FetchLadder: static GET failed for %s: %s", url, exc)
            return None
        return response

    @staticmethod
    def _response_header(response: Any, name: str) -> str:
        headers = getattr(response, "headers", {}) or {}
        lowered = name.lower()
        for key, value in headers.items():
            if str(key).lower() == lowered:
                return str(value)
        return ""

    #: Bug #5: non-HTML ``Content-Type`` substrings that identify a bare
    #: structured/text payload (JSON/XML/RSS/Atom/plain text) the static
    #: rung can serve browserless -- see ``_is_structured_text_content_type``.
    #: ``csv``/``tab-separated-values`` added for C-TABLES: a `.csv` URL is
    #: structured data, and without a marker here it fell through to "no rung
    #: served it" or arrived as unstructured text with no columns and no counts
    #: (DATA-10, DOC-36). ``"csv"`` also covers ``application/csv`` and
    #: ``text/comma-separated-values``, which real servers do send.
    _STRUCTURED_TEXT_CONTENT_TYPE_MARKERS = (
        "json", "xml", "rss", "atom", "text/plain", "csv", "tab-separated-values",
    )

    @classmethod
    def _is_structured_text_content_type(cls, lowered_content_type: str) -> bool:
        """Return ``True`` when *lowered_content_type* (already
        ``.lower()``-ed by the caller) names a bare structured/text
        response -- JSON, XML, RSS, Atom, or plain text -- rather than HTML.

        Callers already exclude anything containing ``"html"`` (including
        ``application/xhtml+xml``) before calling this, so an ``"xml"``
        match here is never an XHTML page in disguise.
        """
        return any(marker in lowered_content_type for marker in cls._STRUCTURED_TEXT_CONTENT_TYPE_MARKERS)

    @classmethod
    def _with_next_page(cls, result: FetchResult, response: Any) -> FetchResult:
        """Surface a paginated response's own "where page 2 is".

        A paginated API answers that in ``Link: <...>; rel="next"`` (RFC 8288),
        and nothing read it -- Link was parsed only for
        rel=describedby/service-desc. So a run that fetched page 1 of a result
        set had no way to know page 2 existed, and answered from a first page
        as though it were the whole set. The URL joins ``links`` as well as
        metadata, since a next hop nothing can navigate to is not much use.
        """
        next_url = cls._link_header_rel(cls._response_header(response, "link"), "next")
        if not next_url:
            return result
        result.metadata["next_url"] = next_url
        if next_url not in result.links:
            result.links.append(next_url)
        return result

    @staticmethod
    def _link_header_rel(header: str, relation: str) -> Optional[str]:
        """The target of ``rel=<relation>`` in an RFC 8288 Link header."""
        for part in (header or "").split(","):
            match = re.match(r"\s*<([^>]+)>\s*;\s*(.+)", part)
            if match is None:
                continue
            params = match.group(2).lower().replace('"', "").replace("'", "")
            if any(p.strip() == f"rel={relation}" for p in params.split(";")):
                return match.group(1).strip()
        return None

    @staticmethod
    def _body_is_binary(response: Any) -> bool:
        """True when the body is binary, whatever its Content-Type claims.

        Fixes the CLASS behind the .docx mojibake rather than that one header:
        the structured-text branch trusts a substring ("xml", "json", ...) in a
        header the server chose, so ANY binary payload labelled with one was
        decoded and served as text. Sniffing the bytes is a mechanism, so it
        holds for containers nobody has enumerated -- zip, gzip, images
        mislabelled ``text/plain``, protobuf -- instead of growing a keyword
        list one format at a time.
        """
        body = getattr(response, "body", None)
        if not isinstance(body, (bytes, bytearray)):
            return False
        head = bytes(body[:4096])
        if b"\x00" in head:
            return True
        try:
            head.decode("utf-8")
        except UnicodeDecodeError:
            # A multi-byte character can straddle the 4096-byte cut, so only a
            # failure that survives dropping the boundary bytes is real.
            try:
                head[:-4].decode("utf-8")
            except UnicodeDecodeError:
                return True
        return False

    @staticmethod
    def _document_result(response: Any, content_type: str) -> Optional[FetchResult]:
        """Serve a binary document (PDF/DOCX/XLSX) as text, browserless.

        ``document_pipeline.convert_document`` was a real, unit-tested parser
        with NO caller anywhere in the package, so every PDF, DOCX and XLSX on
        the web was unreachable through ``scrape``/``extract``/the ladder. It
        deliberately never fetches anything itself, and this rung already holds
        the bytes: ``EgressResponse.body`` is untouched by ``.text`` (a plain
        decoding property), so wiring it here costs no extra request.

        Returns ``None`` -- so the ladder escalates -- for anything that is not
        a document, and for a document that parsed to nothing. An empty
        extraction is a failed read, not a successful empty page.
        """
        body = getattr(response, "body", None)
        if not isinstance(body, (bytes, bytearray)):
            return None
        try:
            # The URL is EVIDENCE about the format, not decoration: measured
            # live, `raw.githubusercontent.com/.../titanic.csv` returns 200 with
            # `text/plain`, so a header-only decision modelled zero tables for a
            # 891-row CSV while the byte-identical file on a server that says
            # `text/csv` modelled it fine (DATA-10 / DOC-36).
            document = convert_document(
                bytes(body), content_type, source_url=getattr(response, "url", "") or ""
            )
        except UnsupportedDocumentType:
            return None  # not a document at all -- let the other branches try
        except Exception as exc:  # noqa: BLE001 - a corrupt document escalates
            logger.debug("FetchLadder: document conversion failed for %s: %s", content_type, exc)
            return None
        text = (document.markdown or document.text or "").strip()
        if not text:
            return None
        # A PARSER GAP MUST NOT BECOME A WRONG ANSWER. Measured live before the
        # PDF extractor was fixed, three real documents returned 2,276 / 56,282
        # / 613,015 characters of mojibake and embedded JavaScript -- all of it
        # served as content. This guard belongs at the serving boundary rather
        # than in any one parser, so a format Hydra parses badly in future
        # escalates instead of answering.
        #
        # ``printable_ratio`` is the parser's own definition rather than a
        # second one written here: ``str.isprintable()`` is False for EVERY
        # space character except U+0020, so a typeset document full of NO-BREAK
        # and EM SPACES scores against itself under a hand-rolled bar. One
        # owner, one meaning.
        ratio = printable_ratio(text)
        if ratio < 0.8:
            logger.info(
                "FetchLadder: document text from %s is %.0f%% printable -- declining "
                "rather than serving an unreadable extraction",
                getattr(response, "url", ""), 100.0 * ratio,
            )
            return None
        metadata: Dict[str, Any] = {
            "content_type": content_type,
            "document_backend": document.provenance.get("backend"),
            **document.structure,
        }
        if document.page_count is not None:
            metadata["page_count"] = document.page_count
        if getattr(response, "truncated", False):
            # Partial text beats no text, but the caller has to know it is
            # partial -- otherwise "the report does not mention X" is asserted
            # about a document nobody read all of.
            metadata["truncated"] = True
        # A PDF's link annotations are links, and this hardcoded ``[]`` meant
        # "what does this paper cite / link to" had no answer at all -- the
        # parser now harvests /URI actions (including the ones inside a
        # compressed object stream) and they belong in the SAME field an HTML
        # page's links arrive in, not in a document-only side channel.
        links = [
            link
            for link in (document.structure.get("links") or [])
            if isinstance(link, str)
        ]
        return FetchResult(
            content_html=None,
            markdown=text,
            links=links,
            # The typed tables ride the SAME field the HTML producer uses, so a
            # CSV and a Wikipedia table are one shape downstream. `structure`
            # carries only the plain ints, because it is splatted into
            # `metadata`, which is logged and JSON-rendered.
            tables=list(document.tables),
            metadata=metadata,
            provenance=Provenance(
                method="static",
                source_url=getattr(response, "url", ""),
                fetched_at=time.time(),
                status=getattr(response, "status_code", 200),
                engine="httpx",
                ua_escalated=bool(getattr(response, "ua_escalated", False)),
            ),
        )

    @staticmethod
    def _structured_text_result(response: Any, content_type: str) -> FetchResult:
        """Bug #5: render/return a bare structured/text response (JSON,
        XML, RSS, Atom, plain text) browserless -- no HTML to parse into
        markdown, so the raw decoded text is the result itself. JSON
        additionally gets parsed into ``FetchResult.data`` (best-effort;
        malformed JSON still falls back to serving the raw text).
        """
        text = response.text
        data = None
        lowered = content_type.lower()
        if "json" in lowered:
            try:
                data = json.loads(text)
            except Exception:  # noqa: BLE001 - malformed JSON: still serve as text
                data = None
        # A CSV BODY IS A TABLE -- and it is modelled ONE layer up, in
        # `convert_document`, which `_static_rung` and the local-file rung both
        # consult before they ever reach here. The branch that used to live at
        # this spot keyed on the content-type alone and so missed every `.csv`
        # served as `text/plain` (measured live on raw.githubusercontent.com);
        # moving it to the document pipeline gave it the URL as a second source
        # of evidence AND left exactly one CSV owner instead of two that could
        # drift. If control reaches here for delimited data, the pipeline
        # declined it -- and the honest thing is to serve the text.
        metadata: Dict[str, Any] = {"content_type": content_type}
        if names_a_delimited_file(getattr(response, "url", "") or ""):
            metadata["table_unmodelled"] = True
        return FetchResult(
            content_html=None,
            markdown=text,
            links=[],
            metadata=metadata,
            data=data,
            provenance=Provenance(
                method="static",
                source_url=response.url,
                fetched_at=time.time(),
                status=response.status_code,
                engine="httpx",
                ua_escalated=bool(getattr(response, "ua_escalated", False)),
            ),
        )

    def _get_robots_policy(self, sdk: Any) -> Any:
        if self._robots is None:
            from ..compliance import RobotsPolicy

            config = getattr(sdk, "config", None)
            # Both fallbacks are False, matching `HydraConfig.respect_robots`. They
            # used to be True, so a config-less sdk -- a case this very line supports
            # via `getattr(sdk, "config", None)` -- silently ENFORCED robots and
            # failed the site, the opposite of the documented default. A missing or
            # malformed attribute is not an instruction to start refusing sites.
            # Opting in is unaffected: `respect_robots=True` / HYDRA_RESPECT_ROBOTS=1.
            respect = getattr(config, "respect_robots", False)
            self._robots = RobotsPolicy(
                respect=respect if isinstance(respect, bool) else False,
                egress_policy=self._get_egress_policy(sdk),
            )
        return self._robots

    def _get_rate_limiter(self, sdk: Any) -> Any:
        if self._rate_limiter_inst is None:
            from ..compliance import RateLimiter

            config = getattr(sdk, "config", None)
            rate = getattr(config, "rate_limit_rps", 1.0)
            if not isinstance(rate, (int, float)) or rate <= 0:
                rate = 1.0
            self._rate_limiter_inst = RateLimiter(rate_per_sec=float(rate))
        return self._rate_limiter_inst

    def _get_egress_policy(self, sdk: Any) -> Any:
        if self._egress_policy is None:
            configured = getattr(sdk, "egress_policy", None)
            if configured is not None:
                self._egress_policy = configured
            else:
                from ..egress import EgressPolicy

                self._egress_policy = EgressPolicy()
        return self._egress_policy


def names_a_local_file(target: str) -> bool:
    """Whether *target* names a file on THIS machine rather than a web resource.

    ``sdk`` prefixes a schemeless target with ``https://`` so ``example.com``
    resolves -- which also turned ``/home/me/q3.pdf`` into
    ``https:///home/me/q3.pdf``, a URL naming nothing, on exactly the input the
    ladder's local rung would have served. Callers ask here before assuming a
    schemeless target is a domain. Windows paths (``C:\\reports\\q3.pdf``) are
    unaffected either way -- ``urlparse`` already reads the drive letter as a
    scheme -- so this exists for the POSIX form.
    """
    return FetchLadder._local_file_path(target) is not None
