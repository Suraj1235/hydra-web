"""HTML to Markdown, typed tables and head metadata, with the standard library only.

The static read of a page: its title and metadata, its links, a readable
Markdown rendering and every ``<table>`` as a rectangular model.
"""

from __future__ import annotations

import logging
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

from .tables import Table

logger = logging.getLogger("hydra_aci.core.documents.html")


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

    def build(self, source: str) -> Optional[Table]:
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
        self.tables: List[Table] = []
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
                "html: skipping unresolvable href %r against %s",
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
        """Visible text only (no markdown punctuation), used to size the page's
        real content.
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


def canonical_page_key(url: str) -> str:
    """The identity of a PAGE, as a string.

    ``scheme://netloc/path?query`` with a trailing slash and any ``#fragment``
    dropped. The content archive keys on it, so every read of one page lands on
    one history.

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
