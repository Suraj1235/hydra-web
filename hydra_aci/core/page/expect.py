"""Check an expectation's exact parts on the live page (§14.5, §14.5.1).

Three verdicts, and unsure is never rounded up: a weak expectation, an
unreadable or unresolved element, a response without a body, or absence on a
page that has not settled are all ``unsure``. ``text`` is for the model and is
never checked.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ..ports import CheckResult
from ..schema import (CountChange, ElementDescriptor, Expectation, PredicateOp, ShapePredicate, ValuePredicate,
                      Verdict, constants, json_path_values, url_matches)
from . import matching
from .frames import PageGone, PageUnresponsive

if TYPE_CHECKING:
    from .page import HydraPage, Item

PartResult = tuple[Verdict, str]


def as_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, sort_keys=True, default=str)
    return "" if value is None else str(value)


def _same(actual: str, expected: Any) -> bool:
    text, want = " ".join(actual.split()), " ".join(as_text(expected).split())
    if text == want:
        return True
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        try:
            return float(re.sub(r"[^\d.\-]", "", text)) == float(expected)
        except ValueError:
            return False
    return False


def holds(predicate: ValuePredicate, actual: str) -> bool | None:
    """True or False; None when the predicate cannot be evaluated here (a reference)."""

    op = predicate.op
    if op is PredicateOp.EMPTY:
        return not actual.strip()
    if op is PredicateOp.NOT_EMPTY:
        return bool(actual.strip())
    if predicate.expected is None:
        return None  # a parameter reference the caller did not resolve
    if op is PredicateOp.EQUALS:
        return _same(actual, predicate.expected)
    if op is PredicateOp.CONTAINS:
        return " ".join(as_text(predicate.expected).split()) in " ".join(actual.split())
    if op is PredicateOp.MATCHES:
        pattern = as_text(predicate.expected)
        if len(pattern) > constants.REGEX_PATTERN_MAX_CHARS:
            return None
        try:
            return re.search(pattern, actual[:10_000]) is not None
        except re.error:
            return None
    if op is PredicateOp.ONE_OF:
        options = predicate.expected if isinstance(predicate.expected, (list, tuple)) else [predicate.expected]
        return any(_same(actual, option) for option in options)
    return None


class _Reader:
    """Page reads shared by the parts of one check."""

    def __init__(self, page: HydraPage, since: int) -> None:
        self.page = page
        self.since = since
        self._items: dict[str, list[Item]] = {}
        self._unsettled: bool | None = None

    async def items(self, role: str) -> list[Item]:
        """Elements that can stand for ``role``; rows and cells are read only when named."""

        if role not in self._items:
            self._items[role] = await self.page.items(like=role)
        return self._items[role]

    async def unsettled(self) -> bool:
        if self._unsettled is None:
            try:
                signals = await self.page.call_main("signals")
                self._unsettled = signals["ready"] == "loading" or self.page.capture.busy(self.since)
            except (PageGone, PageUnresponsive):
                self._unsettled = True
        return self._unsettled

    async def absent(self, detail: str) -> PartResult:
        if await self.unsettled():
            return Verdict.UNSURE, f"{detail}, but the page has not settled"
        return Verdict.FAILED, detail


async def _url(reader: _Reader, pattern: str) -> PartResult:
    url = reader.page.pw.url
    if url_matches(pattern, url):
        return Verdict.PASSED, ""
    return await reader.absent(f"url is {url}")


async def _element(reader: _Reader, descriptor: ElementDescriptor) -> PartResult:
    score = matching.presence(descriptor, [i.descriptor for i in await reader.items(descriptor.role)])
    if score >= constants.BIND_SCORE_READ:
        return Verdict.PASSED, ""
    if score < matching.PRESENT_FLOOR:
        return await reader.absent(f"no {descriptor.role} {descriptor.name or ''} on the page")
    return Verdict.UNSURE, f"only a partial match for {descriptor.name or descriptor.role} ({score:.2f})"


async def _element_gone(reader: _Reader, descriptor: ElementDescriptor) -> PartResult:
    score = matching.presence(descriptor, [i.descriptor for i in await reader.items(descriptor.role)])
    if score >= constants.BIND_SCORE_READ:
        return Verdict.FAILED, f"{descriptor.name or descriptor.role} is still on the page"
    if score >= matching.PRESENT_FLOOR or await reader.unsettled():
        return Verdict.UNSURE, f"cannot tell whether {descriptor.name or descriptor.role} is gone"
    return Verdict.PASSED, ""


async def _value(reader: _Reader, predicate: ValuePredicate, element: ElementDescriptor | None) -> PartResult:
    field = predicate.field or element
    if field is None:
        return Verdict.UNSURE, "the value check names no element"
    items = await reader.items(field.role)
    match = matching.bind(field, [i.descriptor for i in items], write=False)
    if match.index is None:
        return Verdict.UNSURE, f"the field did not resolve: {match.reason}"
    item = items[match.index]
    if item.state.get("password") or item.state.get("payment"):
        if predicate.op not in (PredicateOp.EMPTY, PredicateOp.NOT_EMPTY):
            return Verdict.UNSURE, "a secret field is never read back"
        actual: str | None = "filled" if item.state.get("filled") else ""
    else:
        actual = await reader.page.read_value(item.handle)
    if actual is None:
        return Verdict.UNSURE, "the field could not be read back"
    result = holds(predicate, actual)
    if result is None:
        return Verdict.UNSURE, "the expected value is not resolved"
    return (Verdict.PASSED, "") if result else (Verdict.FAILED, f"the field holds {actual[:200]!r}")


async def _response(reader: _Reader, shape: ShapePredicate) -> PartResult:
    capture = reader.page.capture
    # A server push has no status: WebSocket frames answer only a check that names them, or a held send.
    records = [r for r in capture.since(reader.since)
               if (r.resource_type in ("document", "xhr", "fetch")
                   or r.resource_type == "websocket" and (r.held or shape.request is not None))
               and (shape.request is None or url_matches(shape.request, r.url))]
    if shape.request is None:
        records = [r for r in records if r.method not in ("GET", "HEAD", "OPTIONS")] or records
    if not records:
        return await reader.absent("no matching response was seen")
    record = records[-1]
    if record.held:
        return Verdict.FAILED, "the request was held by the request gate"
    if record.status is None:
        return Verdict.UNSURE, "no response yet"
    if not shape.status_ok(record.status):
        return Verdict.FAILED, f"the server answered {record.status}"
    if shape.path is None:
        return Verdict.PASSED, ""
    await capture.drain()
    if record.response_body is None:
        return Verdict.UNSURE, "the response body was not captured"
    try:
        data = json.loads(record.response_body)
    except ValueError:
        return Verdict.UNSURE, "the response is not JSON"
    values = json_path_values(data, shape.path)
    if not values:
        return Verdict.FAILED, f"the response has no {shape.path}"
    if shape.predicate is None:
        return Verdict.PASSED, ""
    results = [holds(shape.predicate, as_text(v)) for v in values]
    if any(r is True for r in results):
        return Verdict.PASSED, ""
    if any(r is None for r in results):
        return Verdict.UNSURE, "the expected value is not resolved"
    return Verdict.FAILED, f"{shape.path} is {as_text(values[0])[:200]!r}"


def _region_match(key: str, wanted: str) -> bool:
    last = wanted.split(" > ")[-1]
    return key == last or key.split(":", 1)[0] == last


def _count_of(found: list[ElementDescriptor], change: CountChange) -> int:
    of = change.of
    assert of is not None
    return sum(1 for item in found
               if matching.role_compatible(of.role, item.role) and matching.same_frame_site(of, item)
               and (not of.name or matching.lexical(of.name, item.name) >= constants.BIND_SCORE_READ)
               and (not change.region or (item.region or "").endswith(change.region.split(" > ")[-1])))


async def _count(reader: _Reader, change: CountChange) -> PartResult:
    before = reader.page.before
    if not before.taken:
        return Verdict.UNSURE, "no count was taken before the act"
    of = change.of
    if of is not None and of.role in ("row", "listitem", "article", "cell", "img", "option") and not of.name:
        was, now = before.roles.get(of.role, 0), (await reader.page.counts("itemCounts")).get(of.role, 0)
    elif of is not None:
        if of.role in ("row", "listitem", "article", "cell", "img", "option"):
            return Verdict.UNSURE, f"named {of.role} elements were not counted before the act"
        now_found = [i.descriptor for i in await reader.items(of.role)]
        was, now = _count_of(before.descriptors(), change), _count_of(now_found, change)
    else:
        counts = await reader.page.counts("regionCounts")
        region = change.region or ""
        was = sum(n for key, n in before.regions.items() if _region_match(key, region))
        now = sum(n for key, n in counts.items() if _region_match(key, region))
    delta = now - was
    ok = {"increase": delta > 0, "decrease": delta < 0, "change": delta != 0}[change.change]
    if ok and change.by is not None:
        ok = abs(delta) == change.by
    if ok:
        return Verdict.PASSED, ""
    return await reader.absent(f"the count went from {was} to {now}")


async def _region_text(reader: _Reader, region: str, text: str) -> PartResult:
    want = " ".join(text.split())
    regions: list[str] = []
    for frame in await reader.page.readable_frames():
        regions += await reader.page.frames.call(frame, "regionText", region) or []
    if any(want in found for found in regions):
        return Verdict.PASSED, ""
    if regions:
        return await reader.absent(f"the {region} region does not say {want[:80]!r}")
    for frame in await reader.page.readable_frames():
        if want in (await reader.page.frames.call(frame, "visibleText") or ""):
            return Verdict.UNSURE, f"found, but not in a region named {region}"
    return await reader.absent(f"{want[:80]!r} is not on the page")


async def check(page: HydraPage, expect: Expectation, *, since_request: str | None = None) -> CheckResult:
    parts = expect.exact_parts()
    if not parts:
        return CheckResult(Verdict.UNSURE, unsure=("expectation",), detail="no exact part: weak")
    since = page.mark_seq
    if since_request and since_request.startswith("r") and since_request[1:].isdigit():
        since = int(since_request[1:])
    reader = _Reader(page, since)
    results: dict[str, PartResult] = {}
    for part in parts:
        try:
            if part == "url":
                results[part] = await _url(reader, expect.url or "")
            elif part == "element":
                results[part] = await _element(reader, expect.element)  # type: ignore[arg-type]
            elif part == "element_gone":
                results[part] = await _element_gone(reader, expect.element_gone)  # type: ignore[arg-type]
            elif part == "value":
                results[part] = await _value(reader, expect.value, expect.element)  # type: ignore[arg-type]
            elif part == "response":
                results[part] = await _response(reader, expect.response)  # type: ignore[arg-type]
            elif part == "count":
                results[part] = await _count(reader, expect.count)  # type: ignore[arg-type]
            elif part == "region_text":
                results[part] = await _region_text(reader, *expect.region_text)  # type: ignore[misc]
            else:
                results[part] = (Verdict.UNSURE, f"unknown part {part}")
        except PageUnresponsive:
            results[part] = (Verdict.UNSURE, "the page did not answer")
        except PageGone:
            results[part] = (Verdict.UNSURE, "the page changed during the check")
    verdict = Verdict.combine([v for v, _ in results.values()]) if expect.is_exact else Verdict.UNSURE
    return CheckResult(
        verdict=verdict,
        failed=tuple(k for k, (v, _) in results.items() if v is Verdict.FAILED),
        unsure=tuple(k for k, (v, _) in results.items() if v is Verdict.UNSURE),
        detail="; ".join(f"{k}: {d}" for k, (_, d) in results.items() if d))
