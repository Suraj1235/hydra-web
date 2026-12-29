"""The closed set of step failures and their bounded ladders (§14.10.1).

Why closed: every failure lands in exactly one class, found from what the step
already holds (the answer, the page's state, the act's report), so recovery is a
table and not a habit. Where signals overlap the order below decides: a lost
transport explains everything else, then a wall, an overlay, the wrong state,
"not available here", a rejected value, an unfinished set, a silent no-effect.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..schema import FAILURE_LADDER_BOUNDS, FailureClass, PageState, Param, WallKind, normalize_label

__all__ = ["FieldError", "Ladders", "Signs", "classify", "error_message", "field_errors", "is_covered", "is_stale",
           "stated_format", "unavailable"]

_UNAVAILABLE = re.compile(
    r"sold[ -]?out|out of stock|no longer available|not available|unavailable|fully booked|no availability|"
    r"no (seats|rooms|tables|slots|places|cars) (left|available)|ausverkauft|nicht verf\u00fcgbar|agotado|\u00e9puis\u00e9",
    re.I)
_INVALID = re.compile(r"\binvalid\b|\bis required\b|\bmust be\b|\bnot a valid\b|\bbad format\b|\bunknown value\b",
                      re.I)
_COVERED = re.compile(r"covered by|its frame is covered|intercepts pointer|overlay", re.I)
_STALE = re.compile(r"stale handle|removed or re-rendered|changed since it was resolved|no longer matches|"
                    r"page changed|the control was removed|unknown handle", re.I)
_FORMAT = re.compile(r"\b(YYYY|YY|DD|MM)([./ -])(YYYY|YY|DD|MM)\2(YYYY|YY|DD|MM)\b", re.I)
_PART = {"YYYY": "%Y", "YY": "%y", "MM": "%m", "DD": "%d"}


@dataclass(frozen=True)
class FieldError:
    field: str  # the site's name for it
    message: str
    parameter: str | None = None  # the command's parameter it fills
    format: str | None = None  # a date format the site states


@dataclass(frozen=True)
class Signs:
    """What a failed step left behind."""

    lost: bool = False
    wall: WallKind | None = None
    page_state: PageState | None = None
    status: int | None = None
    message: str = ""  # the server's or page's error text
    act_detail: str = ""
    wrong_page: bool = False
    field_errors: tuple[FieldError, ...] = ()
    incomplete: bool = False
    no_effect: bool = False


def unavailable(text: str) -> bool:
    return bool(_UNAVAILABLE.search(text or ""))


def is_covered(detail: str) -> bool:
    return bool(_COVERED.search(detail or ""))


def is_stale(detail: str) -> bool:
    return bool(_STALE.search(detail or ""))


def stated_format(message: str) -> str | None:
    """The strftime form of a date layout a message asks for, e.g. ``DD/MM/YYYY``."""

    found = _FORMAT.search(message or "")
    if not found:
        return None
    parts = [found.group(1).upper(), found.group(3).upper(), found.group(4).upper()]
    if len({p[0] for p in parts}) != 3:
        return None
    return found.group(2).join(_PART[p] for p in parts)


def classify(signs: Signs) -> FailureClass:
    if signs.lost:
        return FailureClass.LOSS
    if signs.wall is not None or signs.page_state is PageState.WALL or signs.status == 429:
        return FailureClass.WALL_OR_RATE_LIMIT
    if signs.page_state is PageState.OVERLAY or is_covered(signs.act_detail):
        return FailureClass.OBSTRUCTION
    if signs.page_state in (PageState.LOGIN, PageState.ERROR) or signs.status == 401 or signs.wrong_page:
        return FailureClass.WRONG_STATE
    if unavailable(signs.message):
        return FailureClass.GOAL_UNMET
    if signs.status is not None and signs.status >= 500:
        return FailureClass.GOAL_UNMET  # the site is down for this operation
    if signs.field_errors or signs.status in (400, 409, 422) or _INVALID.search(signs.message or ""):
        return FailureClass.REJECTION
    if signs.incomplete:
        return FailureClass.PARTIAL_COMPLETION
    if signs.no_effect:
        return FailureClass.SILENT_NON_EFFECT
    return FailureClass.UNKNOWN


def error_message(body: Any, limit: int = 500) -> str:
    """The words an error body gives, from the common shapes (RFC 9457 and others)."""

    out: list[str] = []

    def take(node: Any, depth: int) -> None:
        if depth > 4 or len(out) > 20:
            return
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, Mapping):
            for key in ("detail", "error", "errors", "message", "messages", "title", "reason", "msg", "content",
                        "invalid-params", "invalid_params", "error_description"):
                if key in node:
                    take(node[key], depth + 1)
            if depth and not out:
                for value in list(node.values())[:8]:
                    take(value, depth + 1)
        elif isinstance(node, (list, tuple)):
            for item in node[:10]:
                take(item, depth + 1)

    take(body, 0)
    return "; ".join(dict.fromkeys(out))[:limit]


def _parameter(name: str, params: Sequence[Param]) -> str | None:
    wanted = normalize_label(name)
    for param in params:
        keys = {normalize_label(param.name)} | {normalize_label(m.key) for m in param.maps_to if hasattr(m, "key")}
        keys |= {normalize_label(m.path.rsplit(".", 1)[-1]) for m in param.maps_to if hasattr(m, "path")}
        keys |= {normalize_label(m.name) for m in param.maps_to if m.type == "mcp_arg"}
        for ref in param.maps_to:
            if ref.type == "element":
                described = ref.descriptor
                keys |= {normalize_label(v) for v in (described.name, described.attrs.get("name"),
                                                      described.attrs.get("id")) if v}
        if wanted in keys:
            return param.name
    return None


def field_errors(body: Any, params: Sequence[Param] = ()) -> tuple[FieldError, ...]:
    """Which fields a rejection names, mapped to the command's parameters."""

    found: list[tuple[str, str]] = []
    if isinstance(body, Mapping):
        for key in ("errors", "invalid-params", "invalid_params", "detail", "error", "messages"):
            node = body.get(key)
            if isinstance(node, Mapping):
                if isinstance(node.get("field"), str):
                    found.append((node["field"], str(node.get("message") or node.get("reason") or "")))
                else:
                    for name, message in node.items():
                        text = "; ".join(map(str, message)) if isinstance(message, list) else str(message)
                        if name not in ("message", "code", "type"):
                            found.append((str(name), text))
            elif isinstance(node, list):
                for item in node:
                    if not isinstance(item, Mapping):
                        continue
                    name = item.get("field") or item.get("name") or item.get("param")
                    pointer = item.get("pointer") or item.get("path")
                    if not name and isinstance(pointer, str):
                        name = pointer.rstrip("/").rsplit("/", 1)[-1].rsplit(".", 1)[-1].lstrip("#$")
                    loc = item.get("loc")
                    if not name and isinstance(loc, list) and loc:
                        name = loc[-1]
                    text = item.get("message") or item.get("detail") or item.get("reason") or item.get("msg") or ""
                    if name:
                        found.append((str(name), str(text)))
            elif isinstance(node, str) and isinstance(body.get("field"), str):
                found.append((body["field"], node))
    out = []
    for name, message in dict.fromkeys(found):
        out.append(FieldError(field=name[:100], message=message[:300], parameter=_parameter(name, params),
                              format=stated_format(message)))
    if not out:
        out = _named_in(error_message(body), params)
    return tuple(out[:20])


def _named_in(message: str, params: Sequence[Param]) -> list[FieldError]:
    """``date must be YYYY-MM-DD``: a plain message that complains and names exactly one parameter."""

    if not (stated_format(message) or _INVALID.search(message)):
        return []
    words = set(re.split(r"[^a-z0-9_]+", message.casefold()))
    named = [p for p in params
             if words & {k.casefold() for k in (p.name, *(m.key for m in p.maps_to if hasattr(m, "key")))}]
    if len(named) != 1:
        return []
    return [FieldError(field=named[0].name, message=message[:300], parameter=named[0].name,
                       format=stated_format(message))]


@dataclass
class Ladders:
    """How often each ladder has been climbed, per node and per thing (overlay, state, field, site)."""

    counts: Counter[tuple[str, str, str]] = field(default_factory=Counter)

    def allow(self, node: str, failure: FailureClass, key: str, *, bound: int | None = None) -> bool:
        """Take one more step of this class's ladder, if its bound allows it."""

        limit = FAILURE_LADDER_BOUNDS[failure] if bound is None else bound
        slot = (node, failure.value, key)
        if limit is not None and self.counts[slot] >= limit:
            return False
        self.counts[slot] += 1
        return True

    def used(self, node: str, failure: FailureClass, key: str) -> int:
        return self.counts[(node, failure.value, key)]
