"""The executor (§14.1-14.10): run a command, or one human step, at the highest rung that works.

Why rung by rung: each binding is checked before it acts (feasibility), judged
by the command's exact postcondition after, and dropped one rung on a failed
check, down to the human face. Nothing is dropped a rung once a state change may
have reached the site: a commit is never re-done. A step that did not pass says
so in the first words of its result.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..ports import (BoundArg, ChooseRequest, Clock, CommandStore, Egress, EventSink, EventType, EvidenceSink,
                     ExecutionContext, IdSource, Learner, LedgerStore, ModelProvider, Option, ProfileStore,
                     RateLimiter, RequestGate, SafetyPolicy, SecretVault, ServerStore, SideEffectClassifier,
                     StepResult, Verifier)
from ..schema import (BudgetExhaustedError, Capability, CheckOutcome, DescriptorState, DriftCheck, DriftLevel,
                      EffectState,
                      Expectation, FailureClass, HumanStep, LayoutBinding, Outcome, Rung, Source, TimedValue,
                      ValidationRecord, Verdict, Verb, WallObservation, WorkflowBinding, freshness_window,
                      jsonable, schema_errors, site_key)
from .base import Call, Commit, Services, StepCall, is_validated
from .evidence import Recorder, action_summary, clip
from .freshness import RereadReport, reread
from .lessons import Lessons
from .mcp import EgressMcpCaller
from .onpage import PageRungs
from .remote import ApiRungs, Infeasible, already_committed, wall_record
from .request import BuildError
from .types import (PAGES_ARG, CallMeter, CredentialProvider, ExecutorOptions, McpCaller, OriginProvider, RungResult,
                    SessionFetcher)
from .verify import HydraVerifier
from .workflow import run_workflow

__all__ = ["HydraExecutor"]

logger = logging.getLogger("hydra_aci.core.execute")

_LOST_ERRORS = frozenset({"PageGone", "PageUnresponsive", "TargetClosedError"})
_NOT_HEALTH = frozenset({FailureClass.WALL_OR_RATE_LIMIT, FailureClass.LOSS})
_PAGE_KINDS = frozenset({"page", "component", "guided", "webmcp", "layout"})
_REPAIRS = ("closed an overlay", "rewritten", "retyped", "re-entered")  # notes of a repaired success


@dataclass(frozen=True)
class _Attempt:
    kind: str
    rung: Rung
    binding: Any
    source: Source
    validation: ValidationRecord


class HydraExecutor:
    """:class:`hydra_aci.core.ports.Executor`, plus the freshness re-read pass."""

    def __init__(self, *, egress: Egress, safety: SafetyPolicy, classifier: SideEffectClassifier, clock: Clock,
                 ids: IdSource, evidence: EvidenceSink, events: EventSink | None = None,
                 verifier: Verifier | None = None, store: CommandStore | None = None,
                 ledger: LedgerStore | None = None, profiles: ProfileStore | None = None,
                 servers: ServerStore | None = None, vault: SecretVault | None = None, mcp: McpCaller | None = None,
                 session: SessionFetcher | None = None, credentials: CredentialProvider | None = None,
                 origins: OriginProvider | None = None, meter: CallMeter | None = None,
                 model: ModelProvider | None = None, limiter: RateLimiter | None = None,
                 gate: RequestGate | None = None, learner: Learner | None = None,
                 options: ExecutorOptions | None = None) -> None:
        """``gate`` must be the one ``egress`` consults, so an armed request is the one sent."""

        options = options or ExecutorOptions()
        if mcp is None and servers is not None:
            mcp = EgressMcpCaller(egress, servers, gate=gate)
        self.services = Services(
            egress=egress, safety=safety, classifier=classifier, clock=clock, ids=ids,
            recorder=Recorder(ids, clock, evidence, events), verifier=verifier or HydraVerifier(),
            lessons=Lessons(profiles, clock, ttl_days=options.lesson_ttl_days), options=options, store=store,
            ledger=ledger, servers=servers, vault=vault, mcp=mcp, session=session, credentials=credentials,
            origins=origins, meter=meter, model=model, limiter=limiter, gate=gate)
        self.learner = learner
        self.api = ApiRungs(self.services)
        self.pages = PageRungs(self.services, self._run_sub_command)

    # -- a command ------------------------------------------------------------------------

    async def run(self, capability: Capability, args: Mapping[str, BoundArg],
                  context: ExecutionContext) -> StepResult:
        deadline = self.services.clock.monotonic() + context.budget.wall_seconds
        return await self._run(capability, args, context, depth=0, deadline=deadline)

    async def _run(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext, *,
                   depth: int, deadline: float) -> StepResult:
        services = self.services
        params = {k: v for k, v in args.items() if k != PAGES_ARG and (v.value is not None or v.handle is not None)}
        call = Call(context=context, capability=capability, args=params, pages=_pages(args), depth=depth,
                    validated=is_validated(capability, services.clock.now()), deadline=deadline)
        await services.recorder.emit(context, EventType.STEP, f"running {capability.name}", capability=capability.id)
        problem = self._usable(call) or self._bad_arguments(call)
        if problem is not None:
            return await self._refused(call, problem[0], code=problem[1], failure=problem[2])
        pause = services.safety.pause_for(capability, validated=call.validated, asked_by=context.asked_by)
        if pause is not None:
            return await self._refused(call, f"needs the person ({pause.value}); a write runs through the write "
                                             "protocol", code="needs_pause", failure=None)
        if capability.side_effect.is_write and services.ledger is not None:
            commit = Commit(services, call)
            prior = await commit.prior()
            if prior is not None and prior.state is not EffectState.FAILED:  # sent before: never again
                result = RungResult(Verdict.FAILED, rung=capability.rung, label="the effect ledger")
                await already_committed(services, call, prior, result)
                return await self._assemble(call, [result])
        if isinstance(capability.binding, WorkflowBinding):
            attempts = [_Attempt("workflow", capability.rung, capability.binding, capability.source,
                                 capability.validation)]
        else:
            attempts = await self._rungs(call)
        if not attempts:
            return await self._refused(call, "no binding of this command can run here (a page may be needed)",
                                       code="no_rung", failure=None)
        results: list[RungResult] = []
        for attempt in attempts:
            if call.remaining(services.clock) <= 0:
                results.append(RungResult(Verdict.FAILED, detail="the node ran out of time", refused=True,
                                          label=f"{attempt.rung.value} {attempt.source.value}"))
                break
            result = await self._recover(call, attempt, await self._attempt(call, attempt))
            results.append(result)
            await services.recorder.emit(
                context, EventType.STEP, f"{capability.name}: {result.verdict.value} at {result.label}",
                capability=capability.id, rung=attempt.rung.value, verdict=result.verdict.value, acted=result.acted,
                evidence=[e.id for e in result.evidence])
            if result.passed:
                break
            if result.drift:
                await services.lessons.drift(capability.site, DriftCheck(
                    capability=capability.id, at=services.clock.now(), drift=1.0, level=DriftLevel.BROKEN))
            if result.sent or not result.descend:
                break
        final = _best(results)
        if final is not None and not final.passed and not any(r.sent for r in results) and results[-1].descend \
                and depth == 0 and not capability.side_effect.is_write and capability.fallback_ids:
            substitute = await self._fallbacks(call, results)
            if substitute is not None:
                return substitute
        return await self._assemble(call, results)

    def _usable(self, call: Call) -> tuple[str, str, FailureClass | None] | None:
        capability, now = call.capability, self.services.clock.now()
        if capability.availability.value == "retired" or capability.validation.is_retired(now):
            return "this command is retired", "retired", None
        if capability.validation.state is DescriptorState.OBSERVED:
            return "this command is neither validated nor admitted, so it is not used", "not_admitted", None
        return None

    def _bad_arguments(self, call: Call) -> tuple[str, str, FailureClass | None] | None:
        """Refuse what the declared types refuse before anything is sent."""

        params = {p.name: p for p in call.capability.params}
        unknown = sorted(set(call.args) - set(params))
        if unknown:
            return f"unknown arguments: {', '.join(unknown)}", "unknown_argument", FailureClass.REJECTION
        missing = sorted(n for n, p in params.items() if p.required and n not in call.args)
        if missing:
            return f"no value for {', '.join(missing)}", "missing_argument", FailureClass.REJECTION
        for name, arg in call.args.items():
            if arg.handle is not None:
                continue
            errors = schema_errors(params[name].ty, jsonable(arg.value)) if params[name].ty else []
            if errors:
                return f"{name} is ill-typed: {errors[0]}", "ill_typed_argument", FailureClass.REJECTION
        return None

    async def _refused(self, call: Call, detail: str, *, code: str, failure: FailureClass | None) -> StepResult:
        evidence = await self.services.recorder.record(
            call.context, rung=call.capability.rung, capability=call.capability.id,
            action=action_summary("call", f"{call.capability.name} was not run", call.args),
            check=CheckOutcome(pre=Verdict.FAILED, detail=clip(detail)))
        await self.services.recorder.emit(call.context, EventType.REJECTED, f"{call.capability.name}: {detail}")
        return StepResult(Verdict.FAILED, (evidence,), failure=failure,
                          detail=clip(f"NOT COMPLETED ({code}): {detail}"))

    async def _rungs(self, call: Call) -> list[_Attempt]:
        """Highest rung first: request bindings, then this layout's page binding, then the steps."""

        capability = call.capability
        attempts: list[_Attempt] = []
        if capability.binding is not None:
            attempts.append(_Attempt(capability.binding.type, capability.rung, capability.binding, capability.source,
                                     capability.validation))
        attempts += [_Attempt(a.binding.type, a.rung, a.binding, a.source, a.validation)
                     for a in capability.alternate_bindings]
        attempts.sort(key=lambda a: -a.rung.level)
        page = call.context.page
        if page is not None:
            if capability.layouts and await self.pages.is_on_site(call, page):
                entry = capability.layout_binding(await page.layout())
                if entry is not None:
                    attempts.append(_layout_attempt(entry))
            elif capability.layouts:  # the layout is only known once the tab is on the site
                component = any(lb.binding.type == "component" for lb in capability.layouts)
                attempts.append(_Attempt("layout", Rung.L2 if component else Rung.L1, None,
                                         Source.COMPONENT if component else Source.DOM, capability.validation))
            if any(s.human is not None for s in capability.steps):
                attempts.append(_Attempt("guided", Rung.L1, None, Source.DOM, capability.validation))
        now = self.services.clock.now()
        attempts = [a for a in attempts if not a.validation.is_retired(now)]
        attempts.sort(key=lambda a: a.validation.demoted)  # stable: demoted bindings last
        return attempts

    async def _attempt(self, call: Call, attempt: _Attempt) -> RungResult:
        result = RungResult(Verdict.FAILED, rung=attempt.rung, label=f"{attempt.rung.value} {attempt.source.value}")
        write = call.capability.side_effect.is_write
        try:
            match attempt.kind:
                case "http":
                    return await self.api.http(call, attempt.binding, result)
                case "graphql":
                    return await self.api.graphql(call, attempt.binding, result)
                case "ucp":
                    return await self.api.ucp(call, attempt.binding, result)
                case "mcp":
                    return await self.api.mcp(call, attempt.binding, result)
                case "static":
                    return await self.api.static(call, attempt.binding, result)
                case "webmcp":
                    return await self.pages.webmcp(call, attempt.binding, result)
                case "component":
                    return await self.pages.component(call, attempt.binding, result)
                case "page":
                    return await self.pages.page_binding(call, attempt.binding, result)
                case "layout":
                    return await self._on_layout(call, result)
                case "guided":
                    return await self.pages.guided(call, result)
                case "workflow":
                    return await run_workflow(self.services, call, attempt.binding, result, self._run_node)
                case _:
                    raise Infeasible(f"no driver for a {attempt.kind} binding")
        except Infeasible as why:
            result.verdict, result.detail = Verdict.FAILED, str(why)
            result.drift = result.drift or why.drift
            if why.wall is not None:
                url = _binding_url(attempt.binding) or f"https://{call.capability.site}/"
                result.wall = wall_record(self.services, call, url, why.wall)
                result.failure = FailureClass.WRONG_STATE
        except BuildError as why:
            result.verdict, result.detail = Verdict.FAILED, f"the request cannot be built: {why}"
            result.failure = FailureClass.REJECTION
        except BudgetExhaustedError as why:
            result.verdict, result.detail, result.descend = Verdict.FAILED, f"budget spent: {why}", False
        except Exception as error:  # a lost browser is a failure class; anything else is a bug
            if type(error).__name__ not in _LOST_ERRORS and not type(error).__module__.startswith("playwright"):
                raise
            result.verdict, result.detail = Verdict.FAILED, f"the browser was lost: {type(error).__name__}"
            result.failure = FailureClass.LOSS
            if write:  # the act may have left before the browser was lost
                result.verdict, result.sent, result.descend = Verdict.UNSURE, True, False
        await self._note(call, result)
        return result

    async def _on_layout(self, call: Call, result: RungResult) -> RungResult:
        page = call.context.page
        assert page is not None
        state = await self.pages.on_site(call, page)
        if state is not None and not state.settled:
            return self.pages.unready(call, state, await page.url(), result)
        entry = call.capability.layout_binding(await page.layout())
        if entry is None or entry.validation.is_retired(self.services.clock.now()):
            raise Infeasible("this page layout has no binding yet")
        attempt = _layout_attempt(entry)
        result.rung, result.label = attempt.rung, f"{attempt.rung.value} {attempt.source.value}"
        if attempt.kind == "component":
            return await self.pages.component(call, attempt.binding, result)
        return await self.pages.page_binding(call, attempt.binding, result)

    async def _recover(self, call: Call, attempt: _Attempt, failed: RungResult) -> RungResult:
        """Wrong state: re-enter once per state per node and retry the rung (§14.10.1). A failure the
        rules cannot name gets one model call first. Nothing is retried after a send or a refusal."""

        page = call.context.page
        if page is None or attempt.kind not in _PAGE_KINDS or failed.verdict is not Verdict.FAILED \
                or failed.sent or failed.refused or failed.wall is not None or failed.drift:
            return failed
        if failed.acted and failed.failure in (None, FailureClass.UNKNOWN):
            try:
                failed.failure = await self._name_failure(call, failed) or failed.failure
            except BudgetExhaustedError:  # no model call left: the failure stays unnamed
                return failed
        if failed.failure is not FailureClass.WRONG_STATE:
            return failed
        state = failed.state or "page"
        if not self.services.ladders.allow(call.context.node_id, FailureClass.WRONG_STATE, state):
            return failed
        url = await self.services.lessons.reentry_url(call.site, state) or self.pages.start_url(call.capability)
        await self.services.recorder.emit(call.context, EventType.REPAIR, f"re-entering at {url}", url=url)
        try:
            await self.pages.open(call, page, url)
        except Exception as error:  # noqa: BLE001 - a re-entry that fails leaves the first failure standing
            failed.detail = f"{failed.detail}; re-entering at {url} failed: {type(error).__name__}"
            return failed
        retry = await self._attempt(call, attempt)
        retry.evidence = failed.evidence + retry.evidence
        if retry.passed:
            await self.services.lessons.reentry(call.site, state, url)
            retry.notes.insert(0, f"re-entered at {url} after: {failed.detail}")
        elif retry.state == "precondition":
            retry.drift = True  # the right page still does not fit: the command has drifted
        return retry

    async def _name_failure(self, call: Call, failed: RungResult) -> FailureClass | None:
        """One model call may name the class of a failure the rules cannot (§14.10.1); it decides nothing
        else, and only a listed class is taken."""

        model, page = self.services.model, call.context.page
        if model is None or page is None or not self.services.ladders.allow(
                call.context.node_id, FailureClass.UNKNOWN, call.capability.id):
            return None
        snapshot = await page.snapshot()
        if self.services.meter is not None:
            self.services.meter.charge(call.context, "repair", site=call.site)
        named = [f for f in FailureClass if f is not FailureClass.UNKNOWN]
        reply = await model.choose(ChooseRequest(
            question="Which kind of failure stopped this step?",
            options=(*(Option(id=f.value, label=f.value.replace("_", " ")) for f in named),
                     Option(id="unrecoverable", label="none of these; it cannot be recovered")),
            inputs={"step": call.capability.name, "seen": clip(failed.detail, 300), "title": clip(snapshot.title, 200),
                    "page": snapshot.state.value},
            constraints=call.context.constraints))
        return next((f for f in named if f.value == reply.choice), None)

    async def _note(self, call: Call, result: RungResult) -> None:
        """A rung that stopped before recording anything still leaves a record."""

        if result.evidence:
            return
        evidence = await self.services.recorder.record(
            call.context, rung=result.rung or call.capability.rung, capability=call.capability.id,
            action=action_summary("check", f"{call.capability.name} via {result.label}", call.args),
            check=CheckOutcome(pre=result.verdict, detail=clip(result.detail) or None))
        result.evidence.append(evidence)

    async def _fallbacks(self, call: Call, results: Sequence[RungResult]) -> StepResult | None:
        """A command of the same operation class that covers this read (§11.10)."""

        if self.services.store is None:
            return None
        for fallback_id in call.capability.fallback_ids[:3]:
            other = await self.services.store.get_capability(fallback_id)
            if other is None or other.side_effect.is_write or other.op_class != call.capability.op_class:
                continue
            args = {k: v for k, v in call.args.items() if any(p.name == k for p in other.params)}
            sub = await self._run(other, args, call.context, depth=call.depth + 1, deadline=call.deadline)
            if sub.verdict is Verdict.PASSED:
                tried = "; ".join(f"{r.label}: {r.detail}" for r in results)
                evidence = tuple(e for r in results for e in r.evidence) + sub.evidence
                return StepResult(Verdict.PASSED, evidence, values=sub.values, rows=sub.rows, failure=sub.failure,
                                  wall=sub.wall, requests=sub.requests,
                                  detail=clip(f"used {other.name} instead, after {tried}"))
        return None

    async def _run_node(self, capability: Capability, args: Mapping[str, BoundArg], parent: Call) -> StepResult:
        return await self._run(capability, args, parent.context, depth=parent.depth + 1, deadline=parent.deadline)

    async def _run_sub_command(self, capability_id: str, parent: Call) -> StepResult:
        """A guided step that calls another command, with the parent's matching values."""

        other = await self.services.store.get_capability(capability_id) if self.services.store else None
        if other is None or parent.depth >= self.services.options.workflow_depth:
            return StepResult(Verdict.FAILED, (), detail="NOT COMPLETED (missing): the called command is not here")
        args = {k: v for k, v in parent.args.items() if any(p.name == k for p in other.params)}
        return await self._run(other, args, parent.context, depth=parent.depth + 1, deadline=parent.deadline)

    async def _assemble(self, call: Call, results: Sequence[RungResult]) -> StepResult:
        services, capability = self.services, call.capability
        final = _best(results)
        assert final is not None
        evidence = tuple(e for r in results for e in r.evidence)
        requests = tuple(q for r in results for q in r.requests)
        wall = final.wall or next((r.wall for r in results if r.wall is not None and not final.passed), None)
        earlier = [r for r in results if r is not final]
        failure = final.failure
        if final.passed:
            notes = list(final.notes)
            if earlier:
                notes.insert(0, f"used {final.label} after {earlier[0].label} failed: {earlier[0].detail}")
            failure = FailureClass.PARTIAL_COMPLETION if final.partial else None
            if final.partial:
                notes.insert(0, f"PARTIAL: {final.partial}")
            detail = "; ".join(notes)
        else:
            if failure is None and final.verdict is Verdict.FAILED and not final.refused:
                failure = FailureClass.UNKNOWN
            code = failure.value if failure else ("needs_pause" if final.refused else "not_checked")
            prefix = "NOT VERIFIED" if final.verdict is Verdict.UNSURE else "NOT COMPLETED"
            detail = f"{prefix} ({code}): {final.detail or 'no success condition held'}"
            if earlier:
                detail += "; also tried " + "; ".join(f"{r.label}: {r.detail}" for r in earlier)
            if capability.fallback_ids == () and final.partial:
                detail += f"; partial: {final.partial}"
        values = dict(final.values)
        if final.rows and "row_count" not in values:
            values["row_count"] = _row_count(final.rows)
        if wall is not None:
            await services.lessons.wall(capability.site, WallObservation(kind=wall.kind, at=wall.at, url=wall.url))
            await services.recorder.emit(call.context, EventType.WALL, f"{capability.site}: {wall.kind.value}",
                                         site=capability.site, wall=wall.kind.value)
        await self._learn(call, final, results)
        return StepResult(verdict=final.verdict, evidence=evidence, values=values, rows=tuple(final.rows),
                          failure=failure, wall=wall, detail=clip(detail, 4_000), requests=requests,
                          data=final.data)

    async def _learn(self, call: Call, final: RungResult, results: Sequence[RungResult]) -> None:
        """Health (h' = .8h + .2r): walls, lost connections and refusals say nothing about the command."""

        if self.learner is None or call.depth or final.refused or final.wall is not None \
                or final.failure in _NOT_HEALTH or final.verdict is Verdict.UNSURE:
            return
        if final.passed:
            repaired = len(results) > 1 or any(word in n for n in final.notes for word in _REPAIRS)
            outcome = Outcome.VERIFIED_AFTER_REPAIR if repaired else Outcome.VERIFIED
        else:
            outcome = Outcome.FAILED
        try:
            layout = await call.context.page.layout() if call.context.page is not None else None
            await self.learner.record_outcome(call.capability.id, outcome, layout=layout)
        except Exception:  # noqa: BLE001 - learning never changes what the step did
            logger.warning("could not record the outcome of %s", call.capability.id, exc_info=True)

    # -- one human step (a plan's own) -----------------------------------------------------

    async def run_step(self, step: HumanStep, expect: Expectation, args: Mapping[str, BoundArg],
                       context: ExecutionContext) -> StepResult:
        services = self.services
        page = context.page
        if page is None:
            evidence = await services.recorder.record(
                context, rung=Rung.L1, action=action_summary(step.verb.value, "no page is open"),
                check=CheckOutcome(pre=Verdict.FAILED, detail="a human step needs a page"))
            return StepResult(Verdict.FAILED, (evidence,), detail="NOT COMPLETED (no_page): a human step needs a page")
        current = await page.url()
        target = step.target.target if step.target and step.verb is Verb.OPEN else None
        params = {k: v for k, v in args.items() if k != PAGES_ARG}
        call = StepCall(context=context, args=params, site=_site(target or current),
                        deadline=services.clock.monotonic() + context.budget.wall_seconds)
        result = RungResult(Verdict.FAILED, rung=Rung.L1, label="L1 human")
        try:
            await self.pages.human(call, step, expect, result=result, capability=None)
        except Infeasible as why:
            result.verdict, result.detail = Verdict.FAILED, str(why)
        except Exception as error:  # a lost browser is a failure class; anything else is a bug
            if type(error).__name__ not in _LOST_ERRORS and not type(error).__module__.startswith("playwright"):
                raise
            result.verdict, result.detail = Verdict.FAILED, f"the browser was lost: {type(error).__name__}"
            result.failure = FailureClass.LOSS
        if not result.evidence:
            evidence = await services.recorder.record(
                context, rung=Rung.L1, action=action_summary(step.verb.value, "the step did not run", params),
                check=CheckOutcome(pre=result.verdict, detail=clip(result.detail) or None))
            result.evidence.append(evidence)
        detail = "; ".join(result.notes)
        failure = result.failure
        if not result.passed:
            if failure is None and result.verdict is Verdict.FAILED and not result.refused:
                failure = FailureClass.UNKNOWN
            code = failure.value if failure else ("needs_pause" if result.refused else "not_checked")
            prefix = "NOT VERIFIED" if result.verdict is Verdict.UNSURE else "NOT COMPLETED"
            detail = f"{prefix} ({code}): {result.detail}"
        return StepResult(verdict=result.verdict, evidence=tuple(result.evidence), values=result.values,
                          rows=tuple(result.rows), failure=failure, wall=result.wall, detail=clip(detail, 4_000),
                          requests=tuple(result.requests))

    # -- the return pass ---------------------------------------------------------------------

    async def reread(self, values: Sequence[TimedValue], context: ExecutionContext, *,
                     write_bound: Collection[str] = (), max_age_s: float | None = None) -> RereadReport:
        """One pass over the answer's values before it leaves (§15.8 rules 5-8)."""

        async def run_read(capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext,
                           pages: int | None, timeout_s: float) -> StepResult:
            bound = dict(args)
            if pages is not None:
                bound[PAGES_ARG] = BoundArg("all" if pages == 0 else pages, _goal_source())
            deadline = self.services.clock.monotonic() + timeout_s
            async with asyncio.timeout(timeout_s):
                return await self._run(capability, bound, context, depth=1, deadline=deadline)

        return await reread(self.services, values, context, run_read, write_bound=write_bound, max_age_s=max_age_s)


def _layout_attempt(entry: LayoutBinding) -> _Attempt:
    component = entry.binding.type == "component"
    return _Attempt(entry.binding.type, Rung.L2 if component else Rung.L1, entry.binding,
                    Source.COMPONENT if component else Source.DOM, entry.validation)


def _goal_source() -> Any:
    from ..schema import SourcePolicy

    return SourcePolicy.GOAL


def _pages(args: Mapping[str, BoundArg]) -> int | None:
    arg = args.get(PAGES_ARG)
    if arg is None or arg.value in (None, False):
        return None
    if arg.value == "all" or arg.value is True:
        return 0  # every page the site declares, within the bounds
    try:
        return max(1, int(arg.value))
    except (TypeError, ValueError):
        return None


def _best(results: Sequence[RungResult]) -> RungResult | None:
    for wanted in (Verdict.PASSED, Verdict.UNSURE):
        found = next((r for r in results if r.verdict is wanted), None)
        if found is not None:
            return found
    return results[-1] if results else None


def _row_count(rows: Sequence[Mapping[str, TimedValue]]) -> TimedValue:
    """The number of rows, counted in code, dated by the oldest record behind it."""

    cells = [value for row in rows for value in row.values()]
    records = list(dict.fromkeys(v.evidence for v in cells))
    return TimedValue(name="row_count", value=len(rows), class_=min((v.class_ for v in cells), key=freshness_window),
                      read_at=min(v.read_at for v in cells), evidence=records[0], derived_from=tuple(records[1:]))


def _site(url: str) -> str:
    try:
        return site_key(url)
    except ValueError:
        return urlsplit(url).netloc or "localhost"


def _binding_url(binding: Any) -> str | None:
    return getattr(binding, "url", None) or getattr(binding, "endpoint", None) or getattr(binding, "origin", None)
