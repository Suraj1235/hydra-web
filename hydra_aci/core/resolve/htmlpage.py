"""Typed records from a server-rendered page: repeated structures, tables and detail fields (§14.6).

Why one extractor for compiling and running: a command learned from a page must
read the next page the same way, so both sides call :func:`extract`. Names come
from table headers, labels, units and microdata, values are parsed in code
(money, dates, ratings, availability) and nothing hidden from a person is read.
Everything here is data: no text of the page is ever treated as an instruction.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from ..safety.gate import is_antiforgery_name

__all__ = ["Family", "Node", "current_page", "extract", "family_of", "main_area", "next_link", "parse_html", "plural",
           "singular", "slug", "text_of"]

MAX_ITEMS = 500
MAX_TEXT = 500
_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
_IGNORED = frozenset("script style template noscript svg iframe object canvas".split())
_CHROME = frozenset("header nav footer aside".split())
_CONTROLS = frozenset("button select input textarea option label".split())
_INLINE = frozenset("b strong em i small sup sub abbr u s mark code span br wbr".split())
_IMPLIED_END = {"li": {"li"}, "tr": {"tr", "td", "th"}, "td": {"td", "th"}, "th": {"td", "th"}, "p": {"p"},
                "option": {"option"}, "dt": {"dt", "dd"}, "dd": {"dt", "dd"}}
_IMPLIED_STOP = {"li": {"ul", "ol"}, "tr": {"table", "tbody", "thead"}, "td": {"tr", "table"}, "th": {"tr", "table"},
                 "dt": {"dl"}, "dd": {"dl"}, "option": {"select"}, "p": {"div", "body", "li", "td"}}
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|(?:left|top|text-indent)\s*:\s*-\d{3,}")
_CODES = ("CHF USD EUR GBP JPY CNY INR CAD AUD NZD SEK NOK DKK PLN CZK HUF RON BRL MXN ZAR SGD HKD KRW THB "
          "MYR IDR PHP VND TRY AED SAR ILS").split()
_SYMBOLS = {"$": "$", "€": "EUR", "£": "GBP", "¥": "¥", "₹": "INR", "₩": "KRW", "Fr.": "CHF"}
_CURRENCY = r"(?:" + "|".join(_CODES) + r"|US\$|[$€£¥₹₩]|Fr\.)"
_AMOUNT = (r"(?:\d{1,3}(?:[,.'’\u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,4})?)"
           r"(?:\s?(?:million|billion|thousand))?")
_MONEY = re.compile(rf"(?<![A-Za-z])(?:(?P<before>{_CURRENCY})\s?(?P<a>{_AMOUNT})|(?P<b>{_AMOUNT})\s?"
                    rf"(?P<after>{_CURRENCY}))(?:\.-|,-)?(?![A-Za-z\d])")
_OUT = re.compile(r"\b(?:out of stock|sold out|unavailable|not available|fully booked)\b", re.I)
_IN = re.compile(r"^(?:in stock|available)\b\s*(?:[:(]\s*(\d+)\)?)?\.?$|^(\d+)\s+(?:in stock|left|available)$", re.I)
_RATING = re.compile(r"^(?:rat(?:ed|ing)\s*:?\s*)?(\d(?:\.\d+)?)\s*(?:of|out of|/)\s*5\b(?:\s*stars?)?$", re.I)
_STARS = re.compile(r"^([★⭐]+)[☆\s]*(\d(?:\.\d+)?)?(?:\s*(?:of|out of|/)\s*5)?$")
_LABELLED = re.compile(r"^([^\W\d][\w .'-]{0,29}?)\s*:\s+(.{1,200})$")
_WORD_NUMBER = re.compile(r"^([A-Za-z]{3,20})\s+(\d{1,6}(?:\.\d+)?)$")
_NUMBER_WORD = re.compile(r"^(\d{1,6}(?:\.\d+)?)\s+([A-Za-z]{3,20})$")
_NUMBER = re.compile(r"^-?(?:\d{1,3}(?:[,'’]\d{3})+|\d+)(?:\.\d+)?$")
_TIME = re.compile(r"^(?:[01]?\d|2[0-3]):[0-5]\d$")
#: A weight or volume beside a price ("1.5 kg of coffee for CHF 39"), kept so unit prices can be compared.
_QUANTITY = re.compile(r"(?<![\w.,])(\d+(?:\.\d+)?)\s?(kg|g|ml|cl|l)(?![A-Za-z])", re.IGNORECASE)
_IN_UNIT = {"kg": ("weight_kg", 1.0), "g": ("weight_kg", 0.001), "l": ("volume_l", 1.0), "cl": ("volume_l", 0.01),
            "ml": ("volume_l", 0.001)}
_PER = re.compile(r"^(?:/\s*|per\s+|a\s+|each\s+)([A-Za-z]{2,12})\b", re.I)
_PERIODS = {"night": "nightly", "day": "daily", "hour": "hourly", "week": "weekly", "month": "monthly",
            "year": "yearly"}
_ACTION_TEXT = re.compile(r"^(?:book|rent|select|choose|add|buy|view|details?|more|read|reserve|apply|see|show|open)\b",
                          re.I)
_HINTS = ("price", "title", "name", "rating", "description", "date", "time", "stock", "duration", "location")
_NEXT_TEXT = frozenset({"next", "next page", "next »", "next ›", "›", "»", "→", "older"})
_PAGE_KEYS = ("page", "p", "pg")


# -- the tree ----------------------------------------------------------------------------


@dataclass(eq=False)
class Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[Node | str] = field(default_factory=list)
    parent: Node | None = None

    def elements(self) -> list[Node]:
        return [c for c in self.children if isinstance(c, Node)]

    def walk(self, skip: frozenset[str] = frozenset()) -> Iterator[Node]:
        """Every visible element below this one, in document order."""

        stack = [c for c in reversed(self.elements())]
        while stack:
            node = stack.pop()
            if node.tag in skip or node.hidden:
                continue
            yield node
            stack.extend(reversed(node.elements()))

    @property
    def hidden(self) -> bool:
        return (self.tag in _IGNORED or "hidden" in self.attrs or self.attrs.get("aria-hidden") == "true"
                or bool(_HIDDEN_STYLE.search(self.attrs.get("style", ""))))

    def closest(self, tag: str) -> Node | None:
        node: Node | None = self
        while node is not None and node.tag != tag:
            node = node.parent
        return node


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.open = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _IMPLIED_END:
            for index in range(len(self.open) - 1, 0, -1):
                if self.open[index].tag in _IMPLIED_END[tag]:
                    del self.open[index:]
                    break
                if self.open[index].tag in _IMPLIED_STOP.get(tag, set()):
                    break
        node = Node(tag, {k: v or "" for k, v in attrs}, parent=self.open[-1])
        self.open[-1].children.append(node)
        if tag not in _VOID and len(self.open) < 200:
            self.open.append(node)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.open) - 1, 0, -1):
            if self.open[index].tag == tag:
                del self.open[index:]
                return

    def handle_data(self, data: str) -> None:
        self.open[-1].children.append(data)


def parse_html(html: str) -> Node:
    tree = _Tree()
    tree.feed(html)
    tree.close()
    return tree.root


def _clean(text: str) -> str:
    return " ".join(text.split())[:MAX_TEXT]


def text_of(node: Node, skip: frozenset[str] = _CONTROLS) -> str:
    """The visible text below ``node``, without controls."""

    parts: list[str] = []
    stack: list[Node | str] = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
        elif item is node or not (item.tag in skip or item.hidden):
            if item.tag not in _INLINE:
                parts.append(" ")
            stack.append(" " if item.tag not in _INLINE else "")
            stack.extend(reversed(item.children))
    return _clean("".join(parts))


def main_area(root: Node) -> Node:
    body = root
    for node in root.walk():
        if node.tag == "main" or node.attrs.get("role") == "main":
            return node
        if node.tag == "body" and body is root:
            body = node
    return body


def slug(text: str, limit: int = 32) -> str:
    """An identifier made of the text's words (``Pick-up date`` is ``pick_up_date``)."""

    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    name = re.sub(r"[^a-z0-9]+", "_", folded).strip("_")[:limit].strip("_")
    return f"f_{name}" if name[:1].isdigit() else name


def singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("ches", "shes", "xes", "sses")):
        return word[:-2]
    return word[:-1] if word.endswith("s") and not word.endswith("ss") and len(word) > 3 else word


def plural(word: str) -> str:
    word = singular(word)
    if word.endswith("y") and word[-2:-1] not in "aeiou":
        return word[:-1] + "ies"
    return word + ("es" if word.endswith(("ch", "sh", "x", "ss")) else "s")


# -- links --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Family:
    """Links that differ in one place: the last path segment or one query value."""

    prefix: str  # "/product/" or "/item?id="
    value: str
    url: str

    @property
    def noun(self) -> str:
        path = self.prefix.split("?")[0]
        parts = [p for p in path.split("/") if p]
        return slug(parts[-1]) if parts else ""

    @property
    def query_key(self) -> str:
        return self.prefix.split("?")[1].rstrip("=") if "?" in self.prefix else ""


def family_of(url: str) -> Family | None:
    parts = urlsplit(url)
    segments = parts.path.split("/")
    query = parse_qsl(parts.query)
    if len(query) == 1 and query[0][0] not in _PAGE_KEYS and query[0][1]:
        return Family(f"{parts.path}?{query[0][0]}=", query[0][1], url)
    if len(segments) < 3 or not segments[-1]:
        return None
    return Family("/".join(segments[:-1]) + "/", unquote(segments[-1]), url)


def href_of(node: Node, base: str) -> str:
    """The absolute same-origin URL of a link, or ``""``."""

    href = node.attrs.get("href", "").strip()
    if not href or href.startswith("#"):
        return ""
    url = urljoin(base, href).split("#", 1)[0]
    here, there = urlsplit(base), urlsplit(url)
    return url if (here.scheme, here.netloc) == (there.scheme, there.netloc) else ""


def links_in(node: Node, base: str, skip: frozenset[str] = frozenset()) -> list[tuple[Node, str]]:
    found = []
    for child in node.walk(skip):
        if child.tag == "a" and (url := href_of(child, base)):
            found.append((child, url))
    return found


def current_page(url: str) -> int:
    for key, value in parse_qsl(urlsplit(url).query):
        if key in _PAGE_KEYS and value.isdigit():
            return int(value)
    return 1


def next_link(root: Node, url: str) -> str | None:
    """The next page the site itself links to (``rel=next``, "Next", or page number + 1)."""

    here = urlsplit(url)
    for node in root.walk():
        if node.tag in ("a", "link") and "next" in node.attrs.get("rel", "").split() and (found := href_of(node, url)):
            return found
    for node, found in links_in(root, url):
        parts = urlsplit(found)
        if parts.path != here.path:
            continue
        number = next((int(v) for k, v in parse_qsl(parts.query) if k in _PAGE_KEYS and v.isdigit()), None)
        if number == current_page(url) + 1:
            return found
        if number is None and text_of(node).lower() in _NEXT_TEXT and found != url:
            return found
    return None


def pager_key(root: Node, url: str) -> str | None:
    """The query parameter the site's own page links use, if the list is paged."""

    here = urlsplit(url)
    for _, found in links_in(root, url):
        parts = urlsplit(found)
        if parts.path == here.path:
            for key, value in parse_qsl(parts.query):
                if key in _PAGE_KEYS and value.isdigit():
                    return key
    return None


# -- values --------------------------------------------------------------------------------


def _number(text: str) -> float | None:
    from ..execute.tables import parse_number

    return parse_number(text, ".").value


def _date(text: str) -> str | None:
    from ..execute.tables import parse_date

    found = parse_date(text)
    return found.isoformat() if found else None


def _money(match: re.Match[str], mark: str) -> tuple[float, str] | None:
    from ..execute.tables import parse_number

    value = parse_number(match["a"] or match["b"], mark).value
    currency = match["before"] or match["after"]
    return None if value is None else (value, _SYMBOLS.get(currency, currency))


def _mark(texts: Iterable[str], lang: str) -> str:
    from ..execute.tables import decimal_mark

    amounts = [m["a"] or m["b"] for text in texts for m in _MONEY.finditer(text)]
    return decimal_mark(amounts, lang or "en") or "."


def _money_name(text: str, match: re.Match[str], hint: str) -> str:
    after = text[match.end():].strip(" ()")
    before = text[:match.start()].strip(" ()")
    if found := _PER.match(after):
        unit = found[1].lower()
        return _PERIODS.get(unit, f"price_per_{slug(unit)}")
    if re.match(r"(?:in )?total\b", after, re.I):
        return "total"
    label = before.rstrip(":").strip()
    words = label.lower().split()
    if label and len(words) <= 3 and (before.endswith(":") or words[-1] in (
            "total", "subtotal", "price", "fee", "fare", "deposit", "rate", "cost")):
        return slug(label)
    if label.lower() in ("was", "before", "instead of"):
        return "was_price"
    return hint or "price"


def classify(text: str, hint: str, mark: str) -> list[tuple[str, Any]]:
    """The named, typed values one chunk of text states; ``[]`` for plain unlabelled text."""

    text = text.strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    if not text:
        return []
    if _OUT.search(text) and len(text) <= 40:
        return [("in_stock", False)]
    if found := _IN.match(text):
        count = found[1] or found[2]
        return [("in_stock", True)] + ([("stock", float(count))] if count else [])
    if found := _RATING.match(text):
        return [("rating", float(found[1]))]
    if found := _STARS.match(text):
        return [("rating", float(found[2]) if found[2] else float(len(found[1])))]
    money = list(_MONEY.finditer(text))
    if money and len(text) <= 80:
        out: list[tuple[str, Any]] = []
        for match in money:
            if (parsed := _money(match, mark)) is None:
                continue
            out.append((_money_name(text, match, hint) if len(money) == 1 else (hint or "price"), parsed[0]))
            out.append(("currency", parsed[1]))
        return out
    if day := _date(text):
        return [(hint or "date", day)]
    if _TIME.match(text):
        return [(hint or "time", text)]
    if _NUMBER.match(text):
        if re.search(r"version|release", hint or ""):
            return [(hint, text)]  # 3.10 is not 3.1
        value = _number(text)
        return [] if value is None or (len(text) > 1 and text.startswith("0") and "." not in text) \
            else [(hint or "number", value)]
    if found := _LABELLED.match(text):
        label, rest = slug(found[1]), found[2]
        if label and len(found[1].split()) <= 4:
            inner = classify(rest, label, mark)
            return inner or [(label, rest)]
    if (found := _NUMBER_WORD.match(text)) and (not hint or hint == slug(found[2])):
        return [(slug(found[2]), float(found[1]))]
    if found := _WORD_NUMBER.match(text):
        if not hint or hint == slug(found[1]):
            return [(slug(found[1]), float(found[2]))]
    return []


def _hint(node: Node) -> str:
    """A field name the markup declares: microdata first, then a plain class or id word."""

    declared = node.attrs.get("itemprop", "")
    if declared:
        return slug(declared)
    words = set(re.split(r"[^a-z]+", f"{node.attrs.get('class', '')} {node.attrs.get('id', '')}".lower()))
    return next((h for h in _HINTS if h in words), "")


def _chunks(node: Node, skip: frozenset[str] = frozenset()) -> Iterator[tuple[Node, str]]:
    """``(element, text)`` for every separate piece of text below ``node``."""

    if node.hidden or node.tag in _CONTROLS or node.tag in skip:
        return
    direct = any(isinstance(c, str) and c.strip() for c in node.children)
    elements = node.elements()
    if not elements or (direct and all(e.tag in _INLINE for e in elements)) or node.tag == "a":
        if text := text_of(node):
            yield node, text
        return
    for child in node.children:
        if isinstance(child, str):
            if text := _clean(child):
                yield node, text
        else:
            yield from _chunks(child, skip)


def _put(record: dict[str, Any], name: str, value: Any) -> None:
    if name == "currency" and record.get("currency") == value:
        return
    key, number = name, 2
    while key in record:
        key, number = f"{name}_{number}", number + 1
    record[key] = value


def _record(item: Node, url: str, mark: str, prefix: str | None, headers: Sequence[str] = ()) -> dict[str, Any]:
    """One row or card as named values."""

    record: dict[str, Any] = {}
    texts: list[str] = []
    cells: list[tuple[str, Node]] = [("", item)]
    if item.tag == "tr":
        row = [c for c in item.elements() if c.tag in ("td", "th")]
        cells = [(headers[i] if i < len(headers) else "", c) for i, c in enumerate(row)]
    identity = ""
    for node in [item, *item.walk()]:
        if node.tag == "a" and (link := href_of(node, url)):
            family = family_of(link.split("?")[0] if prefix and "?" not in prefix else link)
            if family is None or (prefix and family.prefix != prefix):
                continue
            record["id"] = family.value
            if not _ACTION_TEXT.match(text_of(node)):
                identity = text_of(node)
            break
    for header, cell in cells:
        for node, text in _chunks(cell):
            anchor = node.closest("a")
            if anchor is not None and anchor is not item and _ACTION_TEXT.match(text) and len(text.split()) <= 3:
                continue
            if header:
                values = classify(text, header, mark)
                if len(values) == 1 and values[0][0] in ("number", "date", "time"):
                    values = [(header, values[0][1])]
                if not values:
                    values = [(header, text)]
            else:
                values = classify(text, _hint(node), mark)
                if not values:
                    if identity and text == identity:
                        values = [("name", text)]
                    else:
                        texts.append(text)
            for name, value in values:
                _put(record, name, value)
            if any(name == "currency" for name, _ in values) and (size := _QUANTITY.search(text)):
                field, factor = _IN_UNIT[size[2].lower()]
                _put(record, field, round(float(size[1]) * factor, 6))
    for index, text in enumerate(texts):
        name = "name" if "name" not in record and index == 0 else \
            "description" if len(text) > 60 else "text"
        _put(record, name, text)
    identifier = record.pop("id", None)
    if identifier is not None:
        record["id"] = identifier
    return record


# -- repeated structures -----------------------------------------------------------------


def _header_names(table: Node) -> list[str]:
    for row in table.walk():
        if row.tag == "tr":
            cells = [c for c in row.elements() if c.tag in ("td", "th")]
            if cells and all(c.tag == "th" for c in cells):
                return [slug(text_of(c)) for c in cells]
            return []
    return []


def _data_rows(table: Node) -> list[Node]:
    rows = []
    for row in table.walk():
        if row.tag == "tr" and row.closest("table") is table:
            cells = [c for c in row.elements() if c.tag in ("td", "th")]
            if len(cells) >= 2 and not all(c.tag == "th" for c in cells):
                rows.append(row)
    return rows


def _containers(area: Node, url: str, prefix: str) -> list[Node]:
    """For each link of the family, the largest element around it that holds no other target."""

    def targets(node: Node) -> set[str]:
        return {link for _, link in links_in(node, url)
                if (f := family_of(link if "?" in prefix else link.split("?")[0])) and f.prefix == prefix}

    found: list[Node] = []
    for anchor, link in links_in(area, url, _CHROME):
        family = family_of(link if "?" in prefix else link.split("?")[0])
        if family is None or family.prefix != prefix:
            continue
        node = anchor
        while (parent := node.parent) is not None and parent is not area \
                and parent.tag not in ("ul", "ol", "tbody", "table", "body", "main") \
                and targets(parent) == {link} \
                and not any(c.tag in ("h1", "h2") for c in parent.walk()):
            node = parent
        if node not in found:
            found.append(node)
    return found


def _siblings(area: Node) -> list[list[Node]]:
    """Groups of sibling elements built alike (cards, list rows)."""

    groups: list[list[Node]] = []
    for node in [area, *area.walk(_CHROME)]:
        alike: dict[tuple[str, str], list[Node]] = {}
        for child in node.elements():
            if child.tag not in ("tr", "option", "br") and not child.hidden and text_of(child):
                alike.setdefault((child.tag, child.attrs.get("class", "")), []).append(child)
        groups += [g for g in alike.values() if len(g) >= 2 and (g[0].tag == "li" or len(g[0].elements()) >= 2)]
    return groups


def _score(records: Sequence[dict[str, Any]]) -> float:
    if not records:
        return 0.0
    width = sum(len(set(r) - {"id", "currency"}) for r in records) / len(records)
    return len(records) * width if width >= 1 else 0.0


def _with_choices(rows: Sequence[Node], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The value each row's own button sends (a plan id), kept on its record so a command can take it."""

    sent: list[dict[str, str]] = []
    for row in rows[:len(records)]:
        fields: dict[str, str] = {}
        for form in [row, *row.walk()]:
            if form.tag != "form" or form.attrs.get("method", "").lower() != "post":
                continue
            for control in form.walk():
                name = control.attrs.get("name", "")
                if control.tag == "input" and control.attrs.get("type", "").lower() == "hidden" and name \
                        and not is_antiforgery_name(name):
                    fields[slug(name, 32)] = control.attrs.get("value", "")
        sent.append(fields)
    for name in set().union(*sent) if sent else ():
        values = [f.get(name) for f in sent]
        if all(values) and len(set(values)) == len(values) > 1:  # one per row: it names the record
            for record, value in zip(records, values):
                record.setdefault(name, value)
    return records


def _list_items(area: Node, url: str, mark: str, prefix: str | None) -> tuple[list[dict[str, Any]], str | None]:
    """The page's main repeated structure as records, and the link family its rows point to."""

    if prefix:
        containers = _containers(area, url, prefix)
        if containers:
            table = containers[0].closest("table") if containers[0].tag == "tr" else None
            headers = _header_names(table) if table is not None else []
            rows = containers[:MAX_ITEMS]
            return _with_choices(rows, [_record(c, url, mark, prefix, headers) for c in rows]), prefix
    candidates: list[tuple[float, int, list[dict[str, Any]], str | None]] = []

    def consider(rows: Sequence[Node], headers: Sequence[str]) -> None:
        families = [family_of(link.split("?")[0]) for row in rows for _, link in links_in(row, url)]
        names = [f.prefix for f in families if f is not None]
        common = max(set(names), key=names.count) if names and names.count(max(set(names), key=names.count)) \
            >= 0.8 * len(rows) else None
        records = _with_choices(rows, [_record(r, url, mark, common, headers) for r in rows[:MAX_ITEMS]])
        score = _score(records)
        if score:
            candidates.append((score, len(candidates), records, common))

    for table in [n for n in area.walk(_CHROME) if n.tag == "table"]:
        if rows := _data_rows(table):
            consider(rows, _header_names(table))
    for group in _siblings(area):
        if group[0].closest("table") is None:
            consider(group, ())
    if not candidates:
        return [], prefix
    best = max(candidates, key=lambda c: (c[0], -c[1]))
    return best[2], best[3]


def _keyed(items: Sequence[dict[str, Any]], headed: bool) -> dict[str, Any]:
    """A two-column table with a header row is also a set of named values (``eur_chf``)."""

    if not headed or not 1 <= len(items) <= 20:
        return {}
    out: dict[str, Any] = {}
    for item in items:
        values = [v for k, v in item.items() if k not in ("currency", "id")]
        if len(values) != 2 or not isinstance(values[0], str) or len(values[0]) > 30:
            return {}
        key = slug(values[0])
        if not key or key in out or key == "items":
            return {}
        out[key] = values[1]
    return out


def _preformatted(node: Node) -> str:
    """A document's own text with its line breaks: a list in it keeps one item per line."""

    parts: list[str] = []
    stack: list[Node | str] = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
        elif not item.hidden:
            stack.extend(reversed(item.children))
    return "\n".join(line.rstrip() for line in "".join(parts).strip().splitlines())


def _detail(area: Node, url: str, mark: str) -> dict[str, Any]:
    record: dict[str, Any] = {}
    title = next((n for n in area.walk() if n.tag == "h1"), None) or \
        next((n for n in area.walk() if n.tag in ("h2", "title")), None)
    if title is not None:
        record["name"] = text_of(title)
    skip = frozenset({"h1", "h2", "h3", "ul", "ol", "table", "form", "pre"}) | _CHROME
    for node in [n for n in area.walk(_CHROME) if n.tag == "pre" and n.closest("form") is None]:
        if body := _preformatted(node):
            _put(record, "text", body[:20_000])
    for node in [n for n in area.walk(_CHROME) if n.tag == "dt"]:
        siblings = node.parent.elements() if node.parent else []
        after = siblings[siblings.index(node) + 1:]
        if after and after[0].tag == "dd" and (label := slug(text_of(node))):
            found = classify(text_of(after[0]), label, mark)
            _put(record, label, found[0][1] if found else text_of(after[0]))
    for table in [n for n in area.walk(_CHROME) if n.tag == "table"]:
        for row in _data_rows(table):
            cells = [c for c in row.elements() if c.tag in ("td", "th")]
            if len(cells) == 2 and cells[0].tag == "th" and (label := slug(text_of(cells[0]))):
                found = classify(text_of(cells[1]), label, mark)
                _put(record, label, found[0][1] if found else text_of(cells[1]))
    for node, text in _chunks(area, skip | {"dl"}):
        values = classify(text, _hint(node), mark)
        if not values and (len(text) > 60 or len(text.split()) >= 8):
            values = [("description", text)]
        for name, value in values:
            _put(record, name, value)
    if "in_stock" not in record and "stock" not in record:
        for form in [n for n in area.walk() if n.tag == "form"]:
            if _OUT.search(text_of(form)):
                record["in_stock"] = False
    return record


def has_headed_table(html: str) -> bool:
    """A table with a header row: a list even when it holds one record ("My trips")."""

    return any(n.tag == "table" and _header_names(n) for n in main_area(parse_html(html)).walk(_CHROME))


def prose_of(html: str) -> str:
    """The page's paragraphs: what a page that is neither a list nor a table of figures says."""

    area = main_area(parse_html(html))
    return " ".join(text_of(n) for n in area.walk(_CHROME) if n.tag == "p" and not n.hidden).strip()


def extract(html: str, url: str, spec: dict[str, Any]) -> dict[str, Any]:
    """``spec["kind"]`` is ``list`` (``items`` plus keyed values), ``detail`` (one record) or ``text``."""

    root = parse_html(html)
    area = main_area(root)
    if spec.get("kind") == "text":
        return {"text": text_of(area)[:20_000]}
    lang = next((n.attrs.get("lang", "") for n in root.walk() if n.tag == "html"), "")
    mark = _mark([text_of(area)], lang)
    if spec.get("kind") == "detail":
        record = _detail(area, url, mark)
        family = family_of(url.split("?")[0])
        if family is not None:
            record.setdefault("id", family.value)
        return record
    items, _ = _list_items(area, url, mark, spec.get("prefix"))
    headed = any(_header_names(n) for n in area.walk(_CHROME) if n.tag == "table")
    data: dict[str, Any] = {"items": items, **_keyed(items, headed)}
    if following := next_link(root, url):
        data["next"] = following
    return data


def record_groups(area: Node, url: str, mark: str) -> list[tuple[list[Node], list[dict[str, Any]]]]:
    """Every repeated structure of the page as ``(row elements, their records)``, tables first."""

    found = []
    for table in [n for n in area.walk(_CHROME) if n.tag == "table"]:
        if rows := _data_rows(table)[:MAX_ITEMS]:
            found.append((rows, [_record(r, url, mark, None, _header_names(table)) for r in rows]))
    for group in _siblings(area):
        if group[0].closest("table") is None:
            rows = group[:MAX_ITEMS]
            found.append((rows, [_record(r, url, mark, None) for r in rows]))
    return found


def detail_record(area: Node, url: str, mark: str) -> dict[str, Any]:
    """The one record a page about one thing states."""

    return _detail(area, url, mark)


def number_mark(area: Node, lang: str) -> str:
    """The decimal mark the page's numbers use."""

    return _mark([text_of(area)], lang)


def list_family(html: str, url: str, prefix: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """The main list of a page and the link family its rows point to (used while compiling)."""

    root = parse_html(html)
    area = main_area(root)
    return _list_items(area, url, _mark([text_of(area)], "en"), prefix)
