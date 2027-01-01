"""Totals over the rows of listed tables, added in code from every page of the list (§14.6.3).

Why: a model that copies rows into a sum leaves one out, or adds subtotals of its own. It names
the column and which rows; the rows are read from the pages it saw and the adding happens here.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import date
from typing import Any
from urllib.parse import parse_qsl, urlsplit

_PAGE_OF = re.compile(r"(?i)\bpage\s+(\d+)\s*(?:of|/)\s*(\d+)\b")
_PAGE_PATH = re.compile(r"/page/\d+(?=/|$)")
_PAGING = frozenset({"page", "p", "pg", "offset", "start", "cursor", "after"})
_MORE = re.compile(r"(?i)^\s*(?:load|show) (?:more|all)\b")
_FIGURE = re.compile(r"\d+(?:[.,'’ \u00a0\u202f]\d+)*")
_NEGATIVE = re.compile(r"[-−]\s*(?:[A-Z]{3}\s*|[€$£¥]\s*)?\d|^\s*\([^()]*\d[^()]*\)\s*$")
_CURRENCY = re.compile(r"\b[A-Z]{3}\b|[€$£¥]")
_MONTH = re.compile(r"(?i)^\s*(?:january|february|march|april|may|june|july|august|september|october|november|"
                    r"december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\b")
_SUM_ROW = re.compile(r"(?i)^\s*(?:sub-?total|total|sum)\b")
_COMPARISON = re.compile(r"^\s*(>=|<=|>|<)\s*(.+)$")
_ISO = re.compile(r"\d{4}-\d\d-\d\d")
_SCALES = frozenset({10.0, 100.0, 1000.0})

HOW = ('add them with a "script" action that reads every page of the list, and answer with its figure and nothing '
       'in "computed"; or give it in "computed" as {"sum": "<amount column>", "where": {"<column>": "<text its cell '
       'holds>"}}, which Hydra adds. A list adds several: one spec per table, and figures in no table as "12 + 30"')


def amount(cell: str) -> float | None:
    """The one figure a cell states, either way of writing decimals; None when it states none or several."""

    found = _FIGURE.findall(cell)
    if len(found) != 1:
        return None
    text = re.sub(r"['’ \u00a0\u202f]", "", found[0])
    if "," in text and "." in text:
        mark = "," if text.rfind(",") > text.rfind(".") else "."
        text = text.replace("." if mark == "," else ",", "").replace(mark, ".")
    elif "," in text:
        text = text.replace(",", "." if re.fullmatch(r"\d+,\d{1,2}", text) else "")
    elif text.count(".") > 1:
        text = text.replace(".", "")
    try:
        value = float(text)
    except ValueError:
        return None
    return -value if _NEGATIVE.search(cell) else value


def _unit(cell: str) -> str:
    return _FIGURE.sub("", cell).strip(" .:+-−").casefold()


def _column_names(rows: Sequence[Sequence[str]]) -> list[str] | None:
    """Names for a table with no header row, or None when the first row is a header.

    It has none when a column holds a figure with the same unit in the first row as in every other one
    ("January | 170 kWh" over "February | 165 kWh"): that first row is data, and must be added up too.
    """

    first, others = rows[0], rows[1:]
    columns = [[row[i] for row in rows if i < len(row)] for i in range(len(first))]
    if not any(_unit(first[i]) and all(amount(cell) is not None and _unit(cell) == _unit(first[i]) for cell in column)
               for i, column in enumerate(columns) if others and amount(first[i]) is not None):
        return None
    names = []
    for i, column in enumerate(columns, 1):
        unit = _unit(column[0]) if column and amount(column[0]) is not None else ""
        if unit and all(_unit(cell) == unit for cell in column):
            word = _FIGURE.sub("", column[0]).strip(" .:+-−")
            names.append(f"Amount ({word})" if _CURRENCY.fullmatch(word) else word)
        elif all(_MONTH.match(cell) for cell in column):
            names.append("Month")
        elif all(_ISO.search(cell) or re.search(r"\d{1,2}[ .]\w{3,}[ .]?\d{0,4}", cell) for cell in column):
            names.append("Date")
        else:
            names.append(f"column {i}")
    return names


def _tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    """Runs of "cell | cell" lines of a page's text: the first is the header, unless it is plainly data."""

    out: list[tuple[list[str], list[list[str]]]] = []
    block: list[list[str]] = []
    for line in [*text.splitlines(), ""]:
        if "|" in line:
            block.append([cell.strip() for cell in line.split("|")])
            continue
        if len(block) > 1:
            names = _column_names(block)
            out.append((names, block) if names else (block[0], block[1:]))
        block = []
    return out


def _page_address(url: str) -> tuple[str, str]:
    """(the page's address, the list it is a page of)."""

    parts = urlsplit(url)
    query = sorted(parse_qsl(parts.query, keep_blank_values=True))
    path = parts.path or "/"
    kept = [(k, v) for k, v in query if not (k in _PAGING and v in ("0", "1", ""))]
    address = f"{parts.netloc}{path}?{kept}"
    listed = f"{parts.netloc}{_PAGE_PATH.sub('', path)}?{[(k, v) for k, v in query if k not in _PAGING]}"
    return address, listed


def _bag(rows: Sequence[Sequence[str]]) -> Counter[tuple[str, ...]]:
    return Counter(tuple(row) for row in rows)


class Listed:
    """The tables of every page seen."""

    def __init__(self, entries: Sequence[Mapping[str, Any]] = ()) -> None:
        self.entries: list[dict[str, Any]] = [dict(e) for e in entries]

    def see(self, url: str, text: str, links: Sequence[str], buttons: Sequence[str], cut: bool) -> None:
        address, listed = _page_address(url)
        marker = _PAGE_OF.search(text)
        page, of = (int(marker[1]), int(marker[2])) if marker else (None, None)
        cut = cut or "(text cut at" in text or any(_MORE.match(name) for name in buttons)
        onward = [a for a, where in map(_page_address, links) if where == listed]
        for header, rows in _tables(text):
            new = {"list": listed, "url": address, "page": page, "of": of, "header": header, "rows": rows,
                   "next": onward, "cut": cut, "changed": False}
            for old in [e for e in self.entries
                        if (e["url"], e["page"], e["header"]) == (address, page, header)]:
                if _bag(rows) <= _bag(old["rows"]) != _bag(rows):
                    break  # a narrowed view of what was already read
                if _bag(old["rows"]) <= _bag(rows):
                    self.entries.remove(old)
                elif _bag(old["rows"]) & _bag(rows):
                    new["changed"] = True
            else:
                self.entries.append(new)

    def _lists(self, columns: Sequence[str]) -> list[list[dict[str, Any]]]:
        """The lists whose header has these columns; one that only repeats rows of another is left out."""

        groups: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = {}
        for entry in self.entries:
            if all(_column(entry["header"], c) is not None for c in columns):
                groups.setdefault((entry["list"], tuple(entry["header"])), []).append(entry)
        kept: list[tuple[Counter[tuple[str, ...]], list[dict[str, Any]]]] = []
        for group in sorted(groups.values(), key=lambda g: -sum(len(e["rows"]) for e in g)):
            bag = _bag([row for e in group for row in e["rows"]])
            if not any(bag <= other for other, _ in kept):
                kept.append((bag, group))
        return [group for _, group in kept]

    def _unread(self, group: Sequence[Mapping[str, Any]]) -> str:
        """Why the list may hold rows that were not read; "" when all of it was."""

        if any(e["changed"] for e in group):
            return "the list changed while it was read"
        if any(e["cut"] for e in group):
            return "the list is longer than what was read"
        of = max((e["of"] or 0 for e in group), default=0)
        missing = set(range(1, of + 1)) - {e["page"] for e in group}
        visited = {e["url"] for e in self.entries}
        if missing or any(url not in visited for e in group for url in e["next"]):
            return "not every page of the list was read; open the other pages first"
        return ""

    def total(self, spec: Any) -> tuple[float | int | None, str, str]:
        """(the sum, how it was made, why not) of one column over the rows the spec picks; a list of specs adds
        several lists' totals, no row twice."""

        specs = spec if isinstance(spec, list) else [spec]
        if not specs or not all(isinstance(s, Mapping) for s in specs):
            return None, "", HOW
        figures: list[float] = []
        currencies: set[str] = set()
        taken: set[tuple[int, int]] = set()
        chosen: list[set[tuple[int, int]]] = []
        hows: list[str] = []
        for one in specs:
            picked, how, why = self._picked(one)
            if why:
                return None, "", why
            if picked.keys() and picked.keys() <= taken and any(picked.keys() == other for other in chosen):
                continue  # the same list named once per page: added once
            chosen.append(set(picked))
            if taken & picked.keys():
                return None, "", "the same rows are counted twice; give each row once"
            taken |= picked.keys()
            for figure, found in picked.values():
                figures.append(figure)
                currencies |= found
            hows.append(how.format(n=len(picked)))
        if len(currencies) > 1:
            return None, "", f"the rows are in different currencies: {', '.join(sorted(currencies))}"
        value = round(sum(figures), 6)
        return int(value) if value == int(value) else value, " + ".join(hows), ""

    def _picked(self, spec: Mapping[str, Any]) -> tuple[dict[tuple[int, int], tuple[float, set[str]]], str, str]:
        """The rows one spec picks, as (row -> figure and currencies, how, why not)."""

        column, where, page = spec.get("sum"), spec.get("where") or {}, spec.get("page")
        if not isinstance(column, str) or not isinstance(where, Mapping):
            return {}, "", HOW
        if "page" in where and not any(_column(e["header"], "page") is not None for e in self.entries):
            where = dict(where)
            page = page or where.pop("page")
        for wanted in where.values():
            ends = {m[1][0] for w in (wanted if isinstance(wanted, list) else [wanted])
                    if (m := _COMPARISON.match(str(w))) and _ISO.fullmatch(m[2].strip())}
            if len(ends) == 1:  # "since January" takes next year's rows too
                return {}, "", 'give both ends of a period: [">=<first day>", "<=<last day>"], or the year as text'
        lists = self._lists([column, *map(str, where)])
        if page:  # the page's address, with or without "http://", or its site or path
            named = str(page).split("://", 1)[-1].partition("?")[0].rstrip("/")
            lists = [group for group in lists
                     if any((where_at := e["list"].partition("?")[0].rstrip("/")) == named
                            or named.startswith("/") and where_at.endswith(named)
                            or "/" not in named and where_at.split("/")[0] == named for e in group)]
        if not lists:
            seen = sorted({" | ".join(e["header"]) for e in self.entries})
            return {}, "", (f"no table you saw{f' on {page}' if page else ''} has the columns "
                            f"{', '.join([column, *map(str, where)])}; "
                            + (f"the tables have: {'; '.join(seen[:4])}" if seen else
                               "no table was seen, so give the figures as arithmetic, e.g. \"12 + 30\""))
        if len(lists) > 1:
            where_from = sorted({group[0]["url"].partition("?")[0] for group in lists})
            return {}, "", ("several different lists have these columns, so which rows to add is not clear: add "
                            f"\"page\": one of {', '.join(where_from[:5])}")
        if why := self._unread(lists[0]):
            return {}, "", why
        picked: dict[tuple[int, int], tuple[float, set[str]]] = {}
        for entry in lists[0]:
            header = entry["header"]
            at = _column(header, column)
            assert at is not None
            for number, row in enumerate(entry["rows"]):
                if _is_sum_row(row):
                    continue
                if len(row) != len(header):
                    return {}, "", "a row of the table does not line up with its header"
                matched = [_matches(row[_column(header, str(name))], wanted)  # type: ignore[index]
                           for name, wanted in where.items()]
                if None in matched:
                    return {}, "", "a comparison in where needs a date written YYYY-MM-DD or a number"
                if not all(matched):
                    continue
                figure = amount(row[at])
                if figure is None:
                    return {}, "", f"{row[at]!r} in {column} is not one figure"
                picked[(id(entry), number)] = (figure, set(_CURRENCY.findall(row[at])))
        if not picked:
            return {}, "", "no row matches where"
        picks = ", ".join(f"{k}={v}" for k, v in where.items())
        how = f"sum of {column}" + (f" where {picks}" if picks else "")
        return picked, how.replace("{", "{{").replace("}", "}}") + " over {n} rows", ""


    def hand_sum_of_rows(self, expression: str, counts: Collection[float] = ()) -> bool:
        """Does the arithmetic add up rows of a listed column by hand, other than the whole column?

        A hand-added column is taken only when it holds every row of a list read to its end: a row
        left out, or counted once too often, cannot be told from a choice of rows. One figure times a
        count the task states ("two nights") is a price times a quantity, whatever the column repeats.
        """

        try:
            tree = ast.parse(expression.replace(",", "").strip(), mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
            return False
        if isinstance(tree, ast.BinOp) and (term := _term(tree)) and any(times in counts for _, times in term):
            return False
        chains = [_terms(node) for node in _chains(tree)]
        if not chains:
            return False
        columns: list[tuple[Counter[float], bool]] = []
        for group in self._lists([]):
            complete = not self._unread(group)
            for at in range(len(group[0]["header"])):
                figures = Counter(f for e in group for row in e["rows"]
                                  if len(row) > at and not _is_sum_row(row)
                                  and (f := amount(row[at])) is not None)
                if figures:
                    columns.append((figures, complete))
        for terms in chains:
            added = False
            for figures, complete in columns:
                inside: Counter[float] = Counter()
                found = outside = 0
                repeated = False
                for readings in terms:
                    for figure, times in readings:
                        # once in the column and taken several times is a price times a quantity; by
                        # 10, 100 or 1000 beyond the rows there are, a change of unit
                        if figure in figures and times >= 1 and times == int(times) \
                                and (times == 1 or figures[figure] > 1) \
                                and not (times in _SCALES and times > figures[figure]):
                            inside[figure] += int(times)
                            found += 1
                            repeated = repeated or times > 1
                            break
                    else:
                        outside += 1
                if found >= 3 or (not outside and (found >= 2 or repeated)):
                    if complete and not outside and inside == figures:
                        break
                    added = True
            else:
                if added:
                    return True
        return False


def _is_sum_row(row: Sequence[str]) -> bool:
    return _SUM_ROW.match(next((c for c in row if c), "")) is not None


def _column(header: Sequence[str], name: str) -> int | None:
    wanted = name.strip().casefold()
    exact = [i for i, h in enumerate(header) if h.strip().casefold() == wanted]
    found = exact or [i for i, h in enumerate(header)
                      if wanted and re.search(rf"(?<!\w){re.escape(wanted)}(?!\w)", h.casefold())]
    return found[0] if len(found) == 1 else None


def _matches(cell: str, wanted: Any) -> bool | None:
    """Does the cell hold one of the wanted texts and lie within every comparison; None: cannot tell."""

    if isinstance(wanted, list):
        bounds = [_matches(cell, w) for w in wanted if _COMPARISON.match(str(w))]
        texts = [_matches(cell, w) for w in wanted if not _COMPARISON.match(str(w))]
        if None in bounds or None in texts or not wanted:
            return None
        return all(bounds) and (not texts or any(texts))
    text = str(wanted).strip()
    if compared := _COMPARISON.match(text):
        sign, bound = compared[1], compared[2].strip()
        left: Any
        right: Any
        if _ISO.fullmatch(bound):
            left, right = _iso_date(cell), bound
        else:
            left, right = amount(cell), amount(bound)
        if left is None or right is None:
            return None
        return bool({">": left > right, ">=": left >= right, "<": left < right, "<=": left <= right}[sign])
    if re.fullmatch(r"\d{4}-\d\d(-\d\d)?", text) and (dated := _iso_date(cell)) is not None:
        return dated.startswith(text)  # "2026-12" against a cell that says 05.12.2026
    return bool(text) and re.search(rf"(?<!\w){re.escape(text.casefold())}(?!\w)", cell.casefold()) is not None


def _iso_date(cell: str) -> str | None:
    """The one date a cell states with its year, however written, as YYYY-MM-DD."""

    if found := _ISO.search(cell):
        return found[0]
    from .decide.dates import find_dates

    mentions = [m for m in find_dates(cell, date(2000, 1, 1)) if m.end_value is None and not m.ambiguous]
    if len(mentions) != 1 or str(mentions[0].value.year) not in cell:
        return None
    return mentions[0].value.isoformat()


def _constant(node: ast.AST) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    return None


def _term(node: ast.AST) -> tuple[tuple[float, float], ...] | None:
    """A figure, or a figure times another: each way to read it as (figure, times)."""

    if (figure := _constant(node)) is not None:
        return ((figure, 1.0),)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        left, right = _constant(node.left), _constant(node.right)
        if left is not None and right is not None:
            return (left, right), (right, left)
    return None


def _chains(node: ast.AST) -> list[ast.AST]:
    """The sums written in the arithmetic: each outermost run of + and -, or a lone figure times another."""

    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)) or \
            isinstance(node, ast.BinOp) and _term(node) is not None:
        return [node]
    return [found for child in ast.iter_child_nodes(node) for found in _chains(child)]


def _terms(node: ast.AST) -> list[tuple[tuple[float, float], ...]]:
    """The added terms of a sum; what is taken away is not counted."""

    if (term := _term(node)) is not None:
        return [term]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _terms(node.left) + _terms(node.right)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
        return _terms(node.left)
    return []


__all__ = ["HOW", "Listed", "amount"]
