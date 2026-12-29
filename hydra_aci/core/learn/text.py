"""Names, value types, URL patterns and page words for compiled commands.

Why one place: the compiler, the explorer and bundle export must name the same
value the same way, and no value the person or a run typed may end up stored
(§11.4, SCH-20): names, steps and URL patterns refer to parameters only.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Mapping
from datetime import date
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

from ..safety import strip_agent_directives
from ..schema import canonical_name, normalize_label, redact_text

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_OPAQUE = re.compile(r"(?=[\w.-]*\d)(?=[\w.-]*[A-Za-z])[\w.-]{24,}$")
_TRACKING = frozenset("utm_source utm_medium utm_campaign utm_term utm_content gclid fbclid _ ts cb nocache".split())
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")


def fold(text: str | None) -> str:
    """Case-, width- and punctuation-insensitive words of a label."""

    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text or "").casefold()))


def safe_label(text: str | None, limit: int = 80) -> str:
    """A site's own words as they may be quoted in a step: one line, no hidden text, no directives."""

    kept, _ = strip_agent_directives(text or "")
    line = " ".join(redact_text(kept).split()).replace('"', "'")
    return line if len(line) <= limit else line[: limit - 1] + "\u2026"


def param_name(label: str | None, taken: Collection[str] = ()) -> str:
    """A parameter name from a label: the canonical name when there is one, then ``name_2``."""

    base = canonical_name(label or "") or normalize_label(label or "") or "value"
    base = base[:60]
    if base not in taken:
        return base
    return next(f"{base}_{n}" for n in range(2, 1000) if f"{base}_{n}" not in taken)


def is_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def value_schema(value: Any) -> dict[str, Any]:
    """The JSON type of one observed value; nothing narrower than what was seen."""

    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if is_iso_date(value):
        return {"type": "string", "format": "date"}
    return {"type": "string"}


def date_forms(value: str) -> tuple[str, ...]:
    """The ways a page commonly shows an ISO date, folded."""

    if not is_iso_date(value):
        return ()
    day = date.fromisoformat(value)
    month = _MONTHS[day.month - 1]
    short = month[:3]
    forms = (value, f"{day.day} {month} {day.year}", f"{day.day} {short} {day.year}",
             f"{month} {day.day} {day.year}", f"{short} {day.day} {day.year}",
             f"{day.day:02d} {day.month:02d} {day.year}", f"{day.month:02d} {day.day:02d} {day.year}",
             f"{day.day} {month}", f"{day.day} {short}", f"{month} {day.day}", f"{short} {day.day}")
    return tuple(dict.fromkeys(fold(f) for f in forms))


def _matching(token: str, values: Mapping[str, Any]) -> str | None:
    """The one parameter whose value ``token`` is (case folded), else None."""

    wanted = token.casefold()
    found = [name for name, value in values.items()
             if value is not None and not isinstance(value, bool) and str(value).casefold() == wanted]
    return found[0] if len(found) == 1 else None


def url_pattern(url: str, values: Mapping[str, Any] | None = None) -> str:
    """A URL as a pattern: values become ``{name}``; tracking and opaque query values go.

    Only the path, the query keys and values that are parameters are kept, so a
    stored pattern never carries what one run typed.
    """

    values = values or {}
    parts = urlsplit(url)
    carried = {w for v in values.values() if isinstance(v, str) for w in fold(v).split() if len(w) >= 3}
    segments = []
    for segment in parts.path.split("/"):
        name = _matching(segment, values) if segment else None
        hidden = _OPAQUE.fullmatch(segment) or carried & set(fold(segment).split())  # one record's page
        segments.append(f"{{{name}}}" if name else "*" if hidden else segment)
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.casefold() in _TRACKING:
            continue
        name = _matching(value, values)
        if name:
            query.append(f"{quote(key)}={{{name}}}")
        elif not value or (len(value) <= 24 and not _OPAQUE.fullmatch(value) and value.isalpha()):
            query.append(f"{quote(key)}={quote(value)}")
    path = "/".join(segments) or "/"
    netloc = parts.netloc.rsplit("@", 1)[-1]
    return f"{parts.scheme}://{netloc}{path}" + (f"?{'&'.join(query)}" if query else "")


def path_template(url: str) -> str:
    """A URL's path with id-like segments folded to ``*``: two pages of one kind share it."""

    segments = [("*" if re.search(r"\d", s) or _OPAQUE.fullmatch(s) else s) for s in urlsplit(url).path.split("/") if s]
    keys = sorted({k for k, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True) if k not in _TRACKING})
    return "/" + "/".join(segments) + (f"?{','.join(keys)}" if keys else "")
