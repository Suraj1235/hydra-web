"""Verdicts (§14.5, §13.5.11): passed, failed or unsure, and never rounded up.

Why each rule: a postcondition that already held before the act proves nothing
about it; a server that answered 4xx or an error body refused, whatever the page
shows; a part that cannot be read is unsure; a weak expectation is always
unsure. No model and no similarity score ever passes a step here.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from ..ports import CapturedRequest, CheckResult, FetchResponse, Observation, Page, Snapshot, VerifyContext
from ..schema import (ElementDescriptor, Expectation, Param, PredicateOp, ValuePredicate, Verdict, canonical_json,
                      canonical_name, constants, json_path_values, jsonable, normalize_label, site_key, url_matches)

__all__ = ["HydraVerifier", "echo_contradictions", "holds", "parse_body", "resolve_expectation", "same"]

_SAFE = frozenset({"GET", "HEAD", "OPTIONS"})
_CHANGE_PARTS = frozenset({"url", "element", "element_gone", "region_text"})
_TELEMETRY = re.compile(r"analytics|/collect\b|beacon|telemetry|/track|/metrics|/log(s|ging)?\b|sentry", re.I)
_NUMBER = re.compile(r"^[-+]?\d+(\.\d+)?$")
_GROUPED = re.compile(r"^[-+]?\d{1,3}(,\d{3})+(\.\d+)?$")
_CODE = re.compile(r"^[A-Z0-9]{2,8}$")
# Parameters whose results need not repeat them: free text, bounds, paging and presentation.
_NO_ECHO = frozenset("q query search keyword keywords term text filter sort order limit offset page per_page cursor "
                     "lang locale language currency before after since until".split())


def _norm(text: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text)).casefold().split())


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if _NUMBER.match(text):
            return float(text)
        if _GROUPED.match(text):
            return float(text.replace(",", ""))
    return None


def same(actual: Any, expected: Any) -> bool:
    """Equal up to case, spacing and number spelling; identifiers like ``00123`` stay distinct."""

    if isinstance(expected, bool):
        return actual is expected or isinstance(actual, str) and actual.strip().lower() == str(expected).lower()
    if isinstance(expected, (int, float)):
        found = _number(actual)
        return found is not None and found == float(expected)
    if expected is None:
        return actual is None or actual == ""
    if isinstance(expected, str):
        if isinstance(actual, str):
            return _norm(actual) == _norm(expected)
        number = _number(expected)
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and number == float(actual)
    return canonical_json(jsonable(actual)) == canonical_json(jsonable(expected))


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value in ([], {}, ())


def holds(predicate: ValuePredicate, actual: Any) -> bool | None:
    """True or False; None when it cannot be decided (an unresolved reference, a bad pattern)."""

    op = predicate.op
    if op is PredicateOp.EMPTY:
        return _empty(actual)
    if op is PredicateOp.NOT_EMPTY:
        return not _empty(actual)
    expected = predicate.expected
    if expected is None:
        return None
    if op is PredicateOp.EQUALS:
        return same(actual, expected)
    if op is PredicateOp.CONTAINS:
        if isinstance(actual, (list, tuple)):
            return any(same(item, expected) for item in actual)
        if isinstance(actual, Mapping):
            return None
        return _norm(expected) in _norm(actual)
    if op is PredicateOp.MATCHES:
        pattern = str(expected)
        if len(pattern) > constants.REGEX_PATTERN_MAX_CHARS:
            return None
        try:
            return re.search(pattern, str(actual)[:10_000]) is not None
        except re.error:
            return None
    if op is PredicateOp.ONE_OF:
        options = expected if isinstance(expected, (list, tuple)) else [expected]
        return any(same(actual, option) for option in options)
    return None


def _resolved(predicate: ValuePredicate, args: Mapping[str, Any], inputs: Mapping[str, Any]) -> ValuePredicate:
    ref = predicate.ref
    if ref is None:
        return predicate
    if ref.type == "secret":
        return ValuePredicate(op=PredicateOp.NOT_EMPTY, field=predicate.field)
    name = ref.key if ref.type == "goal" else ref.name
    bound = args.get(name)
    if bound is not None:
        if bound.handle is not None or bound.value is None:
            return ValuePredicate(op=PredicateOp.NOT_EMPTY, field=predicate.field)
        value: Any = bound.value
    elif name in inputs:
        value = inputs[name]
    else:
        return predicate  # stays unresolved: unsure, never passed
    if ref.type == "var" and ref.path:
        for key in ref.path:
            try:
                value = value[key]
            except (KeyError, IndexError, TypeError):
                return predicate
    return ValuePredicate(op=predicate.op, expected=jsonable(value), field=predicate.field)


def resolve_expectation(expect: Expectation, args: Mapping[str, Any],
                        inputs: Mapping[str, Any] | None = None) -> Expectation:
    """``expect`` with parameter references replaced by the bound values (secrets: "filled" only)."""

    inputs = inputs or {}
    changes: dict[str, Any] = {}
    if expect.value is not None and expect.value.ref is not None:
        changes["value"] = _resolved(expect.value, args, inputs)
    shape = expect.response
    if shape is not None and shape.predicate is not None and shape.predicate.ref is not None:
        changes["response"] = shape.evolve(predicate=_resolved(shape.predicate, args, inputs))
    return expect.evolve(**changes) if changes else expect


def parse_body(response: FetchResponse) -> Any:
    """The JSON body, or None when it is not JSON (or was cut)."""

    if response.truncated:
        return None
    head = response.body.lstrip()[:1]
    kind = next((v for k, v in response.headers.items() if k.lower() == "content-type"), "")
    if head not in (b"{", b"[") and "json" not in kind.lower():
        return None
    try:
        return json.loads(response.body)
    except ValueError:
        return None


def _error_report(data: Any) -> str | None:
    from ..resolve.read import error_body

    if isinstance(data, Mapping) and data.get("errors") and "data" in data and data.get("data") is None:
        return "errors and no data"
    return error_body(data)


def _on_response(part: str, expect: Expectation, response: FetchResponse) -> tuple[Verdict, str]:
    if part == "url":
        ok = url_matches(expect.url or "", response.url)
        return (Verdict.PASSED, "") if ok else (Verdict.FAILED, f"url is {response.url}")
    shape = expect.response
    assert shape is not None
    if shape.request is not None and not url_matches(shape.request, response.url):
        return Verdict.UNSURE, "the response came from another address"
    if not shape.status_ok(response.status):
        return Verdict.FAILED, f"the server answered {response.status}"
    data = parse_body(response)
    reason = _error_report(data)
    if reason:
        return Verdict.FAILED, f"the server answered {response.status} with an error: {reason}"
    if shape.path is None:
        return Verdict.PASSED, ""
    if data is None:
        return Verdict.UNSURE, "the response is not JSON" if not response.truncated else "the response was cut"
    values = json_path_values(data, shape.path)
    if not values:
        if "[*]" in shape.path:
            container = json_path_values(data, shape.path.split("[*]", 1)[0])
            if container == [[]]:
                return Verdict.PASSED, "no items to check"
        return Verdict.FAILED, f"the response has no {shape.path}"
    if shape.predicate is None:
        return Verdict.PASSED, ""
    results = [holds(shape.predicate, v) for v in values]
    if any(r is True for r in results):
        return Verdict.PASSED, ""
    if any(r is None for r in results):
        return Verdict.UNSURE, "the expected value is not resolved"
    return Verdict.FAILED, f"{shape.path} is {str(values[0])[:200]!r}"


def _same_element(wanted: ElementDescriptor, seen: ElementDescriptor) -> bool:
    return (wanted.role == seen.role and (wanted.name is None or _norm(wanted.name) == _norm(seen.name or ""))
            and (wanted.row_key is None or wanted.row_key == seen.row_key))


def _on_observation(part: str, expect: Expectation, observation: Observation) -> tuple[Verdict, str]:
    if part == "value" and expect.value is not None and observation.kind == "value":
        result = holds(expect.value, observation.value)
        if result is None:
            return Verdict.UNSURE, "the expected value is not resolved"
        return (Verdict.PASSED, "") if result else (Verdict.FAILED, f"the value is {str(observation.value)[:200]!r}")
    if part == "url" and observation.kind == "page" and isinstance(observation.value, str):
        ok = url_matches(expect.url or "", observation.value)
        return (Verdict.PASSED, "") if ok else (Verdict.FAILED, f"url is {observation.value}")
    if part == "element" and expect.element is not None and observation.element is not None:
        if _same_element(expect.element, observation.element):
            return Verdict.PASSED, ""
    if part == "element_gone" and expect.element_gone is not None and observation.element is not None:
        if _same_element(expect.element_gone, observation.element):
            return Verdict.FAILED, "the element is still there"
    if part == "response" and expect.response is not None and observation.status is not None:
        shape = expect.response
        if not shape.status_ok(observation.status):
            return Verdict.FAILED, f"the server answered {observation.status}"
        if shape.path is None:
            return Verdict.PASSED, ""
    if part == "region_text" and expect.region_text is not None and observation.text:
        if _norm(expect.region_text[1]) in _norm(observation.text):
            return Verdict.PASSED, ""
    return Verdict.UNSURE, f"the observation cannot decide {part}"


def _same_site(url: str, page_url: str) -> bool:
    try:
        return site_key(url) == site_key(page_url)
    except ValueError:
        return False


def stated_errors(requests: Sequence[CapturedRequest], page_url: str) -> str | None:
    """A server's refusal among the requests an act sent to its own site, or None."""

    for request in requests:
        if request.resource_type not in ("document", "xhr", "fetch") or not _same_site(request.url, page_url):
            continue
        method = request.method.upper()
        path = urlsplit(request.url).path
        if _TELEMETRY.search(path):
            continue
        if request.status is not None and request.status >= 400 and (method not in _SAFE or
                                                                    request.resource_type == "document"):
            return f"the server answered {request.status} to {method} {path[:200]}"
        if method not in _SAFE and request.response_body and request.status is not None and request.status < 300:
            try:
                data = json.loads(request.response_body)
            except ValueError:
                continue
            reason = _error_report(data)
            if reason:
                return f"{method} {path[:200]} answered with an error: {reason}"
    return None


def held_before(expect: Expectation, before: Snapshot) -> bool:
    """Whether every part that shows a change already held before the act."""

    parts = set(expect.exact_parts())
    if not parts or not parts <= _CHANGE_PARTS:
        return False
    for part in parts:
        if part == "url" and not url_matches(expect.url or "", before.url):
            return False
        if part == "element" and expect.element is not None and not any(
                _same_element(expect.element, c.descriptor) for c in before.elements):
            return False
        if part == "element_gone" and expect.element_gone is not None and any(
                _same_element(expect.element_gone, c.descriptor) for c in before.elements):
            return False
        if part == "region_text" and expect.region_text is not None and \
                _norm(expect.region_text[1]) not in _norm(before.text):
            return False
    return True


async def _on_page(page: Page, expect: Expectation, parts: Sequence[str]) -> dict[str, tuple[Verdict, str]]:
    handled = [p for p in expect.exact_parts() if p not in parts]
    sub = expect.evolve(**{p: None for p in handled}) if handled else expect
    result = await page.check(sub)
    named = bool(result.failed or result.unsure)  # then the parts not named held
    said = dict(piece.split(": ", 1) for piece in result.detail.split("; ") if ": " in piece)
    out: dict[str, tuple[Verdict, str]] = {}
    for part in parts:
        if part in result.failed:
            out[part] = (Verdict.FAILED, said.get(part, result.detail))
        elif part in result.unsure:
            out[part] = (Verdict.UNSURE, said.get(part, result.detail))
        elif named:
            out[part] = (Verdict.PASSED, "")
        else:
            out[part] = (result.verdict, result.detail if result.verdict is not Verdict.PASSED else "")
    return out


class HydraVerifier:
    """:class:`hydra_aci.core.ports.Verifier` over a page, a response or an observation."""

    async def check(self, expect: Expectation, context: VerifyContext) -> CheckResult:
        parts = expect.exact_parts()
        if not parts or not expect.is_exact:
            return CheckResult(Verdict.UNSURE, unsure=("expectation",), detail="no exact success condition: weak")
        results: dict[str, tuple[Verdict, str]] = {}
        page_parts: list[str] = []
        for part in parts:
            if context.response is not None and part in ("response", "url"):
                results[part] = _on_response(part, expect, context.response)
            elif context.page is not None:
                page_parts.append(part)
            elif context.observation is not None:
                results[part] = _on_observation(part, expect, context.observation)
            else:
                results[part] = (Verdict.UNSURE, f"nothing to read {part} from")
        if page_parts and context.page is not None:
            results.update(await _on_page(context.page, expect, page_parts))
        if context.page is not None and context.requests:
            error = stated_errors(context.requests, await context.page.url())
            if error:
                results["server"] = (Verdict.FAILED, error)
        verdict = Verdict.combine([v for v, _ in results.values()])
        detail = "; ".join(f"{k}: {d}" for k, (_, d) in results.items() if d)
        if verdict is Verdict.PASSED and context.before is not None and held_before(expect, context.before):
            verdict, detail = Verdict.UNSURE, "already true before the act, so it proves nothing"
        return CheckResult(
            verdict=verdict,
            failed=tuple(k for k, (v, _) in results.items() if v is Verdict.FAILED),
            unsure=tuple(k for k, (v, _) in results.items() if v is Verdict.UNSURE),
            detail=detail)


def _compatible(want: Any, got: Any) -> bool:
    from .tables import parse_date

    if isinstance(got, (list, tuple)):
        return any(_compatible(want, item) for item in got)
    if same(got, want):
        return True
    if isinstance(want, str) and isinstance(got, str):
        a, b = _norm(want), _norm(got)
        if len(a) >= 2 and len(b) >= 2 and (a in b or b in a):
            return True
        wanted, found = parse_date(want), parse_date(got[:10])
        return wanted is not None and wanted == found
    return False


def _strict(want: Any, got: Any) -> bool:
    """Values of one comparable kind: a mismatch is a mismatch, not another spelling."""

    from .tables import parse_date

    if isinstance(want, (bool, int, float)):
        return _number(got) is not None or isinstance(got, bool)
    if isinstance(want, str) and isinstance(got, str):
        return bool(_CODE.match(want) and _CODE.match(got)) or (
            parse_date(want) is not None and parse_date(got[:10]) is not None)
    return False


def echo_contradictions(rows: Sequence[Mapping[str, Any]], params: Sequence[Param],
                        args: Mapping[str, Any]) -> list[str]:
    """Results that do not match what was asked: the server may have ignored a filter.

    Why: sites often drop an unknown or malformed filter and answer 200 with a
    plausible superset (arXiv 2609.00035), which no status code reveals.
    """

    if not rows:
        return []
    fields = list(dict.fromkeys(k for row in rows for k in row))
    out = []
    for param in params:
        bound = args.get(param.name)
        if bound is None or bound.handle is not None or not isinstance(bound.value, (str, int, float, bool)):
            continue
        label = normalize_label(param.name)
        if label in _NO_ECHO or label.startswith(("min_", "max_")) or label.endswith(("_min", "_max", "_from", "_to")):
            continue
        canonical = canonical_name(param.name)
        wire = {m.key.lower() for m in param.maps_to if hasattr(m, "key")}
        for name in fields:
            leaf = name.rsplit(".", 1)[-1]
            if not (normalize_label(leaf) == label or leaf.lower() in wire
                    or canonical is not None and canonical_name(leaf) == canonical):
                continue
            values = [row[name] for row in rows if isinstance(row.get(name), (str, int, float, bool, list))]
            wrong = [v for v in values if not _compatible(bound.value, v)]
            if wrong and (len(wrong) < len(values) or len({_norm(v) for v in wrong}) > 1
                          or _strict(bound.value, wrong[0])):
                out.append(f"asked {param.name}={str(bound.value)[:80]!r}, but {len(wrong)} of {len(values)} "
                           f"results show {name}={str(wrong[0])[:80]!r}")
            break
    return out
