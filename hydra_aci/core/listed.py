"""Totals over the rows of listed tables, added in code from every page of the list (§14.6.3).

Why: a model that copies rows into a sum leaves one out, or adds subtotals of its own. It names
the column and which rows; the rows are read from the pages it saw and the adding happens here.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import parse_qsl, urlsplit

_PAGE_OF = re.compile(r"(?i)\bpage\s+(\d+)\s*(?:of|/)\s*(\d+)\b")
_PAGE_PATH = re.compile(r"/page/\d+(?=/|$)")
_PAGING = frozenset({"page", "p", "pg", "offset", "start", "cursor", "after"})
_MORE = re.compile(r"(?i)^\s*(?:load|show) (?:more|all)\b")
_FIGURE = re.compile(r"\d+(?:[.,'’ \u00a0\u202f]\d+)*")
_NEGATIVE = re.compile(r"[-−]\s*(?:[A-Z]{3}\s*|[€$£¥]\s*)?\d|^\s*\([^()]*\d[^()]*\)\s*$")
_CURRENCY = re.compile(r"\b[A-Z]{3}\b|[€$£¥]")
_SUM_ROW = re.compile(r"(?i)^\s*(?:sub-?total|total|sum)\b")
_COMPARISON = re.compile(r"^\s*(>=|<=|>|<)\s*(.+)$")
_ISO = re.compile(r"\d{4}-\d\d-\d\d")
_SCALES = frozenset({10.0, 100.0, 1000.0})

HOW = ('give it in "computed" as {"sum": "<amount column>", "where": {"<column>": "<text its cell holds>"}}; '
       "Hydra adds the rows")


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


def _tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    """Runs of "cell | cell" lines of a page's text: the first is the header."""

    out: list[tuple[list[str], list[list[str]]]] = []
    block: list[list[str]] = []
    for line in [*text.splitlines(), ""]:
        if "|" in line:
            block.append([cell.strip() for cell in line.split("|")])
            continue
        if len(block) > 1:
            out.append((block[0], block[1:]))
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

    def total(self, spec: Mapping[str, Any]) -> tuple[float | int | None, str, str]:
        """(the sum, how it was made, why not) of one column over the rows the spec picks."""

        column, where = spec.get("sum"), spec.get("where") or {}
        if not isinstance(column, str) or not isinstance(where, Mapping):
            return None, "", HOW
        for wanted in where.values():
            ends = {m[1][0] for w in (wanted if isinstance(wanted, list) else [wanted])
                    if (m := _COMPARISON.match(str(w))) and _ISO.fullmatch(m[2].strip())}
            if len(ends) == 1:  # "since January" takes next year's rows too
                return None, "", 'give both ends of a period: [">=<first day>", "<=<last day>"], or the year as text'
        lists = self._lists([column, *map(str, where)])
        if not lists:
            return None, "", f"no table you saw has the columns {', '.join([column, *map(str, where)])}"
        if len(lists) > 1:
            return None, "", "several different lists have these columns, so which rows to add is not clear"
        if why := self._unread(lists[0]):
            return None, "", why
        figures: list[float] = []
        currencies: set[str] = set()
        for entry in lists[0]:
            header = entry["header"]
            at = _column(header, column)
            assert at is not None
            for row in entry["rows"]:
                if _is_sum_row(row):
                    continue
                if len(row) != len(header):
                    return None, "", "a row of the table does not line up with its header"
                picked = [_matches(row[_column(header, str(name))], wanted)  # type: ignore[index]
                          for name, wanted in where.items()]
                if None in picked:
                    return None, "", "a comparison in where needs a date written YYYY-MM-DD or a number"
                if not all(picked):
                    continue
                figure = amount(row[at])
                if figure is None:
                    return None, "", f"{row[at]!r} in {column} is not one figure"
                figures.append(figure)
                currencies |= set(_CURRENCY.findall(row[at]))
        if not figures:
            return None, "", "no row matches where"
        if len(currencies) > 1:
            return None, "", f"the rows are in different currencies: {', '.join(sorted(currencies))}"
        value = round(sum(figures), 6)
        picks = ", ".join(f"{k}={v}" for k, v in where.items())
        how = f"sum of {column}" + (f" where {picks}" if picks else "") + f" over {len(figures)} rows"
        return int(value) if value == int(value) else value, how, ""

    def hand_sum_of_rows(self, expression: str) -> bool:
        """Does the arithmetic add up rows of a listed column by hand, other than the whole column?

        A hand-added column is taken only when it holds every row of a list read to its end: a row
        left out, or counted once too often, cannot be told from a choice of rows.
        """

        try:
            tree = ast.parse(expression.replace(",", "").strip(), mode="eval").body
        except (SyntaxError, ValueError, RecursionError):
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
            dated = _ISO.search(cell)
            left, right = (dated[0] if dated else None), bound
        else:
            left, right = amount(cell), amount(bound)
        if left is None or right is None:
            return None
        return bool({">": left > right, ">=": left >= right, "<": left < right, "<=": left <= right}[sign])
    return bool(text) and re.search(rf"(?<!\w){re.escape(text.casefold())}(?!\w)", cell.casefold()) is not None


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
