"""The operation behind a widget: which URL or body token carries its value (§14.6.2).

Why: when a date range, price filter or sort lands in the URL or a request body,
later runs can build the request instead of operating the widget. The inferrer
finds the token whose position and encoding agree across observed uses. The
strict rule abstains on any ambiguity and is the only one used for a step with
a side effect; the simplest-encoding rule may serve reads that a read-back
confirms.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from ..schema import Encoding, canonical_name, normalize_label
from .text import parse_date

CACHE_BUSTERS = frozenset({"_", "t", "ts", "cb", "nocache", "timestamp", "rnd", "random"})
DATE_FORMATS = ("%Y-%m-%d", "%Y%m%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y", "epoch_s", "epoch_ms")
Where = Literal["query", "path", "fragment", "body"]


def encode(value: Any, encoding: Encoding) -> str | None:
    """``value`` as it would be written on the wire under ``encoding``."""

    if encoding.kind == "date":
        day = parse_date(value)
        if day is None:
            return None
        if encoding.format in ("epoch_s", "epoch_ms"):
            seconds = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())
            return str(seconds if encoding.format == "epoch_s" else seconds * 1000)
        return day.strftime(encoding.format or "%Y-%m-%d")
    if encoding.kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = value * (encoding.scale or 1)
        return str(int(round(number))) if abs(number - round(number)) < 1e-9 else f"{number:.10g}"
    if encoding.kind == "bool":
        if not isinstance(value, bool):
            return None
        yes, _, no = (encoding.format or "true/false").partition("/")
        return yes if value else no
    if encoding.kind == "enum":
        return encoding.values.get(str(value))
    text = str(value)
    if encoding.format == "lower":
        return text.lower()
    if encoding.format == "upper":
        return text.upper()
    if encoding.format == "slug":
        return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text


def encodings_for(value: Any) -> list[tuple[int, Encoding]]:
    """Candidate encodings of a value, each with its simplicity rank (lower is simpler)."""

    if isinstance(value, bool):
        return [(i, Encoding(kind="bool", format=f)) for i, f in enumerate(("true/false", "1/0", "on/off", "yes/no"))]
    if isinstance(value, (int, float)):
        return [(1, Encoding(kind="number")), (4, Encoding(kind="number", scale=100.0)),
                (4, Encoding(kind="number", scale=1000.0))]
    if parse_date(value) is not None:
        ranks = {"%Y-%m-%d": 0, "%Y%m%d": 1, "epoch_s": 3, "epoch_ms": 3}
        return [(ranks.get(f, 2), Encoding(kind="date", format=f)) for f in DATE_FORMATS]
    return [(0, Encoding(kind="raw")), (1, Encoding(kind="raw", format="lower")),
            (1, Encoding(kind="raw", format="upper")), (2, Encoding(kind="raw", format="slug"))]


def _leaves(data: Any, path: str = "$", depth: int = 0) -> Sequence[tuple[str, str]]:
    if depth > 12:
        return []
    if isinstance(data, Mapping):
        return [leaf for k, v in data.items() if "'" not in str(k)
                for leaf in _leaves(v, f"{path}.{k}" if re.fullmatch(r"[\w-]+", str(k)) else f"{path}['{k}']",
                                    depth + 1)]
    if isinstance(data, list):
        return [leaf for i, v in enumerate(data) for leaf in _leaves(v, f"{path}[{i}]", depth + 1)]
    if isinstance(data, bool):
        return [(path, "true" if data else "false")]
    return [] if data is None else [(path, str(data))]


def positions(url: str, body: bytes | None = None) -> dict[tuple[Where, str], str]:
    """Every token a value could sit in: query and fragment keys, path segments, body leaves."""

    parts = urlsplit(url)
    found: dict[tuple[Where, str], str] = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        found.setdefault(("query", key), value)
    for index, segment in enumerate(s for s in parts.path.split("/") if s):
        found[("path", str(index))] = segment
    fragment = parts.fragment.split("?", 1)[-1]
    if "=" in fragment:
        for key, value in parse_qsl(fragment, keep_blank_values=True):
            found.setdefault(("fragment", key), value)
    if body:
        try:
            for path, value in _leaves(json.loads(body)):
                found[("body", path)] = value
        except ValueError:
            for key, value in parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True):
                found.setdefault(("body", f"form:{key}"), value)
    return found


@dataclass(frozen=True)
class WidgetUse:
    """One observed use: the value chosen and the URL (or request) it produced."""

    value: Any
    url: str
    body: bytes | None = None
    before_url: str | None = None


def _set_path(data: Any, path: str, value: Any, wire: str) -> None:
    """Write at ``path`` keeping the JSON type the site used there."""

    keys = [m.group(1) or (int(m.group(2)) if m.group(2) else m.group(3))
            for m in re.finditer(r"\.([\w-]+)|\[(\d+)\]|\['([^']*)'\]", path)]
    for key in keys[:-1]:
        data = data[key]
    current = data[keys[-1]]
    if isinstance(current, bool) and isinstance(value, bool):
        data[keys[-1]] = value
    elif isinstance(current, (int, float)):
        data[keys[-1]] = json.loads(wire)
    else:
        data[keys[-1]] = wire


@dataclass(frozen=True)
class Operation:
    """A request template with one slot: where the value goes and how it is written."""

    where: Where
    key: str
    encoding: Encoding
    url: str  # the last observed URL
    body: bytes | None = None

    def build(self, value: Any) -> tuple[str, bytes | None]:
        """The URL (and body) for a new value; cache busters are dropped."""

        wire = encode(value, self.encoding)
        if wire is None:
            raise ValueError(f"{value!r} cannot be written as {self.encoding.kind} {self.encoding.format or ''}")
        parts = urlsplit(self.url)
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in CACHE_BUSTERS]
        path, fragment, body = parts.path, parts.fragment, self.body
        if self.where == "query":
            query = [(k, wire if k == self.key else v) for k, v in query]
        elif self.where == "path":
            segments = path.split("/")
            filled = [i for i, s in enumerate(segments) if s]
            segments[filled[int(self.key)]] = quote(wire, safe="")
            path = "/".join(segments)
        elif self.where == "fragment":
            head, mark, pairs = fragment.rpartition("?")
            items = [(k, wire if k == self.key else v) for k, v in parse_qsl(pairs, keep_blank_values=True)]
            fragment = head + mark + urlencode(items)
        elif body is not None and self.key.startswith("form:"):
            items = parse_qsl(body.decode(), keep_blank_values=True)
            body = urlencode([(k, wire if f"form:{k}" == self.key else v) for k, v in items]).encode()
        elif body is not None:
            data = json.loads(body)
            _set_path(data, self.key, value, wire)
            body = json.dumps(data).encode()
        return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query, safe="/:,"), fragment)), body


def _matches_name(key: str, name: str) -> bool:
    label = key.rsplit(".", 1)[-1].removeprefix("form:")
    return normalize_label(label) == normalize_label(name) or (
        canonical_name(name) is not None and canonical_name(label) == canonical_name(name))


def infer_operation(uses: Sequence[WidgetUse], *, name: str | None = None, strict: bool = True) -> Operation | None:
    """The operation the uses agree on, or ``None`` (abstain)."""

    if not uses:
        return None
    observed = [positions(u.url, u.body) for u in uses]
    common = set(observed[0]).intersection(*observed[1:])
    for use, tokens in zip(uses, observed):
        if use.before_url is not None:  # an unchanged token was not set by the widget
            before = positions(use.before_url)
            common = {p for p in common if before.get(p) != tokens[p]}
    candidates: list[tuple[tuple[Where, str], int, int, Encoding]] = []
    for position in sorted(common):
        for order, (rank, encoding) in enumerate(encodings_for(uses[0].value)):
            if all(encode(u.value, encoding) == tokens[position] for u, tokens in zip(uses, observed)):
                candidates.append((position, rank, order, encoding))
    # Where the text goes through unchanged, case and slug variants that also agree add nothing.
    plain = {c[0] for c in candidates if c[3].kind == "raw" and c[3].format is None}
    candidates = [c for c in candidates if not (c[0] in plain and c[3].kind == "raw" and c[3].format)]
    if not candidates:
        return None
    if strict:
        if len(candidates) != 1:
            return None
        chosen = candidates[0]
    else:
        best = min(c[1] for c in candidates)
        simplest = [c for c in candidates if c[1] == best]
        places = {c[0] for c in simplest}
        if len(places) > 1:
            named = {p for p in places if name and _matches_name(p[1], name)}
            if len(named) != 1:
                return None
            simplest = [c for c in simplest if c[0] in named]
        chosen = min(simplest, key=lambda c: c[2])
    (where, key), _, _, encoding = chosen
    return Operation(where=where, key=key, encoding=encoding, url=uses[-1].url, body=uses[-1].body)
