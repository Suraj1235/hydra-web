"""A page tool's write (WebMCP): see what it would send, then send exactly that, once.

Why a dry run: a page tool is page code, so nothing states its request. Run on a
page with no write gate, the runtime holds every state-changing request (§16.2),
so the held one is what the tool would send. That request is what the commit
gate is armed with; anything else the tool tries at commit is held.

A tool may write with a GET, so while it runs (dry run and commit) a GET that
names one of its values, or its own verb, is held like any write.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..ports import (BrowserHost, CapturedRequest, Clock, EvidenceStore, ExecutionContext, ExpectedRequest, IdSource,
                     Page, PreparedWrite)
from ..safety import GuardedRequest, field_kind, read_body
from ..safety.gate import is_antiforgery_field, tolerated_param
from ..schema import (ActionSummary, Capability, CheckOutcome, Evidence, FreshnessClass, Observation, SourceRef,
                      TimedValue, Verdict, WebMcpBinding, jsonable, parse_json_path, site_key)
from .errors import WriteRefused
from .quote import Quote, Quoter
from .send import (_RECORD_ID_KEYS, Delivery, Sender, SendResult, _evidence, _nothing_left, body_leaves)

__all__ = ["PageToolQuoter", "PageToolSender"]

_TOOL_TIMEOUT_S = 30.0
_SAFE = frozenset({"GET", "HEAD", "OPTIONS"})
_OFF = frozenset({"", "0", "false", "off", "no", "none"})


def _page_of(capability: Capability, binding: WebMcpBinding) -> str:
    """The page that registered the tool, when it is on the tool's origin."""

    found = capability.provenance.interface or ""
    return found if found.startswith(binding.origin + "/") else binding.origin + "/"


def _arguments(args: Mapping[str, Any]) -> dict[str, Any]:
    if any(a.handle for a in args.values()):
        raise WriteRefused("secrets are not passed to a page tool")
    return {name: jsonable(arg.value) for name, arg in args.items()}


def _written(value: Any) -> set[str]:
    """Each value as a URL would write it."""

    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        return {text for item in value for text in _written(item)}
    if isinstance(value, bool):
        return {"true" if value else "false"}
    if isinstance(value, float) and value.is_integer():
        return {str(int(value)), str(value)}
    return {str(value)} if value not in (None, "") else set()


def _marks(tool: str, arguments: Mapping[str, Any]) -> set[str]:
    """What makes a GET during this write call the write; empty when the values tell nothing (hold every GET)."""

    values = _written(arguments)
    if not any(len(v) >= 3 and v not in ("true", "false") for v in values):
        return set()
    verb = re.match(r"[a-z]*", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", tool).lower())
    return values | {verb[0]} if verb and verb[0] else values


def _query(url: str, given: set[str]) -> tuple[str, dict[str, Any]]:
    """A GET write as it is approved, and its parameters; what the gate lets through unapproved is left out."""

    parts = urlsplit(url)
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if v in given or not tolerated_param(k, v)]
    fields: dict[str, Any] = {}
    for name, value in kept:
        path = f"$.{name}"
        fields[path] = f"{fields[path]}, {value}" if path in fields else value
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), "")), fields


def _to_approved(request: CapturedRequest, expected: Sequence[ExpectedRequest]) -> bool:
    return any(request.method.upper() == e.method and urlsplit(request.url)[:3] == urlsplit(e.url_pattern)[:3]
               for e in expected)


def _row(data: Any, name: str, value: Any) -> Mapping[str, Any] | None:
    """The record in an earlier result whose ``name`` is ``value``."""

    if isinstance(data, Mapping):
        if data.get(name) == value or name.endswith("_id") and data.get("id") == value:
            return data
        children: Any = data.values()
    elif isinstance(data, (list, tuple)):
        children = data
    else:
        return None
    return next((found for child in children if (found := _row(child, name, value)) is not None), None)


async def _call(page: Page, binding: WebMcpBinding, arguments: Mapping[str, Any]) -> tuple[Any, str, list[CapturedRequest]]:
    """``(reply, error, the requests the call made)``."""

    await page.settle()
    if not any(t.name == binding.tool and t.origin == binding.origin and not t.third_party
               for t in await page.webmcp_tools()):
        raise WriteRefused(f"the page no longer offers {binding.tool}")
    before = {r.id for r in await page.captured_requests()}
    reply, error = None, ""
    with page.writing(_marks(binding.tool, arguments)):
        try:
            reply = await page.call_webmcp(binding.tool, arguments, timeout_s=_TOOL_TIMEOUT_S)
        except Exception as failed:  # noqa: BLE001 - the tool's failure is a result
            error = f"{binding.tool} failed: {failed}"[:300]
        await page.settle()
    return reply, error, [r for r in await page.captured_requests() if r.id not in before]


class PageToolQuoter:
    """Quotes a page tool's write by holding its request; every other write goes to ``inner``."""

    def __init__(self, inner: Quoter, browser: BrowserHost, *, evidence: EvidenceStore, clock: Clock,
                 ids: IdSource) -> None:
        self.inner, self.browser, self.evidence, self.clock, self.ids = inner, browser, evidence, clock, ids

    async def reader_for(self, capability: Capability, args: Mapping[str, Any]) -> Any:
        """The read the inner quoter runs, so the host can allow it (``HydraWriter.reads``)."""

        reader_for = getattr(self.inner, "reader_for", None)
        if reader_for is None or isinstance(capability.binding, WebMcpBinding):
            return None
        return await reader_for(capability, args)

    async def quote(self, capability: Capability, args: Mapping[str, Any], context: ExecutionContext) -> Quote:
        binding = capability.binding
        if not isinstance(binding, WebMcpBinding):
            return await self.inner.quote(capability, args, context)
        arguments = _arguments(args)
        page = await self.browser.open_page(identity=capability.identity, site=capability.site)  # holds every write
        try:
            await page.goto(_page_of(capability, binding))
            _, error, requests = await _call(page, binding, arguments)
        finally:
            await page.close()
        held = [r for r in requests if r.held]
        # A write by GET: only held GETs, to the tool's own site (another site's are its trackers).
        writes = [r for r in held if r.method.upper() not in _SAFE] or [
            r for r in held if site_key(r.url) == capability.site]
        if len(writes) != 1:
            why = error or f"it made {len(writes)} state-changing requests"
            raise WriteRefused(f"cannot tell what {binding.tool} would send ({why})"[:500])
        request = writes[0]
        given = _written(arguments)
        url, body = request.url, {}
        if request.method.upper() in _SAFE:
            url, leaves = _query(request.url, given)
        else:
            body = body_leaves(read_body(request.request_headers, request.request_body)) if request.request_body else {}
            # The site's own anti-forgery token is new on every call: the gate lets it through unbound.
            leaves = {path: v for path, v in body.items() if str(v) in given
                      or not is_antiforgery_field(parse_json_path(path), v)}
        bound = {path: v for path, v in leaves.items() if str(v) in given}
        more = {path: v for path, v in leaves.items() if path not in bound}  # sent, but not something the goal gave
        if request.method.upper() in _SAFE:  # the gate checks a body's extra fields; a query's are checked here
            for path, v in more.items():
                if (kind := field_kind(path.removeprefix("$."))) and str(v).lower() not in _OFF:
                    raise WriteRefused(f"{binding.tool} would also send {kind}, which you did not ask for")
        now: datetime = self.clock.now()
        evidence = Evidence(
            id=self.ids.new_id("ev"), node=context.node_id, step=context.step, at=now, read_at=now,
            rung=capability.rung, capability=capability.id,
            action=ActionSummary(verb="read", description="what the page tool would send (held, not sent)"),
            observed=Observation(kind="value", value={"method": request.method, "fields": jsonable(leaves)}),
            source=SourceRef(url=url))
        shown = [TimedValue(name=f"also_sends {path.removeprefix('$.')}", value=jsonable(v),
                            class_=FreshnessClass.WRITE_BOUND, read_at=now, evidence=evidence.id)
                 for path, v in more.items()]
        attributes: dict[str, str] = {}
        for name, arg in args.items():  # an id alone says nothing: show the record the person is choosing
            record = await self.evidence.get_evidence(arg.evidence) if arg.evidence else None
            row = _row(record.observed.value, name, arg.value) if record is not None else None
            if record is None or row is None:
                continue
            for field, value in row.items():
                if field != name and field not in arguments and isinstance(value, (str, int, float)):
                    shown.append(TimedValue(name=f"{name.removesuffix('_id')} {field}", value=value,
                                            class_=FreshnessClass.WRITE_BOUND, read_at=record.at, evidence=record.id))
                    attributes[field] = str(value)
        post = request.method.upper() not in _SAFE  # a GET's values are all in the approved URL
        expected: ExpectedRequest = GuardedRequest(
            method=request.method.upper(), url_pattern=url, body_fields=bound if post else {},
            constants=more if post else {})  # an add-on or consent among constants is refused here
        return Quote(values=tuple(shown), requests=(expected,), attributes=attributes, evidence=(evidence,))


class PageToolSender:
    """Calls the tool once under the armed gate; every other write goes to ``inner``."""

    def __init__(self, inner: Sender, *, clock: Clock, ids: IdSource) -> None:
        self.inner, self.clock, self.ids = inner, clock, ids

    def sign_in_needed(self, capability: Capability) -> str | None:
        check = getattr(self.inner, "sign_in_needed", None)
        return check(capability) if check is not None else None

    def refusal(self, prepared: PreparedWrite) -> str | None:
        if not isinstance(prepared.capability.binding, WebMcpBinding):
            check = getattr(self.inner, "refusal", None)
            return check(prepared) if check is not None else None
        return None if prepared.expected_requests else "cannot tell what this tool would send"

    async def expected(self, prepared: PreparedWrite,
                       context: ExecutionContext) -> tuple[ExpectedRequest, ...] | None:
        if not isinstance(prepared.capability.binding, WebMcpBinding):
            return await self.inner.expected(prepared, context)
        return prepared.expected_requests

    async def send(self, prepared: PreparedWrite, context: ExecutionContext) -> SendResult:
        binding = prepared.capability.binding
        if not isinstance(binding, WebMcpBinding):
            return await self.inner.send(prepared, context)
        page = context.page
        if page is None:
            return SendResult(Delivery.NOT_SENT, "there is no page to call the tool on")
        try:
            arguments = _arguments(prepared.args)
            if not (await page.url()).startswith(binding.origin + "/"):
                await page.goto(_page_of(prepared.capability, binding))
            reply, error, requests = await _call(page, binding, arguments)
        except WriteRefused as refused:
            return SendResult(Delivery.NOT_SENT, refused.reason)
        sent = [r for r in requests if not r.held
                and (r.method.upper() not in _SAFE or _to_approved(r, prepared.expected_requests))]
        if _nothing_left(context, prepared.intent_id):
            return SendResult(Delivery.NOT_SENT, error or "nothing left the page")
        fields = reply if isinstance(reply, Mapping) else {}
        record = next((str(fields[k]) for k in _RECORD_ID_KEYS if fields.get(k) not in (None, "")), None)
        status = sent[-1].status if sent else None
        # Proof in the reply itself: a record, and every value it repeats is the one that was sent.
        echoed = all(str(fields[k]) == str(v) for k, v in arguments.items() if k in fields)
        verdict = Verdict.UNSURE
        if status is not None and 400 <= status < 500 and status not in (408, 409, 425):
            delivery, detail = Delivery.REJECTED, f"the site refused it ({status})"
        elif not error and status is not None and 200 <= status < 300 and record and echoed \
                and not fields.get("error"):
            delivery, detail, verdict = Delivery.ACCEPTED, "the tool answered with the record", Verdict.PASSED
        else:
            delivery, detail = Delivery.UNKNOWN, error or "the reply does not show whether it happened"
        evidence = _evidence(
            prepared, context, evidence_id=self.ids.new_id("ev"), at=self.clock.now(),
            observed=Observation(kind="response", value=jsonable(reply), status=status),
            source=SourceRef(url=await page.url() or None, request_id=sent[-1].id if sent else None),
            check=CheckOutcome(post=verdict))
        return SendResult(delivery, detail, record, dict(fields), verdict, evidence)
