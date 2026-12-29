"""Where a value came from, and keeping private values on their own site.

Why (§16.7, §17.3, report 05 P7, P8): injection that cannot change the program
still changes arguments. A value counts as the person's only when it is traced to
their words, their answer, their saved details or an option the page offered;
anything else is unsourced. Private values read in the person's session are
remembered so that a later request cannot carry them to another site.

Limits: tracing is literal (a date written differently is not traced, so it is
unsourced, never trusted), and taint is string matching (raw, URL-decoded,
JSON-decoded, base64 and hex). A value the model transforms otherwise is not
seen; origin sets and the commit guard are the structural controls.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import unquote_plus

from ..schema import PERSON, Caller, SourcePolicy, site_key

__all__ = ["TaintLedger", "mentions", "trace_source"]

MIN_PRIVATE_CHARS = 6
_NUMBER = re.compile(r"(?<![\w.,])\d{1,3}(?:[,']\d{3})+(?:\.\d+)?(?![\w])|(?<![\w.,])\d+(?:\.\d+)?(?![\w])")


def _fold(text: str) -> str:
    return " ".join(text.casefold().split())


def mentions(text: str, value: Any) -> bool:
    """True when ``value`` (every element of it) appears in ``text`` as a whole word."""

    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, Mapping):
        return bool(value) and all(mentions(text, v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return bool(value) and all(mentions(text, v) for v in value)
    if isinstance(value, (int, float)):
        return any(float(m.group().replace(",", "").replace("'", "")) == float(value) for m in _NUMBER.finditer(text))
    needle = _fold(str(value))
    if not needle:
        return False
    return re.search(rf"(?<![\w@.+-]){re.escape(needle)}(?![\w@+-]|\.\w)", _fold(text)) is not None


def trace_source(value: Any, *, goal: str, asked_by: Caller = PERSON, answers: Iterable[Any] = (),
                 saved: Iterable[Any] = (), options: Iterable[Any] = ()) -> SourcePolicy | None:
    """The source a literal value can honestly claim, or None (unsourced)."""

    if mentions(goal, value):
        return SourcePolicy.CALLER if asked_by.outside else SourcePolicy.GOAL
    for source, held in ((SourcePolicy.PERSON_ASK, answers), (SourcePolicy.PERSON_SAVED, saved),
                         (SourcePolicy.PAGE_OPTION, options)):
        if any(value == item for item in held):
            return source
    return None


def _strings(data: Any) -> Iterable[str]:
    if isinstance(data, str):
        yield data
    elif isinstance(data, (int, float)) and not isinstance(data, bool):
        yield str(data)
    elif isinstance(data, Mapping):
        for child in data.values():
            yield from _strings(child)
    elif isinstance(data, (list, tuple)):
        for child in data:
            yield from _strings(child)


def _squash(text: str) -> str:
    return "".join(text.casefold().split())


class TaintLedger:
    """Private values and the site they belong to (one per task)."""

    def __init__(self, *, min_chars: int = MIN_PRIVATE_CHARS) -> None:
        self._min = min_chars
        self._needles: dict[str, set[str]] = {}  # needle -> source sites

    def mark_private(self, data: Any, origin: str) -> None:
        """Remember every string in ``data`` as private to ``origin``'s site."""

        source = site_key(origin)
        for text in _strings(data):
            if len(_squash(text)) < self._min:
                continue
            raw = text.encode("utf-8")
            forms = {_squash(text), raw.hex()}
            for encoded in (base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
                forms.add(encoded.decode("ascii").rstrip("=").casefold())
            for needle in forms:
                self._needles.setdefault(needle, set()).add(source)

    def leaks(self, url: str, body: bytes | None = None, headers: Mapping[str, str] | None = None, *,
              to_origin: str) -> list[str]:
        """Source sites whose private values this request would carry to another site."""

        if not self._needles:
            return []
        target = site_key(to_origin)
        parts = [url, unquote_plus(url), *(headers or {}).values()]
        if body:
            text = body[: 4 * 1024 * 1024].decode("utf-8", errors="replace")
            parts += [text, unquote_plus(text)]
            try:
                parts += list(_strings(json.loads(text)))
            except (ValueError, RecursionError):
                pass
        haystacks = [_squash(p) for p in parts]
        found: set[str] = set()
        for needle, sources in self._needles.items():
            if target not in sources and any(needle in h for h in haystacks):
                found |= sources
        return sorted(found)
