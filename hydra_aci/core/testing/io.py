"""Scripted network, page, model, person and execution fakes.

Why they are strict: a fake that invents an answer, passes a check by default
or sends an unapproved write would let a later part pass its tests wrongly. An
unscripted model call raises; an unscripted check is unsure; a state-changing
request without an approved intent is refused.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any

from pydantic import SecretStr

from ..ports import (ActReport, CapturedRequest, CheckResult, ChooseReply, ChooseRequest, ElementCandidate,
                     EgressRefused, ExecutionContext, ExpectedRequest, FetchRequest, FetchResponse, GateDecision,
                     Option, OutgoingRequest, PauseReply, PlanReply, PlanRequest, RepairReply, RepairRequest,
                     RequestGate, Resolution, SettleReport, Shortlisted, Snapshot, StepResult, VerifyContext,
                     WebMcpTool, WriteReply, WriteRequest)
from ..schema import (Capability, ComponentOp, Decision, ElementDescriptor, Expectation, FormFactor, HumanStep,
                      IdentityMode, Layout, Method, PageState, PauseAnswer, PauseRecord, Verdict, VariantKey,
                      canonical_name, constants, json_path_values, meets_binding_threshold, normalize_label,
                      url_matches)


class ScriptedGate:
    """Safe methods pass; a state change passes only if it matches the armed intent."""

    def __init__(self) -> None:
        self.armed: dict[str, tuple[ExpectedRequest, ...]] = {}
        self.held: list[OutgoingRequest] = []

    def expect(self, intent_id: str, requests: Sequence[ExpectedRequest]) -> None:
        self.armed[intent_id] = tuple(requests)

    def clear(self, intent_id: str) -> None:
        self.armed.pop(intent_id, None)

    def check(self, request: OutgoingRequest) -> GateDecision:
        if Method(request.method.upper()).is_safe:
            return GateDecision(True)
        for wanted in (r for group in self.armed.values() for r in group):
            if wanted.method.upper() != request.method.upper() or not url_matches(wanted.url_pattern, request.url):
                continue
            body = json.loads(request.body or b"{}") if wanted.body_fields else {}
            if all(json_path_values(body, path) == [value] for path, value in wanted.body_fields.items()):
                return GateDecision(True)
        self.held.append(request)
        return GateDecision(False, "state-changing request does not match an approved intent")


Responder = FetchResponse | Callable[[FetchRequest], FetchResponse]


class FakeEgress:
    """Routes are ``(METHOD, url)``; unknown URLs get 404 and every request is kept."""

    def __init__(self, routes: Mapping[tuple[str, str], Responder] | None = None) -> None:
        self.routes: dict[tuple[str, str], Responder] = dict(routes or {})
        self.requests: list[FetchRequest] = []

    def add_json(self, url: str, payload: Any, *, method: str = "GET", status: int = 200) -> None:
        self.routes[(method, url)] = FetchResponse(
            status=status, url=url, headers={"content-type": "application/json"},
            body=json.dumps(payload).encode())

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        if not Method(request.method.upper()).is_safe and not request.intent_id:
            raise EgressRefused("a state-changing request needs an approved intent")
        self.requests.append(request)
        found = self.routes.get((request.method.upper(), request.url))
        if found is None:
            return FetchResponse(status=404, url=request.url)
        return found(request) if callable(found) else found


def _folded(text: str | None) -> str:
    return " ".join(re.findall(r"\w+", (text or "").casefold()))


class FakePage:
    """A page as data: set :attr:`snapshot_value`; acts are recorded.

    ``check`` evaluates url, element, element_gone and region_text on the
    snapshot; any other exact part is unsure. ``on_act`` may change the page.
    """

    def __init__(self, snapshot: Snapshot, *, identity: IdentityMode = IdentityMode.AGENT,
                 gate: RequestGate | None = None) -> None:
        self.snapshot_value = snapshot
        self.identity = identity
        self.gate = gate
        self.acts: list[tuple[HumanStep, str | None, str | None]] = []
        self.on_act: Callable[[FakePage, HumanStep, str | None], ActReport | None] | None = None
        self.requests: list[CapturedRequest] = []
        self.tools: list[WebMcpTool] = []
        self.embedded: Mapping[str, Any] = {}
        self.closed = False

    async def cookies(self) -> list[dict[str, str]]:
        return []

    async def goto(self, url: str, *, timeout_s: float = constants.NAVIGATION_TIMEOUT_S) -> SettleReport:
        snap = self.snapshot_value
        self.snapshot_value = Snapshot(url=url, title=snap.title, epoch=snap.epoch + 1, state=snap.state,
                                       elements=snap.elements, text=snap.text, landmarks=snap.landmarks,
                                       components=snap.components, layout=snap.layout)
        return SettleReport(state=snap.state, epoch=snap.epoch + 1)

    async def url(self) -> str:
        return self.snapshot_value.url

    async def settle(self, *, timeout_s: float = constants.SETTLE_BUDGET_S,
                     expect: Expectation | None = None) -> SettleReport:
        return SettleReport(state=self.snapshot_value.state, epoch=self.snapshot_value.epoch)

    async def snapshot(self) -> Snapshot:
        return self.snapshot_value

    def _matches(self, descriptor: ElementDescriptor) -> list[ElementCandidate]:
        return [e for e in self.snapshot_value.elements if e.descriptor.role == descriptor.role
                and _folded(e.descriptor.name) == _folded(descriptor.name)
                and (descriptor.row_key is None or e.descriptor.row_key == descriptor.row_key)]

    async def resolve(self, descriptor: ElementDescriptor, *, write: bool = False) -> Resolution:
        found = self._matches(descriptor)
        epoch = self.snapshot_value.epoch
        if not found:
            return Resolution(None, epoch=epoch)
        margin = 1.0 if len(found) == 1 else 0.0
        handle = found[0].handle if meets_binding_threshold(1.0, 1.0 - margin, write=write) else None
        return Resolution(handle, score=1.0, margin=margin, epoch=epoch,
                          candidates=tuple((e.handle, 1.0) for e in found))

    async def act(self, step: HumanStep, handle: str | None, *, value: str | SecretStr | None = None,
                  timeout_s: float = constants.STEP_TIMEOUT_S) -> ActReport:
        shown = "[secret]" if isinstance(value, SecretStr) else value
        self.acts.append((step, handle, shown))
        report = self.on_act(self, step, handle) if self.on_act else None
        epoch = self.snapshot_value.epoch
        return report or ActReport(performed=True, epoch_before=epoch, epoch_after=epoch)

    async def component(self, element: ElementDescriptor, op: ComponentOp, args: Mapping[str, Any]) -> ActReport:
        return ActReport(performed=False, detail="FakePage has no components")

    async def check(self, expect: Expectation, *, since_request: str | None = None) -> CheckResult:
        results: dict[str, Verdict] = {}
        snap = self.snapshot_value
        for part in expect.exact_parts():
            if part == "url" and expect.url:
                results[part] = Verdict.PASSED if url_matches(expect.url, snap.url) else Verdict.FAILED
            elif part == "element" and expect.element:
                results[part] = Verdict.PASSED if self._matches(expect.element) else Verdict.FAILED
            elif part == "element_gone" and expect.element_gone:
                results[part] = Verdict.FAILED if self._matches(expect.element_gone) else Verdict.PASSED
            elif part == "region_text" and expect.region_text:
                results[part] = Verdict.PASSED if expect.region_text[1] in snap.text else Verdict.FAILED
            else:
                results[part] = Verdict.UNSURE
        verdict = Verdict.combine(list(results.values())) if expect.is_exact else Verdict.UNSURE
        return CheckResult(verdict=verdict,
                           failed=tuple(k for k, v in results.items() if v is Verdict.FAILED),
                           unsure=tuple(k for k, v in results.items() if v is Verdict.UNSURE))

    async def read_value(self, handle: str) -> str | None:
        return next((e.value for e in self.snapshot_value.elements if e.handle == handle), None)

    async def captured_requests(self, *, since: str | None = None) -> list[CapturedRequest]:
        ids = [r.id for r in self.requests]
        return self.requests[ids.index(since) + 1:] if since in ids else list(self.requests)

    async def embedded_state(self) -> Mapping[str, Any]:
        return self.embedded

    async def screenshot(self, *, region: tuple[int, int, int, int] | None = None) -> bytes:
        return b""

    async def webmcp_tools(self) -> list[WebMcpTool]:
        return list(self.tools)

    async def call_webmcp(self, name: str, args: Mapping[str, Any], *, timeout_s: float) -> Any:
        raise LookupError(f"FakePage runs no page tool {name!r}; override call_webmcp")

    def writing(self, values: Collection[str]) -> AbstractContextManager[None]:
        return contextlib.nullcontext()

    async def layout(self) -> Layout:
        return self.snapshot_value.layout or Layout(form_factor=FormFactor.WIDE, variant=VariantKey(host="fake"))

    async def close(self) -> None:
        self.closed = True


class FakeBrowserHost:
    def __init__(self, snapshot: Snapshot | None = None) -> None:
        self.snapshot = snapshot or Snapshot(url="about:blank", title="", epoch=1, state=PageState.LOADED)
        self.pages: list[FakePage] = []

    async def open_page(self, *, identity: IdentityMode, site: str | None = None, gate: RequestGate | None = None,
                        form_factor: FormFactor = FormFactor.WIDE, headless: bool = True) -> FakePage:
        page = FakePage(self.snapshot, identity=identity, gate=gate)
        self.pages.append(page)
        return page

    async def close(self) -> None:
        for page in self.pages:
            await page.close()


class FakeModelProvider:
    """Queue replies per call kind; ``calls`` records every request."""

    name = "fake"

    def __init__(self, *, plans: Sequence[str] = (), repairs: Sequence[str] = (),
                 choices: Sequence[ChooseReply] = (), writes: Sequence[WriteReply] = (),
                 supports_images: bool = False) -> None:
        self.supports_images = supports_images
        self.plans = list(plans)
        self.repairs = list(repairs)
        self.choices = list(choices)
        self.writes = list(writes)
        self.calls: list[tuple[str, Any]] = []

    def _next(self, kind: str, queue: list[Any], request: Any) -> Any:
        self.calls.append((kind, request))
        if not queue:
            raise AssertionError(f"unscripted {kind} call")
        return queue.pop(0)

    async def plan(self, request: PlanRequest) -> PlanReply:
        return PlanReply(program=self._next("plan", self.plans, request))

    async def repair(self, request: RepairRequest) -> RepairReply:
        return RepairReply(program=self._next("repair", self.repairs, request))

    async def choose(self, request: ChooseRequest) -> ChooseReply:
        return self._next("choose", self.choices, request)

    async def write(self, request: WriteRequest) -> WriteReply:
        return self._next("write", self.writes, request)


class FakeExtractor:
    def __init__(self, values: Mapping[str, Any] | None = None) -> None:
        self.values = dict(values or {})
        self.spans: list[str] = []

    async def extract(self, span: str, schema: Mapping[str, Any], *, name: str) -> Any | None:
        self.spans.append(span)
        return self.values.get(name)


class FakeRetriever:
    """Word-overlap ranking over the capabilities you give it."""

    def __init__(self, capabilities: Sequence[Capability] = ()) -> None:
        self.capabilities = list(capabilities)

    async def shortlist(self, goal: str, *, sites: Sequence[str] = (), grant: Any = None,
                        limit: int = constants.SHORTLIST_SIZE,
                        include: Sequence[Capability] = ()) -> list[Shortlisted]:
        words = set(_folded(goal).split())
        ranked = []
        known = {c.id for c in self.capabilities}
        for capability in [*self.capabilities, *(c for c in include if c.id not in known)]:
            if sites and capability.site not in sites:
                continue
            text = set(_folded(f"{capability.name} {capability.description} {capability.op_key.entity}").split())
            score = len(words & text) / (len(words) or 1)
            ranked.append(Shortlisted(capability, score, "word overlap"))
        return sorted(ranked, key=lambda s: -s.score)[:limit]

    async def ground(self, query: str, candidates: Sequence[ElementCandidate], *,
                     write: bool = False) -> list[tuple[ElementCandidate, float]]:
        words = set(_folded(query).split())
        scored = [(c, len(words & set(_folded(c.descriptor.name).split())) / (len(words) or 1)) for c in candidates]
        return sorted(scored, key=lambda pair: -pair[1])

    async def map_name(self, label: str, *, site: str, kind: str = "field") -> str | None:
        return canonical_name(normalize_label(label))


class FakePauseChannel:
    """The person, scripted: each ``wait`` takes the next decision (None = no answer)."""

    def __init__(self, decisions: Sequence[Decision | None] = (), *, device: str = "dev_test",
                 attended: bool = True, values: Mapping[str, Any] | None = None, secret: str | None = None,
                 clock: Any = None) -> None:
        self.decisions = list(decisions)
        self.device = device
        self._attended = attended
        self.values = dict(values or {})
        self.secret = secret
        self.clock = clock
        self.presented: list[PauseRecord] = []
        self.withdrawn: list[str] = []
        self.messages: list[str] = []

    def attended(self) -> bool:
        return self._attended

    async def present(self, record: PauseRecord) -> None:
        self.presented.append(record)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        record = next(r for r in reversed(self.presented) if r.id == pause_id)
        decision = self.decisions.pop(0) if self.decisions else None
        if decision is None:
            if self.clock:
                await self.clock.sleep(timeout_s)
            return None
        at = self.clock.now() if self.clock else record.created_at
        secret = SecretStr(self.secret) if self.secret else None
        values = {} if secret else self.values
        answer = PauseAnswer(decision=decision, version_seen=record.version, values=values,
                             device=self.device, at=at)
        return PauseReply(answer=answer, secret=secret)

    async def withdraw(self, pause_id: str) -> None:
        self.withdrawn.append(pause_id)

    async def notify(self, message: str) -> None:
        self.messages.append(message)


class FakeVault:
    """Handles bound to one domain each."""

    def __init__(self, secrets: Mapping[str, tuple[str, str]] | None = None) -> None:
        self.secrets = dict(secrets or {})

    async def release(self, handle: str, *, domain: str, purpose: str) -> SecretStr:
        bound, value = self.secrets[handle]
        if bound != domain:
            raise PermissionError(f"{handle} is not released to {domain}")
        return SecretStr(value)


class ScriptedVerifier:
    """Returns queued results in order, then unsure."""

    def __init__(self, *results: CheckResult) -> None:
        self.results = list(results)
        self.checked: list[Expectation] = []

    async def check(self, expect: Expectation, context: VerifyContext) -> CheckResult:
        self.checked.append(expect)
        return self.results.pop(0) if self.results else CheckResult(Verdict.UNSURE, detail="unscripted")


class ScriptedExecutor:
    """Queued :class:`StepResult` per capability id (or ``"step"`` for human steps)."""

    def __init__(self, results: Mapping[str, Sequence[StepResult]] | None = None) -> None:
        self.results = {k: list(v) for k, v in (results or {}).items()}
        self.calls: list[tuple[str, Mapping[str, Any], ExecutionContext]] = []

    def _pop(self, key: str) -> StepResult:
        if not self.results.get(key):
            raise AssertionError(f"unscripted execution of {key}")
        return self.results[key].pop(0)

    async def run(self, capability: Capability, args: Mapping[str, Any], context: ExecutionContext) -> StepResult:
        self.calls.append((capability.id, args, context))
        return self._pop(capability.id)

    async def run_step(self, step: HumanStep, expect: Expectation, args: Mapping[str, Any],
                       context: ExecutionContext) -> StepResult:
        self.calls.append(("step", args, context))
        return self._pop("step")


def option(option_id: str, label: str, **facts: Any) -> Option:
    return Option(id=option_id, label=label, facts=facts)
