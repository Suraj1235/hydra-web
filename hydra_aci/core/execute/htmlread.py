"""Running a command learned from a site's pages: typed rows from HTML, counted in code (§14.6.3).

Why here and not in the JSON path: the answer is a page, read by the same
extractor that compiled the command. A list is read to its end through the next
links the site itself declares (bounded), then filtered and ordered over typed
values, so a model never counts or sorts a table by reading it. Every row keeps
the evidence of the page it came from.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..ports import FetchResponse, Purpose, VerifyContext
from ..resolve.htmlpage import extract, plural
from ..resolve.pages import PAGE_SPEC
from ..schema import (Capability, FailureClass, HttpBinding, Method, Trust, Validator, Verdict, constants,
                      origin_of)
from .base import Call
from .failures import Signs, classify
from .request import BuildError, BuiltRequest, build_http
from .types import RungResult
from .values import shape
from .verify import echo_contradictions

if TYPE_CHECKING:
    from .remote import ApiRungs

__all__ = ["page_spec", "read_page"]

_SIDES = ("_below", "_above")


def page_spec(capability: Capability) -> Mapping[str, Any] | None:
    """The extraction a learned page command declares; a published contract never has one."""

    if capability.trust is Trust.PUBLISHED or capability.side_effect.is_write:
        return None
    binding, spec = capability.binding, capability.output.schema_.get(PAGE_SPEC)
    if not isinstance(binding, HttpBinding) or binding.method is not Method.GET or not isinstance(spec, Mapping):
        return None
    return spec


_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _words(text: str) -> list[str]:
    return [w.strip(".,;:!?\"'()") for w in text.casefold().split()]


_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")


def _says(text: str, word: str) -> bool:
    """``word`` is in the row; a month's name also matches a date of that month (``2026-11``)."""

    if word in text:
        return True
    return word in _MONTHS and re.search(rf"(?<!\d)(?:19|20)\d\d-{_MONTHS.index(word) + 1:02d}(?!\d)", text) is not None


def _keep(rows: Sequence[Mapping[str, Any]], args: Mapping[str, Any], spec: Mapping[str, Any]) -> list[int]:
    """Indexes of the rows that pass the filters, in the order asked for."""

    entity = str(spec.get("entity", ""))
    kept = list(range(len(rows)))
    for name, wanted in args.items():
        if name == "name_contains":
            words = [w for w in _words(str(wanted)) if w and w not in (entity, plural(entity), "the", "a")]
            dated = bool(words) and all(_YEAR.fullmatch(w) for w in words)
            texts = {i: " ".join(str(v) for v in rows[i].values() if isinstance(v, str)).casefold() for i in kept}
            # A year can only be judged on a row that shows a date: an undated row is not silently left out of a sum.
            kept = [i for i in kept if all(_says(texts[i], w) for w in words)
                    or dated and not _YEAR.search(texts[i])]
        elif name.endswith(_SIDES):
            column, below = name.rsplit("_", 1)[0], name.endswith("_below")
            kept = [i for i in kept if isinstance(value := rows[i].get(column), (int, float))
                    and (value < float(wanted) if below else value > float(wanted))]
    order = args.get("sort")
    if order:
        column, _, way = str(order).rpartition("_")
        descending = way == "desc"
        present = [i for i in kept if isinstance(rows[i].get(column), (int, float))]
        present.sort(key=lambda i: rows[i][column], reverse=descending)
        kept = present + [i for i in kept if i not in present]
    return kept


async def _fetch(rungs: ApiRungs, call: Call, built: BuiltRequest, *, session: bool,
                 result: RungResult) -> FetchResponse | None:
    """One page, or None with the failure written into ``result``."""

    response = await rungs._fetch_read(call, built, session=session, result=result)
    if isinstance(response, RungResult):
        return None
    if not 200 <= response.status < 300:
        rungs.status_failure(call, response, None, result)
        return None
    _, _, _, problem, wall = rungs.interpret(built.request.url, response)
    if wall is not None or problem is not None:
        result.failure = classify(Signs(wall=wall, status=response.status, wrong_page=wall is None))
        result.detail = f"the answer is not the page asked for: {problem}"
        result.drift = wall is None
        return None
    return response


async def read_page(rungs: ApiRungs, call: Call, binding: HttpBinding, spec: Mapping[str, Any],
                    values: dict[str, Any], options: dict[str, Any], *, session: bool, handle: str | None,
                    result: RungResult) -> RungResult:
    """The command's rows (all pages, unless one was asked for) or its one record."""

    services, capability = rungs.s, call.capability
    params = capability.params
    built = rungs._credentialed(build_http(binding, params, values, purpose=Purpose.READ, **options), handle)
    response = await _fetch(rungs, call, built, session=session, result=result)
    if response is None:
        return await rungs._failed(call, result, built, "read")

    client = {p.name: values[p.name] for p in params
              if not p.maps_to and p.name not in binding.placeholders() and values.get(p.name) is not None}
    from .remote import result_expected

    started, origin = services.clock.monotonic(), origin_of(response.url)
    seen = {built.request.url, response.url}
    rows: list[Mapping[str, Any]] = []
    pages = 0
    stop = ""
    while True:
        data = extract(response.text(), response.url, dict(spec))
        following = data.pop("next", None)
        if spec.get("kind") == "detail" and "name" not in data:
            result.failure, result.drift = FailureClass.UNKNOWN, True
            result.detail = "the page no longer holds the record this command reads"
            return await rungs._failed(call, result, built, "read", response=response)
        check = await services.verifier.check(result_expected(call), VerifyContext(response=response))
        result.verdict = check.verdict
        if check.verdict is Verdict.FAILED:
            result.detail = check.detail or "the success condition did not hold"
            return await rungs._failed(call, result, built, "read", response=response)
        if pages:  # keyed values and other scalars belong to the first page
            data = {"items": data.get("items", [])}
        shaped = shape(data, capability.output, items_path="$.items" if spec.get("kind") == "list" else None)
        headers = {k.lower(): v for k, v in response.headers.items()}
        validator = None
        if headers.get("etag") or headers.get("last-modified"):
            validator = Validator(etag=headers.get("etag"), last_modified=headers.get("last-modified"))
        await rungs._record(call, built, response, shaped, check, services.clock.now(), validator, result,
                            verb="call", first_row=len(rows))
        rows += data.get("items", [])
        pages += 1
        if not following or values.get("page") is not None:
            break
        if pages >= constants.PAGINATION_DEFAULT_PAGES:
            stop = f"stopped at the {pages}-page limit"
        elif services.clock.monotonic() - started >= constants.PAGINATION_MAX_S or call.remaining(services.clock) <= 0:
            stop = "stopped at the time limit"
        elif origin_of(following) != origin or following in seen:
            stop = "the next link leaves the site or repeats a page"
        elif (robots := getattr(services.egress, "robots", None)) and not await robots.allowed(following):
            stop = "robots rules disallow the next page"
        if stop:
            break
        seen.add(following)
        try:
            built = rungs._credentialed(replace(built, request=replace(built.request, url=following),
                                                record_url=following), handle)
        except (BuildError, ValueError) as error:
            stop = f"the next page could not be built: {error}"
            break
        page_result = RungResult(Verdict.FAILED, rung=result.rung, label=result.label)
        fetched = await _fetch(rungs, call, built, session=session, result=page_result)
        if fetched is None:
            stop = f"a page failed: {page_result.detail}"
            result.wall = result.wall or page_result.wall
            break
        response = fetched
    if stop:
        result.partial = f"{len(rows)} rows from {pages} pages; {stop}"
    elif pages > 1:
        result.notes.append(f"complete: {len(rows)} rows from {pages} pages")

    if spec.get("kind") == "list":
        asked = {name: arg for name, arg in call.args.items() if name not in client}
        contradictions = echo_contradictions(rows, params, asked)
        if contradictions:
            result.verdict = Verdict.UNSURE
            result.detail = f"the site may have ignored a filter: {'; '.join(contradictions)}"
        if client:
            result.rows[:] = [result.rows[i] for i in _keep(rows, client, spec) if i < len(result.rows)]
    return result
