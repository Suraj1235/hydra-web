"""One response read into record sets, from the best form the site offers.

Why here: a site states the same records as JSON, as data embedded for its own
scripts, as structured markup and as visible structure. All are read by parsers,
never by a model, and each set says which form it came from so the engine can
take the most exact one (§14.6.1, §14.6.3).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from ..resolve.htmlpage import (MAX_TEXT, Node, detail_record, href_of, main_area, next_link, number_mark, parse_html,
                                record_groups, slug, text_of)

__all__ = ["Link", "Page", "RecordSet", "read"]

RANK = {"api": 4, "embedded": 3, "structured": 2, "markup": 1}
_ASSIGNED = re.compile(r"(?:=|\()\s*(?=[\[{])")
_WORD_NUMBERS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_COUNTED = re.compile(r"(?<![\w.,])(\d{1,7})\s+([a-z]{3,15}(?:\s+(?:left|available|remaining|per\s+[a-z]{3,10}))?)\b")
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.S | re.I)
_LINK_KEY = re.compile(r"^(?:url|href|link|html_url|permalink|@id)$")


@dataclass
class RecordSet:
    kind: str  # api, embedded, structured, markup
    signature: str  # what repeats: the same on every page of one shape
    records: list[dict[str, Any]]
    links: list[str]  # each record's own page, or ""


@dataclass
class Link:
    url: str
    text: str


@dataclass
class Page:
    url: str
    sets: list[RecordSet] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    next: str = ""
    links: list[Link] = field(default_factory=list)
    text: str = ""  # the main text, for the quarantined call only

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(data: Mapping[str, Any]) -> Page:
        return Page(data["url"], [RecordSet(**s) for s in data["sets"]], dict(data["detail"]), data["next"],
                    [Link(**link) for link in data["links"]], data["text"])


def _flat(value: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    """Nested objects as ``author.name``; lists of names stay lists."""

    out: dict[str, Any] = {}
    for key, item in value.items():
        name = prefix + (key if key == "@id" else slug(str(key).lstrip("@")) or str(key))
        if isinstance(item, Mapping):
            out.update(_flat(item, name + ".") if len(prefix) < 40 else {})
        elif isinstance(item, list):
            names = [i.get("name") if isinstance(i, Mapping) else i for i in item]
            if all(isinstance(n, (str, int, float)) for n in names):
                out[name] = names
        elif item is not None:
            out[name] = item
    return out


def _lists(value: Any, path: str = "$", depth: int = 0) -> list[tuple[str, list[Mapping[str, Any]]]]:
    """Every list of objects inside ``value``, with where it is."""

    if depth > 6:
        return []
    if isinstance(value, list):
        objects = [v for v in value if isinstance(v, Mapping)]
        if objects and len(objects) == len(value):
            return [(path, objects)]
        return [found for v in value[:20] for found in _lists(v, path + "[]", depth + 1)]
    if isinstance(value, Mapping):
        return [found for k, v in value.items() for found in _lists(v, f"{path}.{k}", depth + 1)]
    return []


def _set(kind: str, signature: str, objects: Sequence[Mapping[str, Any]], base: str) -> RecordSet:
    records, links = [], []
    for item in objects:
        record = _flat(item)
        link = next((v for k, v in record.items() if _LINK_KEY.match(k) and isinstance(v, str)), "")
        records.append(record)
        links.append(_same_origin(urljoin(base, link), base) if link else "")
    return RecordSet(kind, signature, records, links)


def _same_origin(url: str, base: str) -> str:
    there, here = urlsplit(url), urlsplit(base)
    return url.split("#")[0] if (there.scheme, there.netloc) == (here.scheme, here.netloc) else ""


def _json_next(data: Any, headers: Mapping[str, str], base: str) -> str:
    header = next((v for k, v in headers.items() if k.lower() == "link"), "")
    for target, params in re.findall(r"<([^>]*)>([^<]*)", header):
        if re.search(r'\brel\s*=\s*"?next\b', params, re.I):
            return urljoin(base, target.strip())
    if isinstance(data, Mapping):
        nested = data.get("links")
        links: Mapping[str, Any] = nested if isinstance(nested, Mapping) else {}
        for value in (data.get("next"), data.get("next_url"), data.get("next_page_url"), links.get("next")):
            if isinstance(value, str) and value.startswith(("http://", "https://", "/", "?")):
                return urljoin(base, value)
    return ""


def _scripts(markup: str, base: str) -> list[RecordSet]:
    """JSON a page carries: JSON-LD, ``application/json`` blocks and arrays assigned in scripts."""

    sets: list[RecordSet] = []
    typed: dict[str, list[Mapping[str, Any]]] = {}
    for found_script in _SCRIPT.finditer(markup):
        attributes, body = found_script[1].lower(), found_script[2].strip()
        if not body or "src=" in attributes or len(body) > 4_000_000:
            continue
        found_type = re.search(r"type\s*=\s*[\"']?([^\"'\s>]+)", attributes)
        kind = found_type[1] if found_type else ""
        values: list[Any] = []
        if "json" in kind:
            try:
                values = [json.loads(body)]
            except ValueError:
                continue
        else:
            end = 0
            for found in _ASSIGNED.finditer(body):
                if found.end() < end or len(values) >= 20:
                    continue
                try:
                    value, end = json.JSONDecoder().raw_decode(body, found.end())
                except (ValueError, RecursionError):
                    continue
                values.append(value)
        if "ld+json" in kind:
            for value in values:
                stack = value if isinstance(value, list) else [value]
                while stack:
                    item = stack.pop(0)
                    if not isinstance(item, Mapping):
                        continue
                    stack += item.get("@graph") or []
                    stack += [e.get("item", e) for e in item.get("itemListElement") or [] if isinstance(e, Mapping)
                              and item.get("@type") != "BreadcrumbList"]
                    name = item.get("@type")
                    if isinstance(name, str) and name not in ("BreadcrumbList", "ItemList", "ListItem",
                                                              "Organization", "WebSite", "WebPage"):
                        typed.setdefault(name, []).append(item)
        else:
            for value in values:
                for path, objects in _lists(value):
                    if len(objects) >= 2:
                        sets.append(_set("embedded", path, objects, base))
    sets += [_set("structured", f"ld:{name}", objects, base) for name, objects in typed.items()]
    return sets


def _declared(row: Node) -> dict[str, Any]:
    """Values under the names the markup itself gives them (``itemprop`` and class words)."""

    found: dict[str, list[str]] = {}
    for node in [row, *row.walk()]:
        classes = node.attrs.get("class", "").split()
        if any(re.search(r"rating|stars", c, re.I) for c in classes):
            for word in classes:
                if word.lower() in _WORD_NUMBERS:
                    found.setdefault("rating", []).append(str(_WORD_NUMBERS[word.lower()]))
        names = [node.attrs["itemprop"]] if node.attrs.get("itemprop") else classes
        if node is row or node.hidden or not names or len(node.elements()) > 3 \
                or any(e.elements() or e.attrs.get("class") for e in node.elements() if e.tag not in ("i", "br")):
            continue
        value = node.attrs.get("content") or text_of(node)
        if not value or len(value) > 2_000:
            continue
        for name in names:
            if (key := slug(name)) and value not in found.get(key, ()):
                found.setdefault(key, []).append(value)
    return {k: v[0] if len(v) == 1 else v for k, v in found.items()}


def _whole(text: str, row: Node) -> str:
    """A cut-off label ("A Light in the ...") as the full one the markup also carries."""

    stem = text.rstrip(".\u2026 ")
    if stem == text.rstrip() or not stem:
        return text
    for node in [row, *row.walk()]:
        for attribute in ("title", "alt"):
            if (full := node.attrs.get(attribute, "")).startswith(stem):
                return full
    return text


def _strings(node: Node) -> str:
    stack: list[Node | str] = [node]
    parts: list[str] = []
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            parts.append(item)
        elif not item.hidden and item.tag not in ("script", "style"):
            stack.extend(reversed(item.children))
    return " ".join("".join(parts).split())


def _uncut(value: str, row: Node) -> str:
    """A long text in full: the page reader caps each piece, and a cut value is a wrong value."""

    if len(value) < MAX_TEXT - 1:  # a space lost at the cut leaves one less
        return value
    whole = [text for node in [row, *row.walk()] if (text := _strings(node)).startswith(value)]
    return min(whole, key=len) if whole else value


def _enrich(record: dict[str, Any], row: Node) -> dict[str, Any]:
    out = dict(record)
    for key, value in _declared(row).items():
        if key not in out or key in ("name", "text", "description"):
            out[key] = value
    heading = next((n for n in row.walk() if n.tag in ("h1", "h2", "h3", "h4", "h5", "h6")), None)
    if heading is not None and row.tag != "body" and (title := _whole(text_of(heading), heading)):
        out["title"] = title  # the row's own heading, even when it reads like a date or a number
    for key in ("name", "title"):
        if isinstance(out.get(key), str):
            out[key] = _whole(out[key], row)
    return {key: _uncut(value, row) if isinstance(value, str) else value for key, value in out.items()}


def _counted(area: Node) -> dict[str, Any]:
    """Counts a sentence states with their noun: "19 seats left" is ``seats_left``."""

    found: dict[str, Any] = {}
    for node in area.walk():
        if node.tag in ("p", "li", "span", "dd", "div") and not node.hidden \
                and not any(e.tag not in ("b", "strong", "em", "span", "a") for e in node.elements()):
            for count, words in _COUNTED.findall(text_of(node)[:500]):
                found.setdefault(slug(words), int(count))
    return found


def _headed(rows: list[Node], records: list[dict[str, Any]]) -> tuple[list[Node], list[dict[str, Any]]]:
    """A table with no ``th`` row whose first row is words over columns of figures: that row names them."""

    table = rows[0].closest("table")
    if rows[0].tag != "tr" or table is None or len(rows) < 3 or any(n.tag == "th" for n in table.walk()):
        return rows, records
    cells = [[text_of(c) for c in row.elements() if c.tag == "td"] for row in rows]
    head = cells[0]
    figures = [i for i in range(len(head)) if all(len(r) == len(head) and r[i][:1].isdigit() for r in cells[1:])]
    if not figures or any(re.search(r"\d", h) or not h or len(h) > 40 for h in head):
        return rows, records
    named = []
    for row in cells[1:]:
        record = {slug(h): v for h, v in zip(head, row)}
        named.append(record)
    return rows[1:], named


def _row_link(row: Node, url: str) -> str:
    """The row's own page: its first link that is not a button, else its first link."""

    anchors = [n for n in [row, *row.walk()] if n.tag == "a" and href_of(n, url)]
    return href_of(anchors[0], url) if anchors else ""


def _next_anchor(root: Node, url: str) -> str:
    """A link the site itself labels as the next page, wherever it points on the same site."""

    for node in root.walk():
        if node.tag != "a" or not (target := href_of(node, url)) or target == url:
            continue
        holders = node.attrs.get("class", "").split() + (node.parent.attrs.get("class", "").split()
                                                         if node.parent is not None else [])
        if "next" in holders or text_of(node).strip(" \u2192\u00bb\u203a>").lower() in ("next", "next page"):
            return target
    return ""


def read(url: str, body: str, content_type: str, headers: Mapping[str, str] | None = None) -> Page:
    """Every record set, the one-record reading, the next page and the links of one response."""

    stripped = body.lstrip()
    if "json" in content_type or stripped[:1] in ("{", "["):
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if data is not None:
            sets = [_set("api", path, objects, url) for path, objects in _lists(data)]
            detail = _flat(data) if isinstance(data, Mapping) else {}
            return Page(url, sets, detail, _json_next(data, headers or {}, url))
    root = parse_html(body)
    area = main_area(root)
    lang = next((n.attrs.get("lang", "") for n in root.walk() if n.tag == "html"), "")
    mark = number_mark(area, lang)
    sets = _scripts(body, url)
    for rows, records in record_groups(area, url, mark):
        rows, records = _headed(rows, records)
        first = rows[0]
        signature = f"{first.tag}.{first.attrs.get('class', '')}"
        if first.tag == "tr" and (table := first.closest("table")) is not None:
            heads = [text_of(c) for c in table.walk() if c.tag == "th"]
            signature = "tr:" + ("|".join(heads)[:200] if heads else str(len(first.elements())))
        records = [_enrich(r, row) for r, row in zip(records, rows)]
        sets.append(RecordSet("markup", signature, records, [_row_link(row, url) for row in rows]))
    detail = {**_counted(area), **_enrich(detail_record(area, url, mark), area)}
    for found in sets:
        if found.signature.startswith("ld:") and len(found.records) == 1:
            detail = {**detail, **found.records[0]}
    links: dict[str, str] = {}
    for node in root.walk():
        if node.tag == "a" and (target := href_of(node, url)):
            links.setdefault(target, text_of(node)[:100])
    for node in root.walk():  # a search form sent empty lists everything the site has
        if node.tag == "form" and node.attrs.get("method", "get").lower() == "get" \
                and (target := urljoin(url, node.attrs.get("action", ""))) and _same_origin(target, url):
            links.setdefault(_same_origin(target, url), text_of(node)[:100])
    return Page(url, sets, detail, next_link(root, url) or _next_anchor(root, url), [Link(u, t) for u, t in links.items()],
                text_of(area)[:8_000])
