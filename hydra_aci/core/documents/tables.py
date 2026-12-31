"""One typed table model, and the header-preserving projection that makes it
reachable.

WHY THIS EXISTS (measured, not assumed). ``_HTMLToMarkdown`` already tracks
``_table_depth`` and a cell index: it *constructs* a table's structure and then
throws it away, emitting a ``"| "`` separator and nothing else. Downstream, the
only way to recover a column was to split markdown on pipes -- which is not a
model, it is a guess.

And extraction alone converts nothing. Live on
``https://en.wikipedia.org/wiki/List_of_countries_by_GDP_(nominal)``:

    markdown chars:                  157,384
    first cell separator at char:     26,298
    PROMPT_RENDER_WINDOW:             12,000

so no row on that page can reach a prompt by head-truncation, and
``_focus_text_on_goal``'s ``scored[:20]`` cut returns twenty lines of *prose*
(measured: asking "what is the IMF estimate for Brazil?" returns the article's
introduction and not one table row). Even when it does keep a row, it keeps the
row WITHOUT the header -- a join with the key deleted, which is the exact
failure the ``"| "`` separator was added to prevent, reintroduced one layer up.

So this module ships two halves and both are load-bearing:

  * ``Table`` -- headers, fully rectangular rows (rowspan/colspan expanded),
    counts computed in PYTHON and never asked of an LLM, ``to_markdown()`` /
    ``to_csv()`` / ``column()`` / ``numeric_column()``.
  * ``table_digest(tables, goal)`` -- headers + dimensions + first/last rows +
    goal-matched rows, ALWAYS carrying the header, hard-capped under the prompt
    window.

TWO STANDING RULES, both about silent wrongness:

  1. Normalisation is a VIEW, never a mutation. ``rows`` stores exactly what the
     page said (``"$2,307,162"``); ``numeric_column()`` derives ``2307162.0`` on
     demand. Storing the number destroys the evidence and the currency with it.
  2. Refuse rather than guess. ``normalise_number("1 234,56")`` is ambiguous
     between European and space-grouped notation, so it returns ``None``. A
     wrong number that looks right is worse than no number.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set


__all__ = [
    "emit_table_formats",
    "MAX_CSV_ROWS",
    "Table",
    "names_a_delimited_file",
    "normalise_number",
    "parse_csv_table",
    "table_digest",
]


# ---------------------------------------------------------------------------
# Numeric / currency normalisation -- a VIEW over the model
# ---------------------------------------------------------------------------

#: Currency symbols and unit suffixes stripped before parsing. Deliberately a
#: character class, not a list of currency names: the goal is "a number lives
#: inside this cell", not "identify the currency".
_STRIP_CHARS = "$€£¥₹₽₩¢%  \t"

#: Trailing scale words a table uses in a cell rather than in its header
#: ("2.5 billion"). Multiplied out so a column of mixed scales still sorts.
_SCALE_MULTIPLIERS = {
    "k": 1_000.0,
    "thousand": 1_000.0,
    "m": 1_000_000.0,
    "mn": 1_000_000.0,
    "million": 1_000_000.0,
    "bn": 1_000_000_000.0,
    "billion": 1_000_000_000.0,
    "tn": 1_000_000_000_000.0,
    "trillion": 1_000_000_000_000.0,
}

_SCALE_RE = re.compile(
    r"^(?P<num>[-+(]?[\d.,]+\)?)\s*(?P<scale>" + "|".join(_SCALE_MULTIPLIERS) + r")\b",
    re.IGNORECASE,
)

#: A bare integer/decimal after separators have been resolved.
_PLAIN_NUMBER_RE = re.compile(r"^[-+]?\d+(?:\.\d+)?$")

#: 1,234,567 / 1,234 -- comma as a THOUSANDS separator (groups of exactly 3).
_COMMA_GROUPED_RE = re.compile(r"^[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")

#: 1.234.567,89 -- European notation, unambiguous because it has BOTH.
_EURO_GROUPED_RE = re.compile(r"^[-+]?\d{1,3}(?:\.\d{3})+,\d+$")


def normalise_number(raw: Any) -> Optional[float]:
    """Return the plain number *raw* states, or ``None`` when it states none.

    Handles currency symbols, thousands separators, percent signs, accounting
    negatives (``(1,200)`` -> ``-1200.0``), and trailing scale words
    (``2.5 billion``). Returns ``None`` -- never a guess -- for prose,
    placeholders (``"N/A"``, ``"-"``, ``""``), and genuinely ambiguous
    separator layouts such as ``"1 234,56"``, which is 1234.56 in French and
    could be a two-column bleed anywhere else.

    This is DATA-26. It is a view: the caller's stored cell is untouched.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    negative = False
    # Accounting negative: (1,200) means -1200. Checked before symbol stripping
    # so a stray unmatched paren cannot silently flip a sign.
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()

    text = text.strip(_STRIP_CHARS)
    if not text:
        return None

    scale = 1.0
    m = _SCALE_RE.match(text)
    if m:
        scale = _SCALE_MULTIPLIERS[m.group("scale").lower()]
        text = m.group("num").strip("()").strip()

    text = text.strip(_STRIP_CHARS)
    if not text:
        return None
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()

    # AMBIGUITY IS A REFUSAL. An internal space between digits could be a
    # French thousands separator or two columns that bled into one cell; there
    # is no way to tell from the cell alone, so no number is served.
    if re.search(r"\d[\s ]+\d", text):
        return None

    if _EURO_GROUPED_RE.match(text):
        text = text.replace(".", "").replace(",", ".")
    elif _COMMA_GROUPED_RE.match(text):
        text = text.replace(",", "")
    elif "," in text:
        # A comma that is not a thousands group (e.g. "1,5" or "12,3456") is
        # ambiguous between a decimal comma and a malformed group. Refuse.
        return None

    if not _PLAIN_NUMBER_RE.match(text):
        return None
    try:
        value = float(text)
    except ValueError:  # pragma: no cover - guarded by the regex above
        return None
    value *= scale
    return -value if negative else value


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------


@dataclass
class Table:
    """A rectangular table: ``headers`` plus fully expanded ``rows``.

    Every row has exactly ``n_cols`` entries -- rowspan/colspan are expanded at
    construction, because a ragged row means a value read at column *i* is not
    the value under header *i*, and a shifted column is silent wrongness in its
    purest form.

    ``rows`` holds the page's OWN strings. Numbers are derived on demand.
    """

    headers: List[str] = field(default_factory=list)
    rows: List[List[str]] = field(default_factory=list)
    source: str = ""
    #: Populated by the producer when it knows (``"html"``, ``"csv"``, ...).
    origin: str = ""

    # -- counts, computed in Python and never asked of a model ---------------

    @property
    def n_rows(self) -> int:
        """Body rows. The header is a schema, not a datum, so it is not one."""
        return len(self.rows)

    @property
    def n_cols(self) -> int:
        if self.headers:
            return len(self.headers)
        return max((len(r) for r in self.rows), default=0)

    @property
    def is_schema_only(self) -> bool:
        """Columns declared, no rows -- a real and reportable state (DATA-13).

        Answering "what columns does it have" from a schema-only table is
        correct; answering "how many entries" from one must say zero, not fail.
        """
        return bool(self.headers) and not self.rows

    def counts(self) -> Dict[str, int]:
        return {"n_rows": self.n_rows, "n_cols": self.n_cols}

    @property
    def has_distinct_headers(self) -> bool:
        """Do the headers name DIFFERENT columns?

        A Wikipedia navbox is a real ``<table>`` whose header is one ``<th
        colspan="2">v t e ...</th>`` -- correctly expanded to two identical
        cells. That is a caption, not a schema: no column can be looked up by
        it. Measured on the GDP article: 4 of its 7 tables are navboxes, and
        splitting the digest budget evenly between them and the 223-row data
        table starves the only one that carries the answer.
        """
        return len(set(self.headers)) > 1

    # -- column access -------------------------------------------------------

    def column_index(self, name: str) -> Optional[int]:
        """Index of the column called *name* (case/space-insensitive), else
        ``None``. Never a fuzzy match: naming the wrong column is exactly the
        join-with-the-wrong-key failure this model exists to prevent."""
        wanted = " ".join(str(name).lower().split())
        for i, h in enumerate(self.headers):
            if " ".join(h.lower().split()) == wanted:
                return i
        return None

    def column(self, name_or_index: Any) -> List[str]:
        """The column's cells, verbatim. Raises ``KeyError`` on an unknown
        name -- returning ``[]`` would read as "the column is empty"."""
        idx = (
            name_or_index
            if isinstance(name_or_index, int)
            else self.column_index(name_or_index)
        )
        if idx is None:
            raise KeyError(f"no column named {name_or_index!r} in {self.headers!r}")
        return [row[idx] if idx < len(row) else "" for row in self.rows]

    def numeric_column(self, name_or_index: Any) -> List[Optional[float]]:
        """``column()`` normalised to plain numbers (DATA-26). Cells that state
        no number become ``None`` -- they are NOT dropped, because dropping
        them would silently shorten the column and break its alignment with
        every other column."""
        return [normalise_number(v) for v in self.column(name_or_index)]

    def cell(self, row_index: int, name_or_index: Any) -> str:
        idx = (
            name_or_index
            if isinstance(name_or_index, int)
            else self.column_index(name_or_index)
        )
        if idx is None:
            raise KeyError(f"no column named {name_or_index!r} in {self.headers!r}")
        row = self.rows[row_index]
        return row[idx] if idx < len(row) else ""

    # -- emission ------------------------------------------------------------

    def to_markdown(self, *, max_rows: Optional[int] = None) -> str:
        lines: List[str] = []
        if self.headers:
            lines.append(" | ".join(self.headers))
            lines.append(" | ".join("---" for _ in self.headers))
        body = self.rows if max_rows is None else self.rows[:max_rows]
        for row in body:
            lines.append(" | ".join(row))
        return "\n".join(lines)

    def to_csv(self, *, max_rows: Optional[int] = None) -> str:
        """RFC 4180 CSV via stdlib ``csv`` (DATA-12). ``\\n`` line endings so
        the string is the same on every platform."""
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        if self.headers:
            writer.writerow(self.headers)
        body = self.rows if max_rows is None else self.rows[:max_rows]
        for row in body:
            writer.writerow(row)
        return buf.getvalue()


# ---------------------------------------------------------------------------
# Producer: CSV (stdlib csv, no new parser)
# ---------------------------------------------------------------------------

#: A CSV body must actually be delimited. One column is a text file.
_CSV_MIN_COLS = 2
#: Sniffing a 3MB CSV to decide its dialect is wasted work; the header plus a
#: few rows settle it.
_CSV_SNIFF_CHARS = 8192

#: Named bound, matching ``fetch_ladder._MAX_ROWS_PER_TABLE``: one budget for
#: "a table this big is not being modelled", whatever produced it. Enforced by
#: DECLINING (``None``), never by keeping the first N rows -- a table truncated
#: in silence reports ``n_rows`` for rows nobody read.
MAX_CSV_ROWS = 20000

#: File extensions that PROPOSE delimited data. A proposal, not a promotion:
#: ``parse_csv_table`` still has to resolve an actual >=2-column grid, so
#: ``notes.csv`` full of prose stays prose. This exists because the header a
#: server sends is not evidence of the format -- measured live, GitHub raw
#: serves every ``.csv`` as ``text/plain`` and object stores serve them as
#: ``application/octet-stream``.
_DELIMITED_EXTENSIONS = (".csv", ".tsv", ".tab", ".psv")


#: Median words per cell at or above which the cells are not field-shaped.
#: Field values -- names, codes, dates, amounts, short labels -- run 1-4 words.
_PROSE_MEDIAN_WORDS = 5
#: Share of cells that read as complete SENTENCES before the body is prose.
#: MEASURED against the case that defeated the stdlib sniffer AND a median-word
#: test: three sentences of ordinary English carrying two commas each sniff as
#: a clean rectangular 3-column grid whose median cell is only 4 words, because
#: the commas chop the sentences into short pieces. What the pieces still carry
#: is the full stop at the end of each sentence, which a data field does not.
_PROSE_SENTENCE_SHARE = 0.25
#: Fraction of a column's cells that must state a number for that column to
#: count as a numeric column. A schema no prose has.
_NUMERIC_COLUMN_SHARE = 0.8

#: >=3 words ending in sentence punctuation. The digit exclusion matters:
#: ``7.25`` and ``No. 4`` end in a period-ish shape without being sentences,
#: and an abbreviation ("Widgets Inc.") is under the word floor.
_SENTENCE_CELL_RE = re.compile(r"^\S+(?:\s+\S+){2,}[^\W\d_][.!?]$")


def _is_prose_not_a_grid(headers: List[str], rows: List[List[str]]) -> bool:
    """Is this rectangular parse actually prose that happens to be comma-rich?

    Rectangularity alone does not separate them -- measured: three sentences of
    ordinary English with two commas apiece sniff as a clean 3x3 grid. So this
    asks the questions that do separate them: do the cells READ as sentences
    (or run long), and is any column consistently numeric? It refuses only when
    the shape says prose AND no column says data.

    Refusing costs nothing that matters: the body is still served as text. The
    only thing withheld is a row count over paragraphs -- the DATA-29 answer
    being confidently wrong, which is the worst outcome available.
    """
    cells = [c for row in ([headers] if headers else []) + rows for c in row if c.strip()]
    if not cells:
        return True
    counts = sorted(len(c.split()) for c in cells)
    sentences = sum(1 for c in cells if _SENTENCE_CELL_RE.match(c.strip()))
    shape_says_prose = (
        counts[len(counts) // 2] >= _PROSE_MEDIAN_WORDS
        or sentences >= _PROSE_SENTENCE_SHARE * len(cells)
    )
    if not shape_says_prose:
        return False
    for col in range(max((len(r) for r in rows), default=0)):
        column = [r[col] for r in rows if col < len(r) and r[col].strip()]
        if not column:
            continue
        numeric = sum(1 for c in column if normalise_number(c) is not None)
        if numeric >= _NUMERIC_COLUMN_SHARE * len(column):
            return False
    return True


def names_a_delimited_file(name: str) -> bool:
    """Does *name* (a URL, path or bare filename) end in a delimited-data
    extension, ignoring any query string or fragment?"""
    if not name:
        return False
    text = str(name).split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return text.lower().endswith(_DELIMITED_EXTENSIONS)


def parse_csv_table(text: str, *, source: str = "") -> Optional[Table]:
    """Parse a CSV/TSV body into the SAME ``Table`` the HTML producer emits.

    Returns ``None`` when *text* is not delimited data (prose, a one-column
    list, an HTML error page served with a CSV content-type). Serving prose as
    a one-column table would let ``n_rows`` answer "how many entries" with a
    paragraph count.
    """
    if not text or not text.strip():
        return None
    sample = text[:_CSV_SNIFF_CHARS]
    try:
        dialect: Any = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        return None
    try:
        # skipinitialspace: `"Month", "1958"` (a space after the comma) is
        # common in real published CSVs and otherwise yields ` "1958"`.
        reader = csv.reader(io.StringIO(text), dialect, skipinitialspace=True)
        raw_rows = [[(c or "").strip() for c in row] for row in reader]
    except csv.Error:
        return None
    raw_rows = [r for r in raw_rows if any(c for c in r)]
    if not raw_rows:
        return None
    width = max(len(r) for r in raw_rows)
    if width < _CSV_MIN_COLS:
        return None
    if len(raw_rows) > MAX_CSV_ROWS + 1:  # +1: the header is not a data row
        return None

    header, *body = raw_rows
    # A header row is a row of LABELS: if the first row parses as numbers it is
    # data, and promoting it to a header would delete a record and mislabel
    # every column with a value.
    if header and all(normalise_number(c) is not None for c in header if c):
        header, body = [], raw_rows

    if _is_prose_not_a_grid(header, body):
        return None

    def _pad(row: List[str]) -> List[str]:
        return (row + [""] * width)[:width]

    return Table(
        headers=_pad(header) if header else [],
        rows=[_pad(r) for r in body],
        source=source,
        origin="csv",
    )


# ---------------------------------------------------------------------------
# THE PROJECTION -- without this the model ships inert
# ---------------------------------------------------------------------------

#: Hard cap. Sized under the 12000-character prompt window with room
#: for the surrounding read payload, because the driver prompt renders only the
#: window's first chars and a digest that overflows it is a digest nobody reads.
DIGEST_CHAR_BUDGET = 6000

#: Per-table share of the budget when a page carries several tables (Wikipedia's
#: GDP article carries three). Every table gets its header and its dimensions
#: even when the budget only stretches to that.
_MIN_TABLE_SHARE = 240

#: Head/tail rows always shown, so "what does this table look like" is
#: answerable without a second fetch.
_EDGE_ROWS = 5
#: Goal-matched rows shown per table, on top of the edges.
_MATCH_ROWS = 8
#: A single cell longer than this is truncated in the digest only -- the full
#: value stays in ``Table.rows``.
_CELL_CHARS = 120


def _row_text(row: Sequence[str]) -> str:
    return " | ".join((c[:_CELL_CHARS] if len(c) > _CELL_CHARS else c) for c in row)


def _matching_row_indices(table: Table, tokens: set) -> List[int]:
    """Body rows sharing the most goal tokens, best first, ties by position.

    Scoring is over the ROW, not the page, so a token that is common in the
    article's prose (and therefore worthless to ``rank_lines``' IDF) still
    selects here -- which is the point: "Brazil" loses to the introduction on
    the page and wins inside the table.
    """
    if not tokens:
        return []
    scored: List[tuple] = []
    for i, row in enumerate(table.rows):
        cells = {c.lower() for c in row}
        words = set()
        for c in row:
            words.update(re.findall(r"[a-z0-9]+", c.lower()))
        hits = len(tokens & words)
        # An EXACT cell match is a stronger signal than a scattered word hit:
        # a key column holds the whole key in one cell.
        exact = sum(1 for t in tokens if t in cells)
        if hits:
            scored.append((-(hits + exact), i))
    scored.sort()
    return [i for _, i in scored[:_MATCH_ROWS]]


#: Filler words that must NOT count as a "significant" token in ranking/grounding
#: (else a fabricated answer passes just for containing "this"/"page"/"result").
GROUNDING_STOPWORDS = frozenset({
    "this", "that", "these", "those", "with", "from", "have", "has", "had", "been",
    "will", "would", "could", "should", "your", "you", "there", "here", "which",
    "what", "when", "where", "were", "was", "are", "the", "and", "for", "but",
    "not", "they", "them", "their", "about", "into", "over", "under", "then",
    "than", "http", "https", "html", "www", "com", "page", "content", "data",
    "result", "none", "true", "false", "null", "text", "value", "answer",
    "found", "based", "shown", "shows", "show", "using", "used", "per", "via",
})


#: A column must be MOSTLY numbers before a numeric view of it is offered.
#: Below this, ``numeric`` would be a column of ``None`` inviting the caller to
#: read it as "these values are missing" rather than "this column is text".
_NUMERIC_VIEW_SHARE = 0.6


def tokenize_goal(goal: str) -> Set[str]:
    """Significant goal tokens for ranking: alphanumeric runs of length >= 3 that
    are not grounding stopwords. Shared by both read call sites (they used to
    diverge -- one dropped len<3, the other len<2 with a different stoplist)."""
    return {
        t for t in re.findall(r"[a-z0-9.]+", (goal or "").lower())
        if len(t) >= 3 and t not in GROUNDING_STOPWORDS
    }


def table_digest(
    tables: Sequence[Table],
    goal: str = "",
    *,
    budget: int = DIGEST_CHAR_BUDGET,
) -> str:
    """A bounded, HEADER-CARRYING projection of *tables* for a prompt.

    Contains, per table: the dimensions (counted in Python), the header row,
    the first and last few rows, and the rows most relevant to *goal*. The
    header is emitted before any row and is never dropped to make room -- a row
    without its header is a join with the key deleted.

    Rows are listed in READING ORDER and every omission is stated
    (``... N more rows not shown ...``), so a truncated table can never be read
    as a whole one. Returns ``""`` when there are no tables, so the caller can
    treat the projection as a pure addition.
    """
    usable = [t for t in tables if t.headers or t.rows]
    if not usable:
        return ""

    tokens = tokenize_goal(goal) if goal else set()

    # ALLOCATE BY PRIORITY, EMIT IN DOCUMENT ORDER. Every table gets at least
    # its header and its exact dimensions (`_MIN_TABLE_SHARE`) so none is
    # silently omitted; the remainder goes to the data-shaped tables first,
    # because an even split lets four navboxes starve the one table holding the
    # answer. Order of appearance is preserved in the output so a driver can
    # refer to "table 2" and mean the page's second table.
    order = sorted(
        range(len(usable)),
        key=lambda i: (not usable[i].has_distinct_headers, -usable[i].n_rows, i),
    )
    shares: Dict[int, int] = {}
    remaining = budget
    for rank, i in enumerate(order):
        still_to_place = len(order) - rank
        reserve = _MIN_TABLE_SHARE * (still_to_place - 1)
        share = max(_MIN_TABLE_SHARE, min(remaining - reserve, budget // 2))
        shares[i] = share
        remaining = max(0, remaining - share)

    out: List[str] = []
    spent = 0
    for i, table in enumerate(usable):
        if spent >= budget:
            out.append(
                f"... {len(usable) - i} more table(s) on this page not shown ..."
            )
            break
        block = _one_table_block(table, i + 1, tokens, min(shares[i], budget - spent))
        out.append(block)
        spent += len(block) + 1

    text = "\n".join(out)
    header = (
        f"STRUCTURED TABLES ON THIS PAGE ({len(usable)}); "
        "counts below are exact, computed from the parsed table -- do not recount.\n"
    )
    text = header + text
    if len(text) > budget:
        text = text[:budget].rstrip() + "\n... digest truncated at the prompt bound ..."
    return text


def _one_table_block(table: Table, n: int, tokens: set, share: int) -> str:
    lines = [f"TABLE {n} -- exactly {table.n_rows} rows and {table.n_cols} columns"]
    if table.headers:
        lines.append("columns: " + _row_text(table.headers))
    if table.is_schema_only:
        lines.append("(this table declares columns but contains no data rows)")
        return "\n".join(lines)

    wanted: set = set(range(min(_EDGE_ROWS, table.n_rows)))
    wanted |= set(range(max(0, table.n_rows - _EDGE_ROWS), table.n_rows))
    matched = _matching_row_indices(table, tokens)
    wanted |= set(matched)

    # Fit to the share, keeping every goal-matched row before any edge row: the
    # edges are context, the match is the answer.
    ordered = sorted(wanted)
    rendered: List[str] = []
    used = sum(len(x) + 1 for x in lines)
    keep: set = set()
    for idx in matched + ordered:
        if idx in keep:
            continue
        cost = len(_row_text(table.rows[idx])) + 8
        if used + cost > share:
            continue
        keep.add(idx)
        used += cost

    prev = -1
    for idx in sorted(keep):
        if idx - prev > 1:
            rendered.append(f"... {idx - prev - 1} more rows not shown ...")
        rendered.append(f"[{idx}] " + _row_text(table.rows[idx]))
        prev = idx
    if prev < table.n_rows - 1:
        rendered.append(f"... {table.n_rows - 1 - prev} more rows not shown ...")
    lines.extend(rendered)
    return "\n".join(lines)


def emit_table_formats(
    out: Dict[str, Any], formats_set: Any, tables: Optional[Any]
) -> None:
    """Serve a page read's ``"tables"``/``"csv"`` formats from typed tables.

    Both keys are emitted whenever asked for, ``[]`` when the page carried no
    modelled table -- an ABSENT key reads as "I did not look", which is the
    difference between "this page has no table" and "I cannot tell you".

    ``rows`` are the page's own strings; ``numeric`` (DATA-26) is a derived
    VIEW alongside them, never a replacement -- storing ``2307162`` where the
    page said ``$2,307,162`` destroys both the evidence and the currency.
    """
    tables = list(tables or [])
    if "tables" in formats_set:
        entries = []
        for index, table in enumerate(tables, start=1):
            numeric: Dict[str, Any] = {}
            for position, name in enumerate(table.headers):
                values = table.numeric_column(position)
                if not values:
                    continue
                stated = sum(1 for v in values if v is not None)
                if stated >= _NUMERIC_VIEW_SHARE * len(values):
                    numeric[name] = values
            entries.append(
                {
                    "index": index,
                    "columns": list(table.headers),
                    "rows": [list(row) for row in table.rows],
                    "numeric": numeric,
                    "source": table.source,
                    "origin": table.origin,
                    **table.counts(),
                }
            )
        out["tables"] = entries
    if "csv" in formats_set:
        out["csv"] = [table.to_csv() for table in tables]
