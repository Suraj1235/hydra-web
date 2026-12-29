"""The page rungs: page tools (WebMCP), components (L2) and the human face (L1).

Why one step routine: every act runs settle, check, act, verify, record
(§14.1-14.5). Nothing acts on an unsettled page; an overlay is closed only with
its own close control or the most private choice, twice at most; a control that
now says something stricter is a different command; a write is ledgered before
the click and never clicked again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import unicodedata
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit


from ..ports import (ActReport, BoundArg, CapturedRequest, EventType, ExpectedRequest, FetchResponse, Page,
                     RequestGate, Snapshot, VerifyContext)
from ..schema import (Capability, CheckOutcome, ComponentBinding, ComponentOp, ElementDescriptor, EffectState,
                      Encoding, Expectation, FailureClass, HumanStep, McpArg, Observation, OutputSchema, PageBinding,
                      PageState, SideEffect, SourceRef, Verb, Verdict, WallKind, WebMcpBinding, constants,
                      json_path_values, jsonable, normalize_label, origin_of, schema_errors, site_key)
from ..safety import field_kind
from .base import (Call, Commit, Services, StepCall, body_leaves, check_act, record_shaped, refusal, release,
                   step_args)
from .evidence import action_summary, clip, fit_json
from .failures import FieldError, Signs, classify, is_covered, is_stale, stated_format
from .lessons import message_pattern
from .remote import Infeasible, already_committed, result_expected, wall_record
from .request import BuildError, wire
from .types import RungResult
from .values import shape, stamp
from .verify import resolve_expectation, stated_errors

__all__ = ["PageRungs", "close_overlay", "form_request"]

logger = logging.getLogger("hydra_aci.core.execute")

_CLOSE = frozenset("close|\u00d7|x|\u2715|\u2716|dismiss|no thanks|no, thanks|not now|maybe later|later|skip|"
                   "close dialog|close modal|close banner|close popup".split("|"))
_PRIVATE = frozenset("reject all|reject|decline all|decline|refuse all|refuse|deny all|deny|only necessary|"
                     "necessary only|necessary cookies only|use necessary cookies only|essential only|only essential|"
                     "continue without accepting".split("|"))
_KEEP_SESSION = frozenset("stay signed in|keep me signed in|stay logged in|keep me logged in|continue session|"
                          "keep session|extend session|i'm still here|i am still here".split("|"))
_SELF_CHECKING = frozenset({Verb.OPEN, Verb.TYPE, Verb.CHOOSE, Verb.UPLOAD, Verb.READ, Verb.FIND, Verb.WAIT,
                            Verb.BACK, Verb.SCROLL})
_TARGET_VERBS = frozenset({Verb.CLICK, Verb.TYPE, Verb.CHOOSE, Verb.UPLOAD, Verb.HOVER})
# Picking in a field fills a form; only a write word there says otherwise (a "Delete" checkbox).
_FIELD_ROLES = frozenset({"radio", "checkbox", "option", "textbox", "searchbox", "combobox", "spinbutton", "slider",
                          "listbox", "gridcell", "tab"})
_UNSETTLED = frozenset({PageState.LOADING, PageState.ANIMATING, PageState.CHANGING})
_RANGE_START = frozenset({"start", "from", "check_in", "checkin", "depart", "departure", "date_from", "start_date"})
_RANGE_END = frozenset({"end", "to", "check_out", "checkout", "return", "date_to", "end_date"})


def _fold(text: str | None) -> str:
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split()).strip(" .!>\u203a\u2192")


@runtime_checkable
class _FieldErrorPage(Protocol):
    async def call_main(self, name: str, *args: Any) -> Any: ...


@runtime_checkable
class _TablePage(Protocol):
    async def read_table(self, handle: str | None = None) -> Mapping[str, Any] | None: ...


async def close_overlay(page: Page, preferred: Sequence[str] = ()) -> str | None:
    """Close one blocking overlay the most careful way; never accept, subscribe or agree."""

    if type(page).__module__.startswith("hydra_aci.core.page"):
        from ..page import close_overlay as runtime_close

        return await runtime_close(page)  # type: ignore[arg-type]
    snapshot = await page.snapshot()
    if snapshot.state is not PageState.OVERLAY:
        return None
    wanted = [_fold(n) for n in preferred] + sorted(_PRIVATE) + sorted(_KEEP_SESSION) + sorted(_CLOSE)
    buttons = {_fold(c.descriptor.name): c for c in snapshot.elements if c.descriptor.role in ("button", "link")}
    for name in wanted:
        candidate = buttons.get(name)
        if candidate is None or name not in _PRIVATE | _KEEP_SESSION | _CLOSE:
            continue
        report = await page.act(HumanStep(verb=Verb.CLICK, target=candidate.descriptor), candidate.handle)
        if report.performed:
            return str(candidate.descriptor.name)
    return None


async def read_field_errors(page: Page) -> tuple[FieldError, ...]:
    """Fields the page marks invalid, with the message next to each (the runtime's own reading)."""

    if not isinstance(page, _FieldErrorPage):
        return ()
    try:
        found = await page.call_main("fieldErrors") or []
    except Exception:  # noqa: BLE001 - a page that cannot say has no field errors to use
        return ()
    return tuple(FieldError(field=str(e.get("name", ""))[:100], message=str(e.get("message", ""))[:300],
                            format=stated_format(str(e.get("message", ""))))
                 for e in found[:20] if isinstance(e, Mapping))


async def form_request(page: Page, handle: str, *, asked: Collection[str] = ()) -> ExpectedRequest | None:
    """What the submit button under ``handle`` would send, read from its form; None when it must not be armed.

    Why: a page write leaves only if the gate was armed with exactly this
    request, and the form is the page's word, not the person's. So nothing is
    armed (and the gate holds what is sent) when a checked box (its value is not
    exposed), a file or a password makes the request unknowable, when it goes to
    another origin, or when a field adds a recurring charge, add-on, consent or
    fee whose value the person did not ask for.
    """

    lookup, frames = getattr(page, "lookup", None), getattr(page, "frames", None)
    if not callable(lookup) or frames is None:
        return None
    found = lookup(handle)
    if isinstance(found, str):
        return None
    record, frame = found
    try:
        form = await frames.call(frame, "form", record.ref)
    except Exception:  # noqa: BLE001 - a form that cannot be read arms nothing
        return None
    if not isinstance(form, Mapping):
        return None
    method = str(form.get("method", "get")).upper()
    values: dict[str, list[str]] = {}
    for entry in form.get("fields", ()):
        name, kind, value = entry.get("name"), str(entry.get("type", "")), str(entry.get("value", ""))
        if not name or kind in ("submit", "button", "reset", "image") and entry.get("ref") != record.ref:
            continue
        if kind in ("checkbox", "radio"):
            if value == "true":
                return None
            continue
        if kind in ("file", "password") or value == "(filled)":
            return None
        if field_kind(str(name)) and value.strip().lower() not in ("", "0", "false", "no", "off", "none") \
                and value not in asked:
            return None
        values.setdefault(str(name), []).append(value)
    base = frame.url or await page.url()
    url = urljoin(base, str(form.get("action") or ""))
    if origin_of(url) != origin_of(base):
        return None
    body = {name: given[0] if len(given) == 1 else given for name, given in values.items()}
    if method == "GET":
        parts = urlsplit(url)
        return ExpectedRequest("GET", urlunsplit(parts._replace(query=urlencode(values, doseq=True))))
    return ExpectedRequest(method, url, body_leaves(body)) if method == "POST" and body else None


def _state_failure(state: PageState) -> tuple[FailureClass, WallKind | None, str]:
    if state is PageState.WALL:
        return FailureClass.WALL_OR_RATE_LIMIT, WallKind.INTERACTIVE_CHECK, "the page is a check or a block"
    if state is PageState.LOGIN:
        return FailureClass.WRONG_STATE, WallKind.SIGN_IN, "the page asks to sign in"
    if state is PageState.ERROR:
        return FailureClass.WRONG_STATE, None, "the page is an error page"
    if state is PageState.OVERLAY:
        return FailureClass.OBSTRUCTION, None, "an overlay covers the page and has no safe close"
    return FailureClass.UNKNOWN, None, f"the page did not settle (still {state.value})"


class PageRungs:
    def __init__(self, services: Services, run_capability: Callable[..., Awaitable[Any]] | None = None) -> None:
        self.s = services
        self.run_capability = run_capability  # for guided steps that call another command

    # -- settle -------------------------------------------------------------------

    async def ready(self, call: Call | StepCall, page: Page) -> PageState:
        """Settle; close overlays (twice each at most); poll a self-clearing check (10 x 1 s)."""

        services, node = self.s, call.context.node_id
        budget = call.timeout(services.clock, constants.SETTLE_BUDGET_S)
        state = (await page.settle(timeout_s=budget)).state
        dossier = await services.lessons.dossier(call.site)
        preferred = [o.close for o in dossier.obstructions]
        while state is PageState.OVERLAY:
            path = urlsplit(await page.url()).path
            if not services.ladders.allow(node, FailureClass.OBSTRUCTION, path):
                break
            closed = await close_overlay(page, preferred)
            if closed is None:
                break
            await services.recorder.emit(call.context, EventType.REPAIR, f"closed an overlay with {closed!r}")
            await services.lessons.obstruction(call.site, f"overlay at {path}", closed)
            state = (await page.settle(timeout_s=call.timeout(services.clock, constants.SETTLE_BUDGET_S))).state
        if state is PageState.WALL:
            for _ in range(constants.WALL_SELF_CLEAR_POLLS):
                if call.remaining(services.clock) <= 0:
                    break
                await services.clock.sleep(constants.WALL_SELF_CLEAR_INTERVAL_S)
                state = (await page.settle(timeout_s=call.timeout(services.clock, constants.SETTLE_BUDGET_S))).state
                if state is not PageState.WALL:
                    break
        if state in _UNSETTLED:
            state = (await page.settle(timeout_s=call.timeout(services.clock, constants.SETTLE_BUDGET_S))).state
        return state

    def unready(self, call: Call | StepCall, state: PageState, url: str, result: RungResult) -> RungResult:
        failure, wall, reason = _state_failure(state)
        result.verdict, result.failure, result.detail = Verdict.FAILED, failure, reason
        result.state = state.value
        if wall is not None:
            result.wall = wall_record(self.s, call, url, wall)
        return result

    @staticmethod
    def _off_page(result: RungResult, reason: str) -> RungResult:
        """A precondition does not hold: the wrong state, which one re-entry may mend."""

        result.verdict, result.failure, result.detail = Verdict.FAILED, FailureClass.WRONG_STATE, reason
        result.state = "precondition"
        return result

    async def open(self, call: Call | StepCall, page: Page, url: str) -> PageState:
        """A navigation drawn from the site's bucket."""

        if self.s.limiter is not None:
            await self.s.limiter.acquire(site_key(url), page.identity, page_load=True)
        await page.goto(url, timeout_s=call.timeout(self.s.clock, constants.NAVIGATION_TIMEOUT_S))
        return await self.ready(call, page)

    def start_url(self, capability: Capability) -> str:
        """Where the command's page is: its precondition, else the site's root."""

        for condition in capability.pre:
            if condition.expect is not None and condition.expect.url and "://" in condition.expect.url \
                    and "*" not in condition.expect.url and "{" not in condition.expect.url:
                return condition.expect.url
        for url in capability.drift.url_patterns:
            if "://" in url and "*" not in url and "{" not in url:
                return url
        host = capability.site
        local = host.startswith(("127.", "localhost", "[::1]"))
        return f"{'http' if local else 'https'}://{host}/"

    async def is_on_site(self, call: Call, page: Page) -> bool:
        current = await page.url()
        try:
            return current.startswith(("http://", "https://")) and site_key(current) == call.capability.site
        except ValueError:
            return False

    async def on_site(self, call: Call, page: Page) -> PageState | None:
        """Navigate to the command's page when the tab is on another site."""

        if await self.is_on_site(call, page):
            return None
        return await self.open(call, page, self.start_url(call.capability))

    async def preconditions(self, call: Call, page: Page) -> str | None:
        """The command's own preconditions against the settled page; the reason one fails."""

        for condition in call.capability.pre:
            expect = condition.expect
            if condition.kind.value == "signed_in":
                if (await page.snapshot()).state is PageState.LOGIN:
                    return "the person is not signed in"
                continue
            if expect is None:
                continue
            resolved = resolve_expectation(expect, call.args)
            if condition.kind.value == "page_matches" and resolved.url:
                check = await self.s.verifier.check(Expectation(url=resolved.url), VerifyContext(page=page))
            elif condition.kind.value in ("element_resolves", "side_effect_unchanged") and resolved.element:
                found = await page.resolve(resolved.element)
                if found.handle is None:
                    return f"{resolved.element.name or resolved.element.role} does not resolve"
                continue
            elif condition.kind.value == "expect":
                check = await self.s.verifier.check(resolved, VerifyContext(page=page))
            else:
                continue
            if check.verdict is Verdict.FAILED:
                return f"a precondition does not hold: {check.detail or condition.kind.value}"
        return None

    # -- one human step ----------------------------------------------------------------

    def effect(self, call: Call | None, verb: Verb, name: str | None, role: str | None, target: str | None, *,
               final: bool = True) -> SideEffect:
        """What this gesture could change, from the live control's words.

        A plan's own step keeps the classifier's verdict: an unknown click is a
        write until proven otherwise. Inside a validated command an unnamed
        button ("Continue") carries the command's class when it is the last
        step, and is a way forward before it.
        """

        classifier = self.s.classifier
        if verb is Verb.OPEN:
            return classifier.classify(method="GET", url=target)
        if verb is Verb.UPLOAD:
            return SideEffect.REVERSIBLE
        if verb in (Verb.TYPE, Verb.SCROLL, Verb.READ, Verb.WAIT, Verb.FIND, Verb.BACK, Verb.HOVER):
            return SideEffect.READ
        if verb is Verb.CHOOSE and role not in ("switch", "checkbox", "menuitem", "menuitemcheckbox",
                                                "menuitemradio"):
            return SideEffect.READ
        words = classifier.classify(label=name, role="link") if name else SideEffect.READ  # write words only
        if role in _FIELD_ROLES:
            return words if words.is_write else SideEffect.READ
        link = role == "link" and target is not None
        live = classifier.classify(label=name, role=role, method="GET" if link else None, url=target if link else None)
        if call is not None and call.validated and live is SideEffect.REVERSIBLE and name and not words.is_write:
            return call.capability.side_effect if final else SideEffect.READ
        return live

    def relabelled(self, capability: Capability, step: HumanStep, live_name: str | None) -> str | None:
        label = capability.drift.side_effect_label
        if label is None or step.target is None or step.verb is not Verb.CLICK or live_name is None:
            return None
        if _fold(step.target.name) == _fold(label.label) and _fold(live_name) != _fold(label.label):
            return f"the commit control is now {live_name!r}, not {label.label!r}: a different command"
        return None

    async def step_value(self, args: Mapping[str, BoundArg], step: HumanStep, url: str) -> Any:
        ref = step.value
        if ref is None:
            if step.verb is Verb.OPEN and step.target is not None:
                return step.target.target
            return None
        if ref.type == "secret":
            return await release(self.s, ref.handle, url=url, purpose="fill")
        name = ref.key if ref.type == "goal" else ref.name
        bound = args.get(name)
        if bound is None:
            raise Infeasible(f"no value for {name}")
        if bound.handle is not None:
            return await release(self.s, bound.handle, url=url, purpose="fill")
        value: Any = bound.value
        if ref.type == "var":
            for key in ref.path:
                value = value[key]
        return value

    async def resolve_target(self, page: Page, descriptor: ElementDescriptor, *, write: bool,
                             result: RungResult) -> tuple[str | None, Snapshot]:
        """The live handle for a descriptor, or None with the candidates named."""

        found = await page.resolve(descriptor, write=write)
        snapshot = await page.snapshot()
        if found.handle is None:
            names = {c.handle: c.descriptor.name or c.descriptor.role for c in snapshot.elements}
            listed = [f"{names.get(h, h)} ({score:.2f})" for h, score in found.candidates[:5]]
            why = "several elements match alike" if found.candidates and found.margin < constants.BIND_MARGIN_READ \
                else "no element matches"
            result.detail = f"{descriptor.name or descriptor.role}: {why}" + (
                f"; candidates: {', '.join(listed)}" if listed else "")
        return found.handle, snapshot

    async def human(self, call: Call | StepCall, step: HumanStep, expect: Expectation, *, result: RungResult,
                    capability: Capability | None, fallback: bool = False, final: bool = True,
                    typed: str | None = None) -> RungResult:
        """One verb; ``typed`` replaces the value's spelling (a format the site asked for)."""


        context, page = call.context, call.context.page
        assert page is not None
        subject = f"{step.verb.value} {step.target.name or step.target.role if step.target else ''}".strip()
        if step.verb is not Verb.OPEN:
            state = await self.ready(call, page)
            if not state.settled:
                self.unready(call, state, await page.url(), result)
                return await self._record_step(call, step, result, capability=capability, subject=subject)
        url = await page.url()
        args = call.args
        expect = resolve_expectation(expect, args)
        write_guess = capability is not None and capability.side_effect.is_write and step.verb is Verb.CLICK
        handle: str | None = None
        name = step.target.name if step.target else None
        role = step.target.role if step.target else None
        target_url = step.target.target if step.target else None
        snapshot: Snapshot | None = None
        command = call if isinstance(call, Call) and capability is not None else None
        if step.target is not None and step.verb not in (Verb.OPEN, Verb.WAIT, Verb.FIND):
            handle, snapshot = await self.resolve_target(page, step.target, write=write_guess or (
                fallback and self.effect(command, step.verb, name, role, target_url, final=final).is_write),
                result=result)
            if handle is None and step.verb in _TARGET_VERBS | {Verb.READ, Verb.SCROLL}:
                result.verdict, result.drift = Verdict.FAILED, True
                result.failure = result.failure or FailureClass.UNKNOWN
                if fallback:
                    result.detail += "; needs the model to choose among the old and new candidates"
                return await self._record_step(call, step, result, capability=capability, subject=subject)
            live = next((c for c in snapshot.elements if c.handle == handle), None)
            if live is not None:
                name, role, target_url = live.descriptor.name, live.descriptor.role, live.descriptor.target
        value: Any = None
        try:
            if step.verb in (Verb.OPEN, Verb.TYPE, Verb.CHOOSE, Verb.UPLOAD, Verb.WAIT, Verb.FIND):
                value = await self.step_value(args, step, url)
        except (LookupError, PermissionError, KeyError, IndexError, TypeError) as error:
            result.verdict, result.detail = Verdict.FAILED, f"the value could not be given: {error}"
            return await self._record_step(call, step, result, capability=capability, subject=subject)
        if typed is not None:
            value = typed
        elif step.verb is Verb.TYPE:
            value = await self._as_asked(call, step, value)
        open_url = None
        if step.verb is Verb.OPEN:
            open_url = str(value or target_url or "")
            if not open_url.startswith(("http://", "https://")):
                open_url = f"{origin_of(url)}{open_url if open_url.startswith('/') else '/' + open_url}" \
                    if url.startswith(("http://", "https://")) else open_url
        effect = self.effect(command, step.verb, name, role, open_url or target_url, final=final)
        if capability is not None:
            changed = self.relabelled(capability, step, name)
            if changed is None and effect.rank >= SideEffect.SEND.rank and effect.rank > capability.side_effect.rank:
                changed = f"{name!r} is now a {effect.value} control: a different command"
            if changed is not None:
                result.verdict, result.detail, result.descend, result.drift = Verdict.FAILED, changed, False, True
                result.failure = FailureClass.WRONG_STATE
                return await self._record_step(call, step, result, capability=capability, subject=subject)
        decision = check_act(self.s, context, side_effect=effect, target=open_url or url,
                             capability=capability, args=args if capability is not None else
                             step_args(step.value, args), validated=capability is not None and call.validated)
        if decision.outcome != "allow":
            result.verdict, result.detail, result.descend = Verdict.FAILED, refusal(decision), False
            result.refused = True
            return await self._record_step(call, step, result, capability=capability, subject=subject)
        if fallback and effect.is_write and not expect.is_exact:
            result.verdict, result.descend, result.refused = Verdict.FAILED, False, True
            result.detail = ("a step with a side effect on a fallback needs a postcondition to preview; "
                             "the model must choose between the old and new candidates")
            return await self._record_step(call, step, result, capability=capability, subject=subject)
        commit = await self._ledger(command, effect, result)
        sent = False
        if commit is False:
            return await self._record_step(call, step, result, capability=capability, subject=subject)
        before = snapshot or (await page.snapshot() if step.verb is not Verb.OPEN else None)
        gate = await self._arm_click(call, page, step, handle, commit)
        try:
            report = await self._act(call, page, step, handle, value, open_url, result)
            if report.performed:
                await self._verify(call, step, expect, page, before, report, result, effect=effect)
        finally:
            if gate is not None and isinstance(commit, Commit):
                gate.clear(commit.intent_id)
        result.acted = True
        result.requests.extend(report.requests)
        if not report.performed:
            result.verdict = Verdict.FAILED
            shown = (await page.snapshot()).state if step.verb is not Verb.OPEN else None
            result.failure = classify(Signs(act_detail=report.detail, page_state=shown if shown in (
                PageState.OVERLAY, PageState.LOGIN, PageState.ERROR, PageState.WALL) else None, no_effect=True))
            result.detail = result.detail or report.detail or "the act was not performed"
            sent = self._sent(report.requests, url)
            if isinstance(commit, Commit):
                result.sent, result.descend = sent, False
                await commit.put(EffectState.UNCONFIRMED if sent else EffectState.FAILED)
            return await self._record_step(call, step, result, capability=capability, subject=subject)
        if result.verdict is Verdict.FAILED:
            await self._classify_page_failure(call, page, result, report)
        evidence_id: str | None = None
        if step.verb in (Verb.READ, Verb.FIND) and result.verdict is not Verdict.FAILED:
            evidence_id = self.s.recorder.new_id()
            self._read_values(call, step, report, result, evidence_id)
        await self._record_step(call, step, result, capability=capability, subject=subject, evidence_id=evidence_id,
                                element=(step.target if handle is None else
                                         next((c.descriptor for c in (before.elements if before else ())
                                               if c.handle == handle), step.target)), report=report,
                                expected=expect)
        if isinstance(commit, Commit):
            sent = self._sent(report.requests, url)
            if result.verdict is Verdict.PASSED:
                result.sent, result.descend = True, False
                await commit.put(EffectState.CONFIRMED, read_back=result.evidence[-1].id)
            elif not sent and report.requests or self._refused_by_site(report.requests, url):
                await commit.put(EffectState.FAILED)  # held by the gate or refused: nothing applied
                result.descend = False
            else:
                result.sent, result.descend = True, False
                await commit.put(EffectState.UNCONFIRMED)
                result.detail += "; read the write back before anything else"
        return result

    async def _arm_click(self, call: Call | StepCall, page: Page, step: HumanStep, handle: str | None,
                         commit: Commit | None) -> RequestGate | None:
        """Arm the gate with exactly the form post this write click sends, when the form shows it."""

        gate = call.context.gate or self.s.gate
        if commit is None or gate is None or step.verb is not Verb.CLICK or handle is None:
            return None
        expected = await form_request(page, handle, asked=[str(v) for v in call.values().values()]
                                      if isinstance(call, Call) else ())
        if expected is None:
            return None
        try:
            gate.expect(commit.intent_id, [expected])
        except ValueError as refused:  # a loose or already-sent request is not armed; the gate holds it
            logger.info("not arming %s: %s", commit.intent_id, refused)
            return None
        return gate

    async def _ledger(self, call: Call | None, effect: SideEffect,
                      result: RungResult) -> Commit | Literal[False] | None:
        """A write click is ledgered first; False when it may not happen."""

        if not effect.is_write:
            return None
        if self.s.ledger is None or call is None:
            result.verdict, result.descend, result.refused = Verdict.FAILED, False, True
            result.detail = "a write needs a command and the effect ledger"
            return False
        commit = Commit(self.s, call)
        prior = await commit.prior()
        if prior is not None and prior.state is not EffectState.FAILED:
            await already_committed(self.s, call, prior, result)
            return False
        try:
            await commit.put(EffectState.ATTEMPTING)
        except Exception as error:  # noqa: BLE001
            result.verdict, result.descend = Verdict.FAILED, False
            result.detail = f"the effect ledger refused the act: {error}"
            return False
        return commit

    @staticmethod
    def _refused_by_site(requests: Sequence[CapturedRequest], page_url: str) -> bool:
        """Every write the act sent was answered 4xx (never 408 or 409): the site applied nothing."""

        writes = [r for r in requests
                  if r.method.upper() not in ("GET", "HEAD", "OPTIONS") and not r.held and r.status is not None]
        return bool(writes) and all(400 <= (r.status or 0) < 500 and r.status not in (408, 409) for r in writes)

    async def _as_asked(self, call: Call | StepCall, step: HumanStep, value: Any) -> Any:
        """A value in the date format this site asked for last time (§14.10.2 rule 4)."""

        ref = step.value
        name = getattr(ref, "key", None) or getattr(ref, "name", None)
        fmt = (await self.s.lessons.formats(call.site)).get(str(name)) if name else None
        if fmt is None:
            return value
        try:
            return wire(value, Encoding(kind="date", format=fmt), str(name))
        except BuildError:
            return value

    @staticmethod
    def _sent(requests: Sequence[CapturedRequest], page_url: str) -> bool:
        """Whether a state change left for the page's own site."""

        for request in requests:
            if request.method.upper() in ("GET", "HEAD", "OPTIONS") or request.held:
                continue
            try:
                if site_key(request.url) == site_key(page_url):
                    return True
            except ValueError:
                continue
        return False

    async def _act(self, call: Call | StepCall, page: Page, step: HumanStep, handle: str | None, value: Any,
                   open_url: str | None, result: RungResult) -> ActReport:
        """Act; close what covers the target (bounded), re-resolve a stale handle once."""

        services, node = self.s, call.context.node_id
        if step.verb is Verb.OPEN:
            if services.limiter is not None and open_url:
                await services.limiter.acquire(site_key(open_url), page.identity, page_load=True)
            value = open_url
        report = await page.act(step, handle, value=value, timeout_s=call.timeout(services.clock))
        path = urlsplit(await page.url()).path
        while not report.performed and is_covered(report.detail) \
                and services.ladders.allow(node, FailureClass.OBSTRUCTION, path):
            closed = await close_overlay(page)
            if closed is None:
                break
            await services.recorder.emit(call.context, EventType.REPAIR, f"closed an overlay with {closed!r}")
            await services.lessons.obstruction(call.site, f"overlay at {path}", closed)
            result.notes.append(f"closed an overlay with {closed!r}")
            if step.target is not None and handle is not None:
                handle = (await page.resolve(step.target)).handle or handle
            report = await page.act(step, handle, value=value, timeout_s=call.timeout(services.clock))
        if not report.performed and is_stale(report.detail) and step.target is not None \
                and not self._sent(report.requests, await page.url()):
            found = await page.resolve(step.target)
            if found.handle is not None:
                report = await page.act(step, found.handle, value=value, timeout_s=call.timeout(services.clock))
        return report

    async def _verify(self, call: Call | StepCall, step: HumanStep, expect: Expectation, page: Page, before: Snapshot | None,
                      report: ActReport, result: RungResult, *, effect: SideEffect) -> None:
        url = await page.url()
        if expect.is_exact:
            budget = call.timeout(self.s.clock, constants.SETTLE_BUDGET_S)
            await page.settle(timeout_s=budget, expect=expect)
            context = VerifyContext(page=page, before=before if step.verb is not Verb.OPEN else None,
                                    requests=report.requests)
            check = await self.s.verifier.check(expect, context)
            if check.verdict is Verdict.UNSURE:  # settle and read the condition once more (§13.5.11)
                await page.settle(timeout_s=call.timeout(self.s.clock, constants.SETTLE_BUDGET_S))
                check = await self.s.verifier.check(expect, context)
            result.verdict = check.verdict
            if check.verdict is not Verdict.PASSED:
                result.detail = check.detail or "the success condition did not hold"
        else:
            error = stated_errors(report.requests, url)
            if error:
                result.verdict, result.detail = Verdict.FAILED, error
            elif step.verb in _SELF_CHECKING:
                result.verdict = Verdict.PASSED  # the verb read back what it did (§12.4)
            else:
                result.verdict, result.detail = Verdict.UNSURE, "no success condition to check (weak)"
        if effect.is_write:
            held = [r for r in report.requests if r.held and r.method.upper() not in ("GET", "HEAD", "OPTIONS")]
            if held:
                result.verdict = Verdict.FAILED
                result.detail = (f"the request gate held {held[0].method} {urlsplit(held[0].url).path}: "
                                 "nothing was sent")
            elif result.verdict is Verdict.PASSED and not self._sent(report.requests, url) \
                    and set(expect.exact_parts()) <= {"region_text", "element"}:
                result.verdict = Verdict.UNSURE  # a banner alone does not prove a write (§14.5.1)
                result.detail = "only page text shows it; read the write back"

    async def _classify_page_failure(self, call: Call | StepCall, page: Page, result: RungResult, report: ActReport) -> None:
        snapshot = await page.snapshot()
        errors = await read_field_errors(page)
        status = next((r.status for r in reversed(report.requests) if r.status and r.status >= 400), None)
        state = snapshot.state if snapshot.state in (PageState.OVERLAY, PageState.LOGIN, PageState.ERROR,
                                                     PageState.WALL) else None
        result.failure = classify(Signs(status=status, page_state=state, field_errors=errors,
                                        message=snapshot.text[:2_000] if errors else result.detail, no_effect=True))
        result.field_errors, result.state = errors, state.value if state else "page"
        if result.failure is FailureClass.REJECTION and errors:
            listed = "; ".join(f"{e.field}: {e.message}" for e in errors[:5])
            result.detail = f"the form rejected the values ({listed}); the person must give them"
        if state is PageState.LOGIN:
            result.wall = wall_record(self.s, call, snapshot.url, WallKind.SIGN_IN)

    def _read_values(self, call: Call | StepCall, step: HumanStep, report: ActReport, result: RungResult,
                     evidence_id: str) -> None:
        now = self.s.clock.now()
        name = (step.target.name if step.target and step.target.name else
                "found" if step.verb is Verb.FIND else "text")
        value: Any = report.detail
        if step.verb is Verb.FIND:
            try:
                value = json.loads(report.detail)
            except ValueError:
                pass
        shaped = shape({name: value}, OutputSchema())
        result.values.update(stamp(shaped.scalars, read_at=now, evidence=evidence_id))
        for row in shaped.rows:
            result.rows.append(stamp(row, read_at=now, evidence=evidence_id))

    async def _record_step(self, call: Call | StepCall, step: HumanStep, result: RungResult, *,
                           capability: Capability | None, subject: str, evidence_id: str | None = None,
                           element: ElementDescriptor | None = None, report: ActReport | None = None,
                           expected: Expectation | None = None) -> RungResult:
        page = call.context.page
        assert page is not None
        snapshot_url = await page.url()
        values = {k: v.value for k, v in result.values.items()}
        observed = Observation(kind="element" if element is not None else "page",
                               element=element, value=fit_json(values or snapshot_url),
                               text=clip(report.detail) if report else None)
        read_at = self.s.clock.now() if result.values or result.rows else None
        evidence = await self.s.recorder.record(
            call.context, rung=result.rung or call.rung,
            capability=capability.id if capability is not None else None,
            action=action_summary(step.verb.value, subject, step_args(step.value, call.args)),
            source=SourceRef(url=snapshot_url, element=element.fingerprint if element is not None else None),
            observed=observed,
            check=CheckOutcome(post=result.verdict, expected=expected, detail=clip(result.detail) or None),
            read_at=read_at, cls=next((v.class_ for v in result.values.values()), None) if read_at else None,
            verbatim=report.detail if report and step.verb is Verb.READ else None, evidence_id=evidence_id)
        result.evidence.append(evidence)
        return result

    # -- page tools (WebMCP) ----------------------------------------------------------

    async def webmcp(self, call: Call, binding: WebMcpBinding, result: RungResult) -> RungResult:
        context, capability, page = call.context, call.capability, call.context.page
        if page is None:
            raise Infeasible("a page tool needs a page")
        if capability.side_effect.is_write:
            result.detail, result.descend = "a page tool write goes through the write protocol", False
            result.refused = True
            return result
        current = await page.url()
        if not current.startswith(binding.origin):
            state = await self.open(call, page, binding.origin + "/")
        else:
            state = await self.ready(call, page)
        if not state.settled:
            return self.unready(call, state, binding.origin, result)
        tools = await page.webmcp_tools()
        tool = next((t for t in tools if t.name == binding.tool and t.origin == binding.origin
                     and not t.third_party), None)
        if tool is None:
            raise Infeasible(f"the page no longer offers {binding.tool}", drift=True)
        hinted = self.s.classifier.classify(hints=tool.annotations) if tool.annotations else SideEffect.READ
        if tool.annotations.get("readOnlyHint") is not True and tool.annotations and hinted.is_write:
            raise Infeasible(f"{binding.tool} now says it changes things: a different command", drift=True)
        arguments = {ref.name: jsonable(call.args[p.name].value) for p in capability.params if p.name in call.args
                     for ref in p.maps_to if isinstance(ref, McpArg)}
        if tool.input_schema:
            errors = schema_errors(tool.input_schema, arguments)
            if errors:
                result.detail, result.failure = f"the tool refuses these inputs: {errors[0]}", FailureClass.REJECTION
                result.drift = True
                return result
        decision = check_act(self.s, context, side_effect=capability.side_effect, target=binding.origin,
                             capability=capability, args=call.args, validated=call.validated)
        if decision.outcome != "allow":
            result.detail, result.descend, result.refused = refusal(decision), False, True
            return result
        reply: Any = None
        error = ""
        try:
            async with asyncio.timeout(call.timeout(self.s.clock)):
                reply = await page.call_webmcp(binding.tool, arguments, timeout_s=call.timeout(self.s.clock))
                if hasattr(reply, "submit") and hasattr(reply, "result"):  # a declarative read form
                    if reply.submit is None:
                        raise Infeasible("the tool's form has no submit button")
                    await page.act(HumanStep(verb=Verb.CLICK, target=ElementDescriptor(role="button")), reply.submit)
                    reply = await reply.result(call.timeout(self.s.clock))
        except LookupError as missing:
            raise Infeasible(str(missing), drift=True) from missing
        except PermissionError as refused:
            raise Infeasible(str(refused)) from refused
        except TimeoutError:
            result.failure, error = FailureClass.LOSS, f"{binding.tool} did not answer in time"
        except Exception as failed:  # noqa: BLE001 - the page's tool reported a failure
            if isinstance(failed, Infeasible):
                raise
            error = f"{binding.tool} failed: {failed}"
            result.failure = classify(Signs(message=str(failed)))
        result.acted = True
        source = SourceRef(url=await page.url(), request_id=f"webmcp:{binding.tool}")
        if error:
            result.detail = error[:500]
            evidence = await self.s.recorder.record(
                context, rung=result.rung or capability.rung, capability=capability.id, source=source,
                action=action_summary("call", f"{capability.name} via {result.label}", call.args),
                check=CheckOutcome(post=Verdict.FAILED, detail=clip(result.detail)))
            result.evidence.append(evidence)
            return result
        response = FetchResponse(status=200, url=binding.origin + "/", headers={"content-type": "application/json"},
                                 body=json.dumps(jsonable(reply)).encode())
        check = await self.s.verifier.check(result_expected(call), VerifyContext(response=response))
        result.verdict = check.verdict
        if check.verdict is not Verdict.PASSED:
            result.detail = check.detail
        shaped = shape(reply, capability.output)
        values, rows, records = await record_shaped(
            self.s, context, shaped, command=capability, rung=result.rung or capability.rung, verb="call",
            description=f"{capability.name} via {result.label}", args=call.args, source=source,
            check=CheckOutcome(post=result.verdict, detail=clip(result.detail) or None), read_at=self.s.clock.now(),
            validator=None, pages=call.pages)
        result.values, result.rows = values, rows
        result.evidence.extend(records)
        return result

    # -- components (L2) -------------------------------------------------------------

    def component_args(self, binding: ComponentBinding, args: Mapping[str, Any]) -> dict[str, Any]:
        """The command's parameters under the names the component operation takes."""

        out = dict(args)
        for name, value in args.items():
            lowered = name.lower()
            if lowered in _RANGE_START:
                out.setdefault("start", value)
            elif lowered in _RANGE_END:
                out.setdefault("end", value)
        if len(args) == 1:
            value = next(iter(args.values()))
            key = {ComponentOp.GO: "page", ComponentOp.EXPAND: "path", ComponentOp.COLLAPSE: "path"}.get(
                binding.op, "values" if isinstance(value, (list, tuple)) else "value")
            out.setdefault(key, value)
        return out

    async def component(self, call: Call, binding: ComponentBinding, result: RungResult) -> RungResult:
        context, capability, page = call.context, call.capability, call.context.page
        if page is None:
            raise Infeasible("a component needs a page")
        navigated = await self.on_site(call, page)
        state = navigated if navigated is not None else await self.ready(call, page)
        if not state.settled:
            return self.unready(call, state, await page.url(), result)
        reason = await self.preconditions(call, page)
        if reason:
            return self._off_page(result, reason)
        write = capability.side_effect.is_write
        found = await page.resolve(binding.element, write=write)
        if found.handle is None:
            raise Infeasible(f"the {binding.kind.value} {binding.element.name or ''} does not resolve", drift=True)
        decision = check_act(self.s, context, side_effect=capability.side_effect, target=await page.url(),
                             capability=capability, args=call.args, validated=call.validated)
        if decision.outcome != "allow":
            result.detail, result.descend, result.refused = refusal(decision), False, True
            return result
        commit = await self._ledger(call, capability.side_effect, result)
        if commit is False:
            return result
        before = await page.snapshot()
        report = await page.component(binding.element, binding.op, self.component_args(binding, call.values()))
        result.acted = True
        result.requests.extend(report.requests)
        expect = result_expected(call)
        if not report.performed:
            result.detail, result.failure = report.detail, classify(Signs(act_detail=report.detail, no_effect=True))
        elif expect.is_exact and expect.response is None:
            await page.settle(timeout_s=call.timeout(self.s.clock, constants.SETTLE_BUDGET_S), expect=expect)
            check = await self.s.verifier.check(expect, VerifyContext(page=page, before=before,
                                                                      requests=report.requests))
            result.verdict, result.detail = check.verdict, check.detail
        else:
            error = stated_errors(report.requests, await page.url())
            result.verdict = Verdict.FAILED if error else Verdict.PASSED  # the driver read the state back
            result.detail = error or ""
        sent = self._sent(report.requests, await page.url())
        if result.verdict is Verdict.PASSED and not write:
            await self.outputs(call, page, report.requests, result, element=binding.element)
        else:
            await self._record_component(call, binding, report, result)
        if isinstance(commit, Commit):
            result.sent, result.descend = sent or result.verdict is Verdict.PASSED, False
            state_after = (EffectState.CONFIRMED if result.verdict is Verdict.PASSED else
                           EffectState.UNCONFIRMED if sent else EffectState.FAILED)
            await commit.put(state_after, read_back=result.evidence[-1].id if result.evidence else None)
        return result

    async def _record_component(self, call: Call, binding: ComponentBinding, report: ActReport,
                                result: RungResult) -> None:
        page = call.context.page
        assert page is not None
        evidence = await self.s.recorder.record(
            call.context, rung=result.rung or call.capability.rung, capability=call.capability.id,
            action=action_summary(binding.op.value, f"{binding.op.value} the {binding.kind.value}", call.args),
            source=SourceRef(url=await page.url(), element=binding.element.fingerprint),
            observed=Observation(kind="element", element=binding.element, text=clip(report.detail)),
            check=CheckOutcome(post=result.verdict, detail=clip(result.detail) or None))
        result.evidence.append(evidence)

    # -- reading results behind the render (§14.6) -------------------------------------

    async def outputs(self, call: Call, page: Page, requests: Sequence[CapturedRequest], result: RungResult, *,
                      element: ElementDescriptor | None = None) -> None:
        """The command's typed values from the page's data: responses, embedded state, then tables."""

        output = call.capability.output
        data: Any = None
        request_id: str | None = None
        captured = list(requests) or await page.captured_requests()
        for request in reversed(captured):
            if not request.response_body or request.status is None or not 200 <= request.status < 300:
                continue
            try:
                candidate = json.loads(request.response_body)
            except ValueError:
                continue
            if not output.source_paths or any(json_path_values(candidate, p) for p in output.source_paths):
                data, request_id = candidate, request.id
                break
        if data is None and output.source_paths:
            state = await page.embedded_state()
            documents = [*state.get("ld_json", []), *state.get("json_scripts", {}).values(),
                         *state.get("globals", {}).values(), state]
            data = next((d for d in documents if any(json_path_values(d, p) for p in output.source_paths)), None)
        if data is None and isinstance(page, _TablePage):
            handle = (await page.resolve(element)).handle if element is not None and element.role in (
                "table", "grid") else None
            table = await page.read_table(handle)
            if table and table.get("rows"):
                columns = table.get("columns") or [f"column {i + 1}" for i in range(len(table["rows"][0]))]
                data = {"rows": [dict(zip(columns, row)) for row in table["rows"]],
                        "total": table.get("total", len(table["rows"]))}
        url = await page.url()
        source = SourceRef(url=url, request_id=request_id)
        verb = "read" if request_id is None else "call"
        if data is None:
            snapshot = await page.snapshot()
            evidence = await self.s.recorder.record(
                call.context, rung=result.rung or call.rung, capability=call.capability.id, source=source,
                action=action_summary("read", f"{call.capability.name} via {result.label}", call.args),
                observed=Observation(kind="page", page_state=snapshot.state), verbatim=snapshot.text,
                check=CheckOutcome(post=result.verdict, detail=clip(result.detail) or None),
                read_at=self.s.clock.now())
            result.evidence.append(evidence)
            if output.schema_ or output.source_paths:
                result.partial = "the page shows the values only as rendered text; none were bound to fields"
            return
        shaped = shape(data, output)
        values, rows, records = await record_shaped(
            self.s, call.context, shaped, command=call.capability, rung=result.rung or call.capability.rung,
            verb=verb, description=f"{call.capability.name} via {result.label}", args=call.args, source=source,
            check=CheckOutcome(post=result.verdict, detail=clip(result.detail) or None), read_at=self.s.clock.now(),
            validator=None, pages=call.pages)
        result.values, result.rows = values, rows
        result.evidence.extend(records)

    # -- page and guided bindings (L1) ---------------------------------------------

    async def page_binding(self, call: Call, binding: PageBinding, result: RungResult) -> RungResult:
        if call.context.page is None:
            raise Infeasible("the human face needs a page")
        if binding.steps[0].verb is not Verb.OPEN:
            state = await self.on_site(call, call.context.page)
            if state is not None and not state.settled:
                return self.unready(call, state, await call.context.page.url(), result)
        reason = await self.preconditions(call, call.context.page)
        if reason:
            return self._off_page(result, reason)
        steps = list(binding.steps)
        plan = []
        for index, step in enumerate(steps):
            following = steps[index + 1] if index + 1 < len(steps) else None
            if following is None:
                plan.append((step, result_expected(call), None))
            elif step.verb is Verb.CLICK and following.target is not None:
                plan.append((step, Expectation(element=following.target), None))  # the next control appears
            else:
                plan.append((step, Expectation(), None))
        return await self._walk(call, plan, result, fallback=False)

    async def guided(self, call: Call, result: RungResult) -> RungResult:
        """The command's plain-language steps on the human face: the last rung (§12.4)."""

        if call.context.page is None:
            raise Infeasible("the human face needs a page")
        steps = call.capability.steps
        first = next((s.human for s in steps if s.human is not None), None)
        if first is None:
            raise Infeasible("no step of this command can be done on the page")
        if first.verb is not Verb.OPEN:
            state = await self.on_site(call, call.context.page)
            if state is not None and not state.settled:
                return self.unready(call, state, await call.context.page.url(), result)
        plan = []
        for index, guided in enumerate(steps):
            expect = guided.expect
            if not expect.is_exact and index == len(steps) - 1:
                expect = result_expected(call)
            plan.append((guided.human, expect, guided))
        return await self._walk(call, plan, result, fallback=True)

    async def _walk(self, call: Call, plan: Sequence[tuple[HumanStep | None, Expectation, Any]], result: RungResult,
                    *, fallback: bool) -> RungResult:
        page = call.context.page
        assert page is not None
        requests: list[CapturedRequest] = []
        for index, (step, expect, guided) in enumerate(plan):
            last = index == len(plan) - 1
            part = RungResult(Verdict.FAILED, rung=result.rung, label=result.label)
            if step is None:
                if guided.capability is None or self.run_capability is None:
                    part.verdict, part.detail = Verdict.UNSURE, f"needs the model to choose: {guided.say}"
                else:
                    sub = await self.run_capability(guided.capability, call)
                    part.verdict, part.detail = sub.verdict, sub.detail
                    part.evidence, part.values = list(sub.evidence), dict(sub.values)
                    part.rows = [dict(r) for r in sub.rows]
                    part.failure, part.wall = sub.failure, sub.wall
            else:
                await self.human(call, step, expect, result=part, capability=call.capability, fallback=fallback,
                                 final=last)
                if part.failure is FailureClass.REJECTION and part.field_errors and not part.sent:
                    part = await self._refill_field(call, plan, index, part, fallback=fallback) or part
            result.evidence.extend(part.evidence)
            result.notes.extend(part.notes)
            result.acted = result.acted or part.acted
            result.sent = result.sent or part.sent
            result.drift = result.drift or part.drift
            requests.extend(part.requests)
            result.values.update(part.values)
            result.rows.extend(part.rows)
            next_step = plan[index + 1][0] if not last else None
            blocking = part.verdict is Verdict.FAILED or part.verdict is Verdict.UNSURE and (
                last or step is None or (next_step is not None and self._next_writes(call, next_step,
                                                                                     final=index + 2 == len(plan))
                                         and not await self._checked_by_model(call, expect, part)))
            if blocking:
                result.verdict, result.failure, result.wall = part.verdict, part.failure, part.wall
                result.state = part.state
                result.detail = f"step {index + 1} of {len(plan)}: {part.detail}"
                result.descend = part.descend and not result.sent
                result.requests = requests
                return result
        result.verdict = Verdict.PASSED
        result.requests = requests
        if not call.capability.side_effect.is_write and not (result.values or result.rows):
            await self.outputs(call, page, requests, result)
        return result

    async def _refill_field(self, call: Call, plan: Sequence[tuple[HumanStep | None, Expectation, Any]], index: int,
                            failed: RungResult, *, fallback: bool) -> RungResult | None:
        """A form refused a value and stated its format: retype it once from its source, then retry (§14.4.2)."""

        for error in failed.field_errors:
            if error.format is None:
                continue
            wanted = normalize_label(error.field)
            for at in range(index):
                step, expect = plan[at][0], plan[at][1]
                name = getattr(step.value, "key", None) or getattr(step.value, "name", None) \
                    if step is not None and step.verb is Verb.TYPE else None
                bound = call.args.get(str(name)) if name else None
                if step is None or bound is None or bound.handle is not None or wanted not in (
                        normalize_label(str(name)), normalize_label(step.target.name or "") if step.target else ""):
                    continue
                if not self.s.ladders.allow(call.context.node_id, FailureClass.REJECTION, str(name)):
                    return None
                try:
                    text = wire(bound.value, Encoding(kind="date", format=error.format), str(name))
                except BuildError:
                    return None
                await self.s.recorder.emit(call.context, EventType.REPAIR,
                                           f"retyping {name} as the form asks ({error.format})")
                typed = RungResult(Verdict.FAILED, rung=failed.rung, label=failed.label)
                await self.human(call, step, expect, result=typed, capability=call.capability, typed=text)
                if not typed.passed:
                    return None
                again = RungResult(Verdict.FAILED, rung=failed.rung, label=failed.label)
                submit, expect_after = plan[index][0], plan[index][1]
                assert submit is not None
                await self.human(call, submit, expect_after, result=again, capability=call.capability,
                                 fallback=fallback, final=index == len(plan) - 1)
                again.evidence = failed.evidence + typed.evidence + again.evidence
                again.requests = failed.requests + again.requests
                if again.passed:
                    pattern = message_pattern(error.message, call.values().values())
                    await self.s.lessons.error_mapping(call.site, pattern, str(name), error.format)
                    again.notes.append(f"the form asked for {name} as {error.format}; retyped and accepted")
                return again
        return None

    def _next_writes(self, call: Call, step: HumanStep, *, final: bool) -> bool:
        name = step.target.name if step.target else None
        role = step.target.role if step.target else None
        return self.effect(call, step.verb, name, role, step.target.target if step.target else None,
                           final=final).is_write

    async def _checked_by_model(self, call: Call, expect: Expectation, part: RungResult) -> bool:
        """The one counted check call before a write follows an unsure step; it may only fail or pass it."""

        if self.s.model is None or call.context.page is None:
            return False
        from ..ports import ChooseRequest, Option

        page = call.context.page
        snapshot = await page.snapshot()
        if self.s.meter is not None:
            self.s.meter.charge(call.context, "check")
        facts = {"expected": clip(expect.text or ", ".join(expect.exact_parts()) or "the step happened", 300),
                 "url": snapshot.url, "title": clip(snapshot.title, 200), "page": snapshot.state.value}
        reply = await self.s.model.choose(ChooseRequest(
            question="Did the last step do what was expected?",
            options=(Option(id="done", label="done", facts=facts), Option(id="not_done", label="not done")),
            constraints=call.context.constraints))
        if reply.choice != "done":
            part.verdict, part.failure = Verdict.FAILED, FailureClass.SILENT_NON_EFFECT
            part.detail = "the model check says the step was not done"
            return False
        return True
