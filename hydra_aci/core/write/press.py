"""A button's write (§14.7): press to the request it would send, show it, then press again and send once.

Why through the page: the request is the site's own and the page is what sends it, with its cookies and
tokens. Prepare presses on a page with no write gate, so the request is held and read. The commit presses
the same way on the task's page, with the gate armed for exactly that request: a changed page can cost
the write, never send a different one.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from ..learn.buttons import expected_of, relearned, shown_as
from ..page.press import Pressed, Pressing, press_through
from ..ports import (BoundArg, BrowserHost, CapturedRequest, Clock, CommandStore, EvidenceStore, ExecutionContext,
                     ExpectedRequest, IdSource, Page, PreparedWrite, RateLimiter)
from ..safety import GuardedRequest, field_kind
from ..schema import (ActionSummary, Capability, CheckOutcome, ElementRef, Evidence, FreshnessClass, HumanStep,
                      Observation, PageBinding, ParamRef, SourcePolicy, SourceRef, TimedValue, Verb, Verdict,
                      jsonable)
from .errors import WriteRefused
from .intents import digest
from .pagetool import _row
from .quote import Quote, Quoter
from .send import _AMBIGUOUS_STATUSES, _RECORD_ID_KEYS, Delivery, Sender, SendResult, _evidence, _nothing_left

__all__ = ["PressQuoter", "PressSender"]

logger = logging.getLogger("hydra_aci.core.write")

_REPLY_S = 10.0  # how long the commit's answer is waited for
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _arguments(args: Mapping[str, BoundArg]) -> dict[str, Any]:
    if any(a.handle for a in args.values()):
        raise WriteRefused("secrets are not typed into a page's buttons")
    return {name: jsonable(arg.value) for name, arg in args.items() if arg.value is not None}


def _key(capability: Capability, args: Mapping[str, BoundArg]) -> str:
    return digest([capability.id, {n: jsonable(a.value) for n, a in args.items()}])


def _start(capability: Capability) -> str:
    page = capability.provenance.interface
    if not page:
        raise WriteRefused(f"{capability.name} names no page to press on")
    return page


def _labels(capability: Capability) -> tuple[str, ...]:
    """The names of the controls that worked before, on any layout."""

    return tuple(dict.fromkeys(
        step.target.name for entry in capability.layouts if isinstance(entry.binding, PageBinding)
        for step in entry.binding.steps if step.verb is Verb.CLICK and step.target and step.target.name))


class PressQuoter:
    """Quotes a button's write by pressing to its held request; every other write goes to ``inner``."""

    def __init__(self, inner: Quoter, browser: BrowserHost, *, evidence: EvidenceStore, clock: Clock,
                 ids: IdSource, limiter: RateLimiter | None = None) -> None:
        self.inner, self.browser, self.evidence, self.clock, self.ids = inner, browser, evidence, clock, ids
        self.limiter = limiter
        self.found: dict[str, Pressed] = {}  # command and arguments -> the latest path, which is what is pressed

    async def reader_for(self, capability: Capability, args: Mapping[str, BoundArg]) -> Any:
        """The read the inner quoter runs, so the host can allow it (``HydraWriter.reads``)."""

        reader_for = getattr(self.inner, "reader_for", None)
        if reader_for is None or capability.is_pressed:
            return None
        return await reader_for(capability, args)

    async def quote(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext) -> Quote:
        if not capability.is_pressed:
            return await self.inner.quote(capability, args, context)
        arguments = _arguments(args)
        row, source = await self._record_of(capability, args)
        found = await self._press(capability, arguments, row)
        expected = expected_of(capability, arguments, found.request)
        assert expected is not None  # the press ended on it
        self.found[_key(capability, args)] = found
        now = self.clock.now()
        evidence_id = self.ids.new_id("ev")
        sends = {**expected.body_fields, **expected.constants}
        shown: list[tuple[str, Any]] = [("sends", {p.removeprefix("$."): jsonable(v) for p, v in sends.items()})]
        if found.record_text:
            shown.append(("on the page", found.record_text))
        if found.asked:
            shown.append(("the page asks", found.asked))
        evidence = Evidence(
            id=evidence_id, node=context.node_id, step=context.step, at=now, read_at=now, rung=capability.rung,
            capability=capability.id,
            action=ActionSummary(verb="read", description="what pressing the page's button would send (held)"),
            observed=Observation(kind="value", value={
                **{name: value for name, value in shown}, "method": expected.method,
                "pressed": [s.target.name for s in found.steps if s.target is not None and s.target.name]}),
            source=SourceRef(url=expected.url_pattern))
        values = [TimedValue(name=name, value=value, class_=FreshnessClass.WRITE_BOUND, read_at=now,
                             evidence=evidence_id) for name, value in shown]
        attributes: dict[str, str] = {}
        noun = capability.namespace or "record"
        if source is not None:  # an id alone says nothing: show the record the person is choosing
            for field, value in row.items():
                if field != "id" and isinstance(value, (str, int, float)) and not isinstance(value, bool):
                    values.append(TimedValue(name=f"{noun} {field}", value=value, class_=FreshnessClass.WRITE_BOUND,
                                             read_at=source.at, evidence=source.id))
                    attributes[field] = str(value)
        return Quote(values=tuple(values), requests=(expected,), attributes=attributes, evidence=(evidence,))

    async def _record_of(self, capability: Capability,
                         args: Mapping[str, BoundArg]) -> tuple[Mapping[str, Any], Evidence | None]:
        """The row an earlier read listed for the record the write names."""

        for param in capability.params:
            arg = args.get(param.name)
            if param.source_policy is not SourcePolicy.PAGE_OPTION or arg is None or not arg.evidence:
                continue
            record = await self.evidence.get_evidence(arg.evidence)
            row = _row(record.observed.value, param.name, jsonable(arg.value)) if record is not None else None
            if record is not None and row is not None:
                return row, record
        return {}, None

    async def _press(self, capability: Capability, arguments: Mapping[str, Any],
                     row: Mapping[str, Any]) -> Pressed:
        fields = {p.name: (ref.descriptor, str(arguments[p.name])) for p in capability.params
                  for ref in p.maps_to if isinstance(ref, ElementRef) and p.name in arguments}
        record = {name: forms for name, value in row.items() if (forms := shown_as(value))}
        dates = tuple(form for name, value in row.items() if "date" in name.lower() for form in shown_as(value))
        goal = Pressing(wanted=lambda request: expected_of(capability, arguments, request) is not None,
                        record=record, dates=dates, verbs=(capability.name.split("_")[0],), values=fields,
                        labels=_labels(capability))
        if self.limiter is not None:
            await self.limiter.acquire(capability.site, capability.identity, page_load=True)
        page = await self.browser.open_page(identity=capability.identity, site=capability.site)  # holds every write
        try:
            found = await press_through(page, _start(capability), goal)
        finally:
            await page.close()
        if found is None:
            raise WriteRefused(f"no button on the page sends {capability.name} for what was asked; nothing was sent")
        return found


class PressSender:
    """Presses the found path once under the armed gate; every other write goes to ``inner``."""

    def __init__(self, inner: Sender, quoter: PressQuoter, *, clock: Clock, ids: IdSource,
                 commands: CommandStore) -> None:
        self.inner, self.quoter, self.clock, self.ids, self.commands = inner, quoter, clock, ids, commands
        self._used: dict[str, Pressed] = {}  # intent -> the path that was accepted

    def sign_in_needed(self, capability: Capability) -> str | None:
        check = getattr(self.inner, "sign_in_needed", None)
        return check(capability) if check is not None else None

    def refusal(self, prepared: PreparedWrite) -> str | None:
        if not prepared.capability.is_pressed:
            check = getattr(self.inner, "refusal", None)
            return check(prepared) if check is not None else None
        found = self.quoter.found.get(_key(prepared.capability, prepared.args))
        if found is None:
            return "the page was not pressed through"
        expected = expected_of(prepared.capability, _arguments(prepared.args), found.request)
        for path, value in (expected.constants.items() if expected is not None else ()):
            if value not in (False, None, "", 0) and (kind := field_kind(path.rsplit(".", 1)[-1])):
                return f"the button also sends {kind} you did not ask for"
        return None if expected is not None else "the page would send something else now"

    async def expected(self, prepared: PreparedWrite,
                       context: ExecutionContext) -> tuple[ExpectedRequest, ...] | None:
        if not prepared.capability.is_pressed:
            return await self.inner.expected(prepared, context)
        if why := self.refusal(prepared):
            raise WriteRefused(why)
        found = self.quoter.found[_key(prepared.capability, prepared.args)]
        request = expected_of(prepared.capability, _arguments(prepared.args), found.request)
        assert isinstance(request, GuardedRequest)
        return (request,)

    async def send(self, prepared: PreparedWrite, context: ExecutionContext) -> SendResult:
        capability = prepared.capability
        if not capability.is_pressed:
            return await self.inner.send(prepared, context)
        found = self.quoter.found.get(_key(capability, prepared.args))
        page = context.page
        if page is None or found is None:
            return SendResult(Delivery.NOT_SENT, "there is no page to press on")
        arguments = _arguments(prepared.args)
        await page.goto(_start(capability))
        await page.settle()
        before = {r.id for r in await page.captured_requests()}
        for step in found.steps:
            if self._left(context, prepared.intent_id):
                break  # an earlier press sent it: nothing further is pressed
            if not await self._press(page, step, arguments):
                if not self._left(context, prepared.intent_id):
                    name = step.target.name if step.target else step.verb.value
                    return SendResult(Delivery.NOT_SENT, f"the page changed: {name!r} could not be pressed")
                break
        reply = await self._reply(page, capability, arguments, before)
        if _nothing_left(context, prepared.intent_id):
            return SendResult(Delivery.NOT_SENT, "nothing left the page")
        return await self._judge(prepared, context, found, page, reply, arguments)

    @staticmethod
    def _left(context: ExecutionContext, intent_id: str) -> bool:
        sent = getattr(context.gate, "sent", None)
        return bool(sent is not None and sent(intent_id))

    async def _press(self, page: Page, step: HumanStep, arguments: Mapping[str, Any]) -> bool:
        if step.target is None:
            return False
        handle = (await page.resolve(step.target, write=True)).handle
        if handle is None:
            return False
        value = arguments.get(step.value.name) if isinstance(step.value, ParamRef) else None
        if step.verb is Verb.CLICK and hasattr(page, "allow_dialog"):
            page.allow_dialog = True  # the person approved exactly this send
        report = await page.act(step, handle, value=None if value is None else str(value))
        await page.settle()
        return report.performed

    async def _reply(self, page: Page, capability: Capability, arguments: Mapping[str, Any],
                     before: set[str]) -> CapturedRequest | None:
        """The answer to the commit request, waited for briefly."""

        deadline = self.clock.monotonic() + _REPLY_S
        while True:
            sent = [r for r in await page.captured_requests() if r.id not in before and not r.held
                    and r.method.upper() in _WRITE_METHODS and expected_of(capability, arguments, r) is not None]
            if sent and sent[-1].response_body is not None or self.clock.monotonic() >= deadline:
                return sent[-1] if sent else None
            await self.clock.sleep(0.2)

    async def _judge(self, prepared: PreparedWrite, context: ExecutionContext, found: Pressed, page: Page,
                     reply: CapturedRequest | None, arguments: Mapping[str, Any]) -> SendResult:
        status = reply.status if reply is not None else None
        try:
            data: Any = json.loads(reply.response_body or b"") if reply is not None else None
        except ValueError:
            data = None
        fields = data if isinstance(data, Mapping) else {}
        record = next((str(fields[k]) for k in _RECORD_ID_KEYS if fields.get(k) not in (None, "")), None)
        echoed = all(str(fields[k]) == str(v) for k, v in arguments.items() if k in fields)
        verdict = Verdict.UNSURE
        if status is not None and 400 <= status < 500 and status not in _AMBIGUOUS_STATUSES:
            delivery, detail = Delivery.REJECTED, f"the site refused it ({status})"
        elif status is not None and 200 <= status < 300 and record and echoed and not fields.get("error"):
            delivery, detail, verdict = Delivery.ACCEPTED, "the site answered with the record", Verdict.PASSED
            self._used[prepared.intent_id] = found
        else:
            delivery, detail = Delivery.UNKNOWN, "the reply does not show whether it happened"
        properties = prepared.capability.output.schema_.get("properties") or {}
        named = next((n for n in properties if n != "status"), "reference")
        values = {k: v for k, v in fields.items() if isinstance(v, (str, int, float))}
        if record is not None:
            values[named] = record
        evidence = _evidence(
            prepared, context, evidence_id=self.ids.new_id("ev"), at=self.clock.now(),
            observed=Observation(kind="response", value=jsonable(data), status=status),
            source=SourceRef(url=await page.url() or None, request_id=reply.id if reply is not None else None),
            check=CheckOutcome(post=verdict))
        return SendResult(delivery, detail, record, values, verdict, evidence)

    async def confirmed(self, prepared: PreparedWrite) -> None:
        """Keep the path that worked where this layout held none, or held another (§15.4.4)."""

        found = self._used.pop(prepared.intent_id, None)
        if found is None:
            return
        try:
            stored = await self.commands.get_capability(prepared.capability.id)
            updated = relearned(stored, found, at=self.clock.now()) if stored is not None else None
            if updated is not None:
                await self.commands.put_capability(updated)
                logger.info("%s: %s", updated.name, updated.provenance.history[-1].reason)
        except Exception:  # noqa: BLE001 - learning must never undo a confirmed write
            logger.warning("the path of %s was not kept", prepared.capability.name, exc_info=True)
