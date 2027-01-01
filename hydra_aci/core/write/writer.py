"""Prepare, commit once behind an approval, confirm by reading the site back (§14.7).

The order of a commit is the safety property, so it is fixed here: the approval
matches the recorded yes, nothing was sent yet, the account's lease is held,
every bound value is read again, the site shows no such record already, the
policy allows the act, the yes is consumed, what to look for is recorded, the
ledger says ``attempting``, the gate is armed for exactly this request, it is
sent once and read back. A crash after the ledger write leaves ``attempting``,
which only a read-back settles.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlsplit

from pydantic import SecretStr

from ..ports import (ActRequest, BoundArg, Clock, CommandStore, CommitResult, Event, EventSink, EventType,
                     EvidenceStore, ExecutionContext, Executor, ExpectedRequest, IdSource, LeaseTable, LedgerStore,
                     PreparedWrite, SafetyPolicy, SecretVault, TaskStore, ValueProvenance)
from ..safety import GuardedRequest, compare
from ..schema import (FormBinding, AccountRef, ActionSummary, Approval, ArgSource, Capability, CapabilityCall, DescriptorState,
                      EffectEntry, EffectState, Evidence, Expectation, FreshnessClass, GoalRef, HumanStep, LeaseState, LiteralValue,
                      Observation, OfferLevel, OperationVerb, PauseCard, PauseReason, PauseRecord, PauseState, SecretRef,
                      SideEffect, SourcePolicy, SourceRef, TimedValue, VarRef, Verb, Verdict, WebMcpBinding, WriteState,
                      commit_decision, constants, jsonable, origin_of, thaw_json)
from .approvals import ApprovalDesk
from .card import bind_values, build_card, extras, with_previous
from .constraints import violations
from .errors import (AccountBusy, AlreadySent, ApprovalError, ConstraintBroken, NeedsSignIn, NeedsValue,
                     VariantMismatch, WriteRefused)
from .intents import bound_args, intent_id
from .inverse import InverseFinder, Undo
from .ledger import UNSETTLED, CommitRecorder, EffectLedger
from .match import Found, compare_fields, expected_fields, find, target_id
from .quote import NoQuoter, Quote, Quoter
from .readback import Listing, ReadBack, Record
from .send import Delivery, Sender, SendResult, commit_index
from .sources import check_sources
from .variants import check_variants

__all__ = ["AccountResolver", "CommitContext", "HydraWriter", "OriginSetsProvider", "Prepared", "default_account"]

logger = logging.getLogger("hydra_aci.core.write")

_PERSON_PRESENT = frozenset({SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE})
_CREATING = frozenset({OperationVerb.CREATE, OperationVerb.SUBMIT, OperationVerb.HOLD})
_DUPLICATE_LOOKBACK = timedelta(hours=24)
_RETRIES = 3  # fresh intents for one write that failed to happen
_RECENT = timedelta(hours=1)
_SEND_WINDOW = timedelta(seconds=120)  # the armed gate closes soon after the recheck
_LEASE_POLL_S = 2.0
_STATE_OF = {EffectState.ATTEMPTING: WriteState.UNCONFIRMED, EffectState.UNCONFIRMED: WriteState.UNCONFIRMED,
             EffectState.CONFIRMED: WriteState.CONFIRMED, EffectState.MISMATCH: WriteState.MISMATCH,
             EffectState.FAILED: WriteState.FAILED, EffectState.UNDONE: WriteState.FAILED}
_SAYS = {WriteState.UNCONFIRMED: "sent; not confirmed yet: check before trying again",
         WriteState.CONFIRMED: "confirmed by reading it back", WriteState.MISMATCH: "done, but the site differs",
         WriteState.FAILED: "it did not happen"}


class AccountResolver(Protocol):
    def __call__(self, capability: Capability, context: ExecutionContext) -> AccountRef: ...


def default_account(capability: Capability, context: ExecutionContext) -> AccountRef:
    return AccountRef(site=capability.site, identity=capability.identity, account_id="default")


class OriginSetsProvider(Protocol):
    """The approved plan's read and write origins (§16.7)."""

    def origins(self, task_id: str) -> tuple[frozenset[str], frozenset[str]] | None: ...


@dataclass(frozen=True)
class CommitContext(ExecutionContext):
    """What a commit step runs under: the approval reaches the executor's act check."""

    approval: Approval | None = None
    intent_id: str = ""


@dataclass(frozen=True)
class Prepared(PreparedWrite):
    """A prepared write with what the commit and the read-back need."""

    account: AccountRef | None = None
    quote: Quote = field(default_factory=Quote)
    baseline: Listing | None = None
    undo: Undo = field(default_factory=lambda: Undo(None))
    warnings: tuple[str, ...] = ()
    trusted: frozenset[str] = frozenset()


def _quoted(quote: Quote) -> dict[str, Any]:
    return {v.name: jsonable(v.value) for v in quote.values if v.name}


def _request_record(request: ExpectedRequest) -> dict[str, Any]:
    """A request with every limit the gate enforces on it (extra fields, total), to save."""

    record = {f.name: getattr(request, f.name) for f in fields(request)}
    if record.get("expires_at") is not None:
        record["expires_at"] = record["expires_at"].isoformat()
    return {**record, "guarded": isinstance(request, GuardedRequest)}


def _request_from(record: Mapping[str, Any]) -> ExpectedRequest:
    data = dict(record)
    if not data.pop("guarded"):
        return ExpectedRequest(**data)
    if data.get("expires_at") is not None:
        data["expires_at"] = datetime.fromisoformat(data["expires_at"])
    return GuardedRequest(**data)


def _undo_record(undo: Undo) -> dict[str, Any]:
    """The cancel found at prepare, kept with the write so a later process has the same terms."""

    return {"capability": undo.capability.id if undo.capability else None, "id_param": undo.id_param,
            "fee": undo.fee, "free_until": undo.free_until.isoformat() if undo.free_until else None,
            "note": undo.note, "page": undo.page}


class HydraWriter:
    """:class:`hydra_aci.core.ports.Writer`."""

    ledgers = True  # it records ``attempting`` itself, with the lease fence, right before the send

    def __init__(self, *, ledger: LedgerStore, evidence: EvidenceStore, leases: LeaseTable, desk: ApprovalDesk,
                 policy: SafetyPolicy, sender: Sender, clock: Clock, ids: IdSource,
                 commands: CommandStore | None = None, tasks: TaskStore | None = None, quoter: Quoter | None = None,
                 readback: ReadBack | None = None, inverses: InverseFinder | None = None,
                 executor: Executor | None = None, vault: SecretVault | None = None,
                 accounts: AccountResolver | None = None, recorder: CommitRecorder | None = None,
                 fence: Callable[[AccountRef], Awaitable[int]] | None = None,
                 origins: OriginSetsProvider | None = None, events: EventSink | None = None,
                 settle_reads_s: tuple[float, ...] = (0.0, 1.0, 3.0), late_commit_s: float = 600.0,
                 lease_wait_s: float = constants.LEASE_WAIT_ATTENDED_S, today: date | None = None) -> None:
        self.evidence, self.leases, self.desk, self.policy = evidence, leases, desk, policy
        self.today = today  # the run's date; None: the clock's
        self.sender, self.clock, self.ids, self.commands, self.tasks = sender, clock, ids, commands, tasks
        self.quoter: Quoter = quoter or NoQuoter()
        self.readback, self.inverses, self.origins, self.events = readback, inverses, origins, events
        self.executor, self.vault = executor, vault
        self.accounts: AccountResolver = accounts or default_account
        self.ledger = EffectLedger(ledger, clock=clock, leases=leases, recorder=recorder)
        self.fence = fence
        self.settle_reads_s, self.late_commit_s, self.lease_wait_s = settle_reads_s, late_commit_s, lease_wait_s
        self._holds: dict[tuple[str, AccountRef], set[str]] = {}
        self._hosts: set[tuple[str, AccountRef]] = set()  # leases the host held first: they stay the host's

    # -- prepare -----------------------------------------------------------------

    async def prepare(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext, *,
                      trusted: frozenset[str] = frozenset()) -> Prepared:
        """Check every value's source, take the account, read the prepared state and preview it.

        Sends nothing. Raises a :class:`WriteRefused` when the write may not go ahead.
        """

        if not capability.side_effect.is_write:
            raise ValueError(f"{capability.name} changes nothing; it runs as a read")
        decision = self.policy.check_act(self._act(capability, args, context, approval=None))
        if decision.outcome == "refuse" or decision.pause is PauseReason.CLARIFICATION:
            raise WriteRefused(decision.reason)
        check_sources(capability, args, context.asked_by, trusted=trusted)
        task = context.task_id
        iid = first = intent_id(task, capability.id, args)
        prior = await self.ledger.store.effect_by_intent(iid)
        for attempt in range(1, _RETRIES + 1):  # a send known not to have happened may be asked for again
            if prior is None or prior.state is not EffectState.FAILED:
                break
            iid = f"{first}_r{attempt}"
            prior = await self.ledger.store.effect_by_intent(iid)
        if prior is not None and prior.state in UNSETTLED:
            prior = await self._reconcile(task, prior, context)
        if prior is not None and prior.state is not EffectState.FAILED:
            raise AlreadySent(prior)
        account = self.accounts(capability, context)
        await self._acquire(account, context, iid)
        try:
            return await self._prepare(capability, dict(args), context, iid, account, trusted)
        except BaseException:
            await self._let_go(account, task, iid)
            raise

    async def _prepare(self, capability: Capability, args: dict[str, BoundArg], context: ExecutionContext,
                       iid: str, account: AccountRef, trusted: frozenset[str]) -> Prepared:
        task = context.task_id
        needed = getattr(self.sender, "sign_in_needed", None)
        if needed is not None and (where := needed(capability)) is not None:
            raise NeedsSignIn(where)
        warnings = await self._earlier(capability, context, iid)
        baseline = await self._listing(capability, args, context, preparing=True)
        await self._fill(capability, args, context)
        if baseline is not None and not baseline.ok:
            warnings.append(f"the site's records could not be read: {baseline.detail or 'no answer'}"[:500])
        quote = await self.quoter.quote(capability, args, context)
        for record in quote.evidence:
            await self._keep(task, record)
        visible = {n: v for n, v in bound_args(args).items() if args[n].handle is None}
        shown = expected_fields(visible, _quoted(quote))
        broken = await self._limits(task, context, shown)
        if broken:
            raise ConstraintBroken(tuple(broken))
        goal = await self._goal(task)
        if goal:
            variant = check_variants(goal, args, quote, today=self.today or self.clock.now().date())
            if variant.mismatches:
                raise VariantMismatch(variant.mismatches)
            warnings += variant.unchecked
        warnings += extras(quote, args)
        if baseline is not None and baseline.ok and capability.op_key.verb in _CREATING:
            twin = next((r for r in baseline.records if self._like(shown, r)), None)
            if twin is not None:
                warnings.append(f"the site already shows one like this ({twin.key})")
        undo = Undo(None)
        if self.inverses is not None:
            undo = await self.inverses.inverse(capability, args, quote, context)
        prepared_at = self.clock.now()
        record_id = await self._record(
            task, context, capability, f"ev_{iid}_prepare", verb="prepare", args=args,
            value={"quoted": _quoted(quote), "warnings": warnings,
                   "requests": [_request_record(r) for r in quote.requests],
                   "baseline": sorted(baseline.keys()) if baseline is not None and baseline.ok else None,
                   "previous": self._previous(capability, args, baseline), "undo": _undo_record(undo)})
        bound = bind_values(args, quote, at=prepared_at, evidence=record_id)
        reason = self._reason(capability, args, context, tuple(warnings)) or PauseReason.UNVALIDATED_ACT
        card = build_card(capability, args, intent=iid, reason=reason, asked_by=context.asked_by, quote=quote,
                          undo=undo, warnings=warnings, bound=bound, account_id=account.account_id)
        prepared = Prepared(capability=capability, args=args, intent_id=iid, operation=capability.op_key, card=card,
                            bound=bound, expected_requests=quote.requests, account=account, quote=quote,
                            baseline=baseline, undo=undo, warnings=tuple(warnings), trusted=trusted)
        refusal = getattr(self.sender, "refusal", None)
        if refusal is not None and (why := refusal(prepared)):
            raise WriteRefused(f"{capability.name} cannot be sent: {why}")  # before anyone is asked
        return prepared

    async def _fill(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext) -> None:
        """Run a page write's steps up to the commit; the unarmed gate holds anything that would change state."""

        if capability.binding is not None or not capability.steps:
            return
        upto = commit_index(capability)
        if context.page is None:
            raise WriteRefused("a page write needs a page")
        if context.gate is None:
            raise WriteRefused("no commit gate guards the page, so its form is not touched")
        for number, guided in enumerate(capability.steps[:upto]):
            step = guided.human
            if guided.capability is not None:
                raise WriteRefused(f"step {number + 1} calls another command; a page write fills its own form")
            if step is None:
                continue
            if step.verb is not Verb.CLICK and self.executor is not None:
                result = await self.executor.run_step(step, guided.expect, args, context)
                if result.verdict is Verdict.FAILED:
                    raise WriteRefused(f"could not fill the form at step {number + 1}: {result.detail}"[:500])
                continue
            await self._page_step(step, guided.expect, args, context, number)

    async def _page_step(self, step: HumanStep, expect: Expectation, args: Mapping[str, BoundArg],
                         context: ExecutionContext, number: int) -> None:
        page = context.page
        assert page is not None
        where = f"could not fill the form at step {number + 1}"
        await page.settle()
        handle: str | None = None
        if step.target is not None:
            resolution = await page.resolve(step.target, write=True)
            handle = resolution.handle
            if handle is None:
                raise WriteRefused(f"{where}: {step.target.name or step.target.role} is not on the page")
        value: Any = None
        ref = step.value
        if isinstance(ref, SecretRef):
            value = await self._secret(ref.handle, await page.url())
        elif ref is not None:
            name = ref.key if isinstance(ref, GoalRef) else ref.name
            bound = args.get(name)
            if bound is None:
                raise NeedsValue((name,))
            value = await self._secret(bound.handle, await page.url()) if bound.handle else str(jsonable(bound.value))
        report = await page.act(step, handle, value=value)
        if not report.performed:
            raise WriteRefused(f"{where}: {report.detail or 'the step did not run'}")
        await page.settle(expect=expect if expect.exact_parts() else None)
        if expect.exact_parts() and (await page.check(expect)).verdict is Verdict.FAILED:
            raise WriteRefused(f"{where}: the page did not change as expected")

    async def _secret(self, handle: str, url: str) -> SecretStr:
        if self.vault is None:
            raise WriteRefused(f"there is no vault to release {handle}")
        return await self.vault.release(handle, domain=urlsplit(url).hostname or "", purpose="write")

    async def reads(self, capability: Capability, args: Mapping[str, BoundArg]) -> tuple[Capability, ...]:
        """The read commands a write of ``capability`` runs (price, records), for the host to allow."""

        found = []
        for part in (self.quoter, self.readback):
            reader_for = getattr(part, "reader_for", None)
            picked = await reader_for(capability, args) if reader_for is not None else None
            if picked is not None:
                found.append(picked[0])
        return tuple(found)

    async def restore(self, prepared: PreparedWrite, context: ExecutionContext) -> PreparedWrite:
        """A write prepared by an earlier process (a resume): the approved card and values, with
        what the commit needs rebuilt. Sends nothing; the commit rechecks every bound value."""

        if isinstance(prepared, Prepared):
            return prepared
        capability, args = prepared.capability, prepared.args
        if capability.binding is None:
            raise WriteRefused("the filled form went with the process that filled it; run the task again")
        note = await self._latest(f"ev_{prepared.intent_id}_prepare")
        if note is None:
            raise WriteRefused("what was prepared was not saved; run the task again")
        quote = Quote(values=tuple(v for v in prepared.bound if not (v.name or "").startswith("arg.")))
        baseline = None
        if note.get("baseline") is not None:
            previous = note.get("previous") or {}
            baseline = Listing(ok=True, records=tuple(Record(key, previous.get(key, {})) for key in note["baseline"]))
        undo = Undo(None)
        if note.get("undo") is not None:
            undo = await self._undo_from(note["undo"])
        elif self.inverses is not None:
            undo = await self.inverses.inverse(capability, args, quote, context)
        carried = {f.name: getattr(prepared, f.name) for f in fields(PreparedWrite)}
        if note.get("requests"):  # the checkpoint keeps less than the gate needs
            carried["expected_requests"] = tuple(map(_request_from, note["requests"]))
        return Prepared(**carried, account=self.accounts(capability, context), quote=quote, baseline=baseline,
                        undo=undo, warnings=tuple(note.get("warnings", ())))

    async def _undo_from(self, record: Mapping[str, Any]) -> Undo:
        capability = None
        if record.get("capability") and self.commands is not None:
            capability = await self.commands.get_capability(str(record["capability"]))
        until = record.get("free_until")
        return Undo(capability, record.get("id_param"), record.get("fee"),
                    datetime.fromisoformat(until) if until else None, str(record.get("note") or ""), record.get("page"))

    async def _invert(self, capability: Capability, undo: Undo, record_id: str | None,
                      context: ExecutionContext) -> Undo:
        """Once the record exists, its own cancel button is compiled and kept (§14.11.2)."""

        found = getattr(self.inverses, "found", None)
        if undo.capability is not None or undo.page is None or not record_id or found is None or self.commands is None:
            return undo
        try:
            cancel = await found(capability, record_id, context)
        except Exception as error:  # the write stands either way; it is reported as not undoable
            logger.warning("no cancel read for %s: %s", capability.name, error)
            return undo
        if cancel is None:
            return undo
        if await self.commands.get_capability(cancel.id) is None:
            await self.commands.put_capability(cancel)
        return replace(undo, capability=cancel, id_param="id")

    async def reprepare(self, prepared: Prepared, context: ExecutionContext) -> Prepared:
        """Prepare again after a change: the new card shows old and new side by side."""

        fresh = await self.prepare(prepared.capability, prepared.args, context, trusted=prepared.trusted)
        return replace(fresh, card=with_previous(fresh.card, prepared.card))

    def needs_pause(self, prepared: Prepared, context: ExecutionContext) -> PauseReason | None:
        """Which pause this write takes; None for a validated reversible write from the person, or one the
        approval mode waives."""

        return self._reason(prepared.capability, prepared.args, context, prepared.warnings, prepared.card)

    async def ask_person(self, prepared: Prepared, context: ExecutionContext, *,
                         timeout_s: float = constants.PAUSE_WAIT_S) -> tuple[Approval | None, PauseState]:
        """Show the card on the person-only surface and wait for the answer."""

        record: PauseRecord = await self.desk.ask(prepared.card, task_id=context.task_id, node_id=context.node_id)
        record, _ = await self.desk.wait(record.id, timeout_s=timeout_s)
        state = record.resolve(self.clock.now()).state
        if state is not PauseState.APPROVED:
            return None, state
        approval = await self.desk.approval(record.id, operation=prepared.operation, intent_id=prepared.intent_id,
                                            bound=prepared.bound)
        return approval, state

    # -- commit ------------------------------------------------------------------

    async def commit(self, prepared: PreparedWrite, approval: Approval, context: ExecutionContext) -> CommitResult:
        """Send the approved write once, then read it back."""

        if not isinstance(prepared, Prepared):
            return CommitResult(WriteState.FAILED, detail="nothing sent: not prepared by this writer")
        if approval.intent.card == f"goal_{context.task_id}":  # no card: allowed only if none is needed
            return await self.commit_unprompted(prepared, context)
        try:
            record = await self.desk.check(approval, card=prepared.card, operation=prepared.operation,
                                           intent_id=prepared.intent_id, bound=prepared.bound,
                                           task_id=context.task_id)
        except ApprovalError as error:
            prior = await self.ledger.store.effect_by_intent(prepared.intent_id)
            if prior is not None and prior.state is not EffectState.FAILED:
                return await self._result(prior, "already sent; not sent again")
            return CommitResult(WriteState.PREPARED, detail=f"nothing sent: {error.reason}")
        return await self._commit(prepared, context, approval, lambda: self.desk.consume(record.id))

    async def commit_unprompted(self, prepared: Prepared, context: ExecutionContext) -> CommitResult:
        """A validated reversible write from the person's own goal runs without a card (BUILD)."""

        if self.needs_pause(prepared, context) is not None:
            return CommitResult(WriteState.PREPARED, detail="nothing sent: this needs your approval")
        return await self._commit(prepared, context, None, None)

    async def _commit(self, item: Prepared, context: ExecutionContext, approval: Approval | None,
                      consume: Callable[[], Awaitable[bool]] | None) -> CommitResult:
        capability, args, iid, task = item.capability, item.args, item.intent_id, context.task_id
        account = item.account
        assert account is not None
        if not context.attended and capability.side_effect in _PERSON_PRESENT:
            return CommitResult(WriteState.PREPARED,
                                detail="nothing sent: nothing pays or deletes while you are away; waiting for you")
        prior = await self.ledger.store.effect_by_intent(iid)
        if prior is not None and prior.state is not EffectState.FAILED:
            return await self._result(prior, "already sent; not sent again")
        try:
            await self._acquire(account, context, iid)
        except AccountBusy as error:
            return CommitResult(WriteState.PREPARED, detail=f"nothing sent: {error.reason}")
        # Every bound value read again (§15.8 rule 8).
        try:
            fresh = await self.quoter.quote(capability, args, context)
        except Exception as error:  # any failure to read means nothing is sent
            return CommitResult(WriteState.PREPARED, detail=f"nothing sent: could not recheck the values ({error})"[:500])
        for record in fresh.evidence:
            await self._keep(task, record)
        lost: list[str] = []
        changes = self._changes(item, fresh, approval, lost)
        visible = {n: v for n, v in bound_args(args).items() if args[n].handle is None}
        broken = await self._limits(task, context, expected_fields(visible, _quoted(fresh)))
        if changes or broken:
            # Only a value that can still be read, and is within the person's limits, can be shown again.
            return CommitResult(WriteState.PREPARED, detail=("nothing sent: " + "; ".join([*changes, *broken]))[:1000],
                                changed=() if lost or broken else tuple(changes))
        # The duplicate check reads the site now (§14.7 "Commit").
        fence = await self.fence(account) if self.fence is not None else None
        before = await self._listing(capability, args, context)
        if before is not None:
            if not before.ok:
                return CommitResult(WriteState.PREPARED, detail=("nothing sent: the site's records cannot be read to "
                                                                 f"rule out a duplicate ({before.detail})")[:500])
            seen = item.baseline.keys() if item.baseline is not None and item.baseline.ok else None
            done = self._find(item, before, before_keys=seen)
            if done.kind in ("found", "duplicated") and done.record is not None and (
                    capability.op_key.verb not in _CREATING
                    or self._like(expected_fields(visible, _quoted(fresh)), done.record)):
                return await self._done_elsewhere(item, context, done)
        act = self._act(capability, args, context, approval=approval)
        decision = self.policy.check_act(act, waived=self.policy.waives(
            capability, validated=act.validated, args=args, card=item.card))
        if decision.outcome != "allow":
            state = WriteState.PREPARED if decision.outcome == "pause" else WriteState.FAILED
            return CommitResult(state, detail=f"nothing sent: {decision.reason}")
        if consume is not None and not await consume():
            return CommitResult(WriteState.PREPARED, detail="nothing sent: this approval was already used")
        try:
            await self._record(task, context, capability, f"ev_{iid}_send", verb="commit", args=args,
                               value=self._send_note(item, task, before))
        except Exception as error:  # without it a crash could not be reconciled
            return CommitResult(WriteState.FAILED, detail=f"nothing sent: {error}"[:500])
        entry = self.ledger.entry(capability, iid, item.undo)
        try:
            await self.ledger.begin(account, task, entry, fence=fence)
        except AlreadySent as error:
            return await self._result(error.entry, "already sent; not sent again")
        except Exception as error:  # the write-ahead failed, so nothing may be sent
            return CommitResult(WriteState.FAILED, detail=f"nothing sent: {error}"[:500])
        gate = context.gate
        try:
            requests = await self.sender.expected(item, context)
            if requests is not None:
                if gate is None:
                    raise WriteRefused("no commit gate is attached, so nothing can be sent")
                gate.expect(iid, [self._until(r, approval) for r in requests])
        except Exception as error:  # nothing left yet
            await self.ledger.settle(task, entry, EffectState.FAILED)
            await self._let_go(account, task, iid)
            return CommitResult(WriteState.FAILED, detail=f"nothing sent: {error}"[:500])
        try:
            result = await self.sender.send(item, self._commit_context(context, approval, iid))
        except Exception as error:  # an unknown outcome is never assumed away
            logger.warning("commit %s raised %s", iid, error)
            result = SendResult(Delivery.UNKNOWN, f"{type(error).__name__}: {error}"[:300])
        finally:
            if gate is not None and requests is not None:
                gate.clear(iid)
        return await self._after_send(item, context, entry, result, before)

    def _changes(self, item: Prepared, fresh: Quote, approval: Approval | None,
                 lost: list[str] | None = None) -> list[str]:
        """Every bound value now against what was approved; empty means send.

        ``lost`` collects the problems a new card could not show: what can no longer be read.
        """

        current = _quoted(fresh)
        rechecked = {f"arg.{name}": value for name, value in bound_args(item.args).items()}
        rechecked.update({name: value for name, value in current.items()
                          if any(v.name == name for v in item.bound)})
        lost = [] if lost is None else lost
        problems: list[str] = []
        for value in item.bound:
            name = value.name or ""
            if name not in rechecked:
                lost.append(f"{name} is no longer shown")
                problems.append(lost[-1])
            elif jsonable(value.value) != rechecked[name]:
                problems.append(f"{name} is now {rechecked[name]} (you approved {jsonable(value.value)})")
        if approval is not None:
            decision = commit_decision(approval, self.clock.now(), rechecked)
            if not decision.allowed and not problems:
                lost += list(decision.reasons)
                problems += lost
        appeared = sorted(set(current) - {v.name for v in item.bound})
        if appeared:
            problems.append(f"the site now shows {', '.join(appeared)}, which the card did not")
        if item.quote.basket is not None:
            if fresh.basket is None:
                lost.append("the basket can no longer be read")
                problems.append(lost[-1])
            else:
                problems += [d.detail for d in compare(item.quote.basket, fresh.basket)]
        return problems

    async def _after_send(self, item: Prepared, context: ExecutionContext, entry: EffectEntry, result: SendResult,
                          before: Listing | None) -> CommitResult:
        task, iid = context.task_id, item.intent_id
        account = item.account
        assert account is not None
        if result.evidence is not None:
            await self._keep(task, result.evidence)
        if result.delivery is Delivery.NOT_SENT:
            await self.ledger.settle(task, entry, EffectState.FAILED)
            await self._let_go(account, task, iid)
            return CommitResult(WriteState.FAILED, result.evidence, f"nothing sent: {result.detail}")
        seen = before.keys() if before is not None and before.ok else None
        after, found = await self._read_back(item, context, seen, result)
        state, detail, read_back = await self._judge(item, context, result, after, found)
        record_id = found.record.key if found is not None and found.record is not None else result.record_id
        undo = item.undo
        if state in (EffectState.CONFIRMED, EffectState.MISMATCH):
            undo = await self._invert(item.capability, undo, record_id, context)
        settled = self.ledger.entry(item.capability, iid, undo, record_id=record_id, state=state,
                                    read_back=read_back).evolve(at=entry.at)
        try:
            await self.ledger.store.put_effect(task, settled)
        except ValueError as error:  # another process settled it first; report what the ledger holds
            logger.warning("effect %s not updated: %s", iid, error)
            current = await self.ledger.store.effect_by_intent(iid)
            if current is not None:
                await self._let_go(account, task, iid)
                return await self._result(current)
        learn = getattr(self.sender, "confirmed", None)  # a sender may keep how a confirmed write was done
        if learn is not None and state is EffectState.CONFIRMED:
            await learn(item)
        # Held "from first prepare to confirm": an unsettled write warns the next card instead of blocking it.
        await self._let_go(account, task, iid)
        if self.events is not None:
            await self.events.emit(Event(EventType.STEP, self.clock.now(), task, context.node_id,
                                         f"{item.capability.name}: {_SAYS[_STATE_OF[state]]}", {"intent": iid}))
        evidence = await self.evidence.get_evidence(read_back) if read_back else result.evidence
        return CommitResult(_STATE_OF[state], evidence, detail)

    async def _read_back(self, item: Prepared, context: ExecutionContext, seen: frozenset[str] | None,
                         result: SendResult) -> tuple[Listing | None, Found | None]:
        after: Listing | None = None
        found: Found | None = None
        for delay in self.settle_reads_s:
            if delay:
                await self.clock.sleep(delay)
            after = await self._listing(item.capability, item.args, context)
            if after is None:
                break
            if after.ok:
                found = self._find(item, after, before_keys=seen, record_id=result.record_id,
                                   accepted=result.delivery is Delivery.ACCEPTED)
                if found.kind in ("found", "mismatch", "duplicated"):
                    break
        return after, found

    async def _judge(self, item: Prepared, context: ExecutionContext, result: SendResult, after: Listing | None,
                     found: Found | None) -> tuple[EffectState, str, str | None]:
        if found is not None and found.kind in ("found", "mismatch", "duplicated") and found.record is not None:
            read_back = await self._record(
                context.task_id, context, item.capability, f"ev_{item.intent_id}_confirm", verb="confirm", args={},
                value={"record": found.record.key, "fields": dict(found.record.fields), "detail": found.detail},
                source=self._source(after))
            if found.kind == "found":
                note = " (the site reported an error, but the record exists)" \
                    if result.delivery is Delivery.REJECTED else ""
                return EffectState.CONFIRMED, "confirmed by reading it back" + note, read_back
            return EffectState.MISMATCH, found.detail, read_back
        if result.delivery is Delivery.REJECTED:
            return EffectState.FAILED, result.detail, None
        if after is None and isinstance(item.capability.binding, WebMcpBinding):
            # SCH-43: a page tool's reply is never proof; only the site's page, loaded again, can show it.
            if await self._page_verdict(item, context, reload=True) is Verdict.PASSED:
                read_back = await self._record(
                    context.task_id, context, item.capability, f"ev_{item.intent_id}_confirm", verb="confirm",
                    args={}, value={"shown": "the site's page shows it"})
                return EffectState.CONFIRMED, "confirmed on the site's page", read_back
            return EffectState.UNCONFIRMED, f"{result.detail}, but the site shows nothing to check that against", None
        if after is None:  # the site keeps no record that can be read
            verdict = result.verdict if result.verdict is not Verdict.UNSURE else await self._page_verdict(item, context)
            if result.delivery is Delivery.ACCEPTED and verdict is Verdict.PASSED:
                read_back = await self._record(
                    context.task_id, context, item.capability, f"ev_{item.intent_id}_confirm", verb="confirm",
                    args={}, value={"response": dict(result.values), "record": result.record_id})
                return EffectState.CONFIRMED, "confirmed by the site's response; it keeps no record to read", read_back
            return EffectState.UNCONFIRMED, f"{result.detail}; the site shows no record to check it", None
        if not after.ok:
            return EffectState.UNCONFIRMED, f"{result.detail}; reading it back failed: {after.detail}", None
        if result.delivery is Delivery.ACCEPTED and result.verdict is Verdict.PASSED and result.record_id \
                and item.capability.op_key.verb in _CREATING and isinstance(item.capability.binding, FormBinding) \
                and not _lists_records(after, result.record_id):
            # The page read back lists nothing of this kind: the site's reply to its own form, naming the new
            # record, is the proof. A page tool's reply never is (SCH-43).
            read_back = await self._record(
                context.task_id, context, item.capability, f"ev_{item.intent_id}_confirm", verb="confirm",
                args={}, value={"response": dict(result.values), "record": result.record_id})
            return EffectState.CONFIRMED, "confirmed by the site's response; no list of them to read", read_back
        why = f" ({found.detail})" if found is not None and found.detail else ""
        return EffectState.UNCONFIRMED, f"{result.detail}; the site does not show it yet{why}: check before retrying", None

    async def _page_verdict(self, item: Prepared, context: ExecutionContext, *, reload: bool = False) -> Verdict:
        capability = item.capability
        expect = next((e for e in [capability.expected, *(c.expect for c in capability.post)]
                       if e is not None and e.exact_parts() and e.response is None), None)
        if context.page is None or expect is None:
            return Verdict.UNSURE
        if reload:  # what page code drew on the page it ran in proves nothing
            await context.page.goto(await context.page.url())
        return (await context.page.check(expect)).verdict

    async def _done_elsewhere(self, item: Prepared, context: ExecutionContext, done: Found) -> CommitResult:
        """The record appeared since prepare: the person or another task did it. Send nothing."""

        assert done.record is not None and item.account is not None
        read_back = await self._record(context.task_id, context, item.capability, f"ev_{item.intent_id}_confirm",
                                       verb="confirm", args={},
                                       value={"record": done.record.key, "fields": dict(done.record.fields)})
        # Not sent by Hydra, so it records no cancel: nothing the person or another task did is undone.
        entry = self.ledger.entry(item.capability, item.intent_id, Undo(None), state=EffectState.CONFIRMED,
                                  read_back=read_back)
        await self.ledger.store.put_effect(context.task_id, entry)
        await self._let_go(item.account, context.task_id, item.intent_id)
        return CommitResult(WriteState.CONFIRMED, await self.evidence.get_evidence(read_back),
                            "nothing sent: the site already shows it (done by you or elsewhere)")

    # -- confirm and reconcile ----------------------------------------------------

    async def confirm(self, prepared: PreparedWrite, context: ExecutionContext) -> CommitResult:
        """What the site shows for this write now. Reads only."""

        entry = await self.ledger.store.effect_by_intent(prepared.intent_id)
        if entry is None:
            return CommitResult(WriteState.PREPARED, detail="nothing was sent")
        if entry.state in UNSETTLED:
            entry = await self._reconcile(context.task_id, entry, context, signing_in=True)
            if entry.state not in UNSETTLED and isinstance(prepared, Prepared) and prepared.account is not None:
                await self._let_go(prepared.account, context.task_id, prepared.intent_id)
        return await self._result(entry)

    async def reconcile(self, task_id: str, context: ExecutionContext) -> list[EffectEntry]:
        """After a crash or resume: read back every unsettled commit of a task. Never sends."""

        return [await self._reconcile(task_id, entry, context)
                for entry in await self.ledger.store.effects(task_id)]

    async def _reconcile(self, task_id: str, entry: EffectEntry, context: ExecutionContext, *,
                         signing_in: bool = False) -> EffectEntry:
        """``signing_in``: a sign-in wall is raised, so the person can sign in and the site is read again."""
        if entry.state not in UNSETTLED:
            return entry
        note = await self._sent(entry.intent_id)
        capability = None
        if note is not None and self.commands is not None:
            capability = await self.commands.get_capability(str(note.get("capability")))
        if note is None or capability is None or self.readback is None:
            return await self.ledger.settle(task_id, entry, EffectState.UNCONFIRMED)
        args = {name: BoundArg(value, SourcePolicy(note["sources"].get(name, "goal")))
                for name, value in note["args"].items()}
        args.update({name: BoundArg(None, SourcePolicy(source), handle=handle)
                     for name, handle, source in note.get("secrets", ())})
        listing = await self._listing(capability, args, context, preparing=signing_in)
        if listing is None or not listing.ok:
            return await self.ledger.settle(task_id, entry, EffectState.UNCONFIRMED)
        seen = frozenset(note["baseline"]) if note.get("baseline") is not None else None
        found = find(capability.op_key.verb, note["expected"], seen, listing, target=note.get("target"),
                     target_name=note.get("target_name"))
        if found.kind in ("found", "mismatch", "duplicated") and found.record is not None:
            read_back = await self._record(
                task_id, context, capability, f"ev_{entry.intent_id}_confirm", verb="confirm", args={},
                value={"record": found.record.key, "fields": dict(found.record.fields), "detail": found.detail})
            inverse = entry.inverse
            record = LiteralValue(value=found.record.key, policy=SourcePolicy.PAGE_OPTION)
            if inverse is not None:
                inverse = inverse.evolve(args={k: record if isinstance(v, VarRef) else v
                                               for k, v in inverse.args.items()})
            elif note.get("undo") is not None:  # its record's cancel button was not there before the send
                undo = await self._invert(capability, await self._undo_from(note["undo"]), found.record.key, context)
                if undo.capability is not None and undo.id_param is not None:
                    inverse = CapabilityCall(name="undo", capability=undo.capability.id, args={undo.id_param: record})
            state = EffectState.CONFIRMED if found.kind == "found" else EffectState.MISMATCH
            settled = entry.evolve(state=state, read_back=read_back, inverse=inverse, cannot_undo=inverse is None)
            await self.ledger.store.put_effect(task_id, settled)
            return settled
        age = self.clock.now() - datetime.fromisoformat(note["sent_at"])
        if found.kind == "not_found" and listing.complete and age.total_seconds() >= self.late_commit_s:
            # Long past any late commit and absent from the whole list: it did not happen.
            return await self.ledger.settle(task_id, entry, EffectState.FAILED)
        return await self.ledger.settle(task_id, entry, EffectState.UNCONFIRMED)

    async def abandon(self, prepared: PreparedWrite, context: ExecutionContext, *,
                      declined: bool = False) -> CommitResult:
        """The person said no, or the task drops the write: nothing is sent and the account is freed."""

        if isinstance(prepared, Prepared) and prepared.account is not None:
            await self._let_go(prepared.account, context.task_id, prepared.intent_id)
        if declined:
            return CommitResult(WriteState.DECLINED, detail="you declined; nothing sent")
        return CommitResult(WriteState.PREPARED, detail="not sent")

    # -- helpers -------------------------------------------------------------------

    def _act(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext, *,
             approval: Approval | None) -> ActRequest:
        binding = capability.binding
        url = getattr(binding, "url", None) or getattr(binding, "endpoint", None) \
            or getattr(binding, "origin", None) or getattr(binding, "action", None)
        origin = origin_of(url.replace("{", "").replace("}", "")) if url else f"https://{capability.site}"
        sets = self.origins.origins(context.task_id) if self.origins is not None else None
        read, write = sets if sets is not None else (capability.request_origins() | {origin},) * 2
        validated = (capability.validation.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED)
                     and capability.validation.offer_level(self.clock.now()) is OfferLevel.VALIDATED)
        values = tuple(ValueProvenance(name, arg.source, arg.evidence) for name, arg in args.items())
        return ActRequest(task_id=context.task_id, side_effect=capability.side_effect, target_origin=origin,
                          asked_by=context.asked_by, capability_id=capability.id, values=values, approval=approval,
                          validated=validated, read_origins=read, write_origins=write)

    def _reason(self, capability: Capability, args: Mapping[str, BoundArg], context: ExecutionContext,
                warnings: tuple[str, ...], card: PauseCard | None = None) -> PauseReason | None:
        act = self._act(capability, args, context, approval=None)
        waived = self.policy.waives(capability, validated=act.validated, args=args, card=card)
        decision = self.policy.check_act(act, waived=waived)
        if decision.outcome == "pause" and decision.pause is not None:
            return decision.pause
        declared = None if waived else self.policy.pause_for(capability, validated=act.validated,
                                                             asked_by=context.asked_by)
        if declared is not None:
            return declared
        if warnings or not waived and (capability.side_effect is not SideEffect.REVERSIBLE or any(
                a.source is SourcePolicy.MODEL_CHOICE for a in args.values())):
            return PauseReason.UNVALIDATED_ACT
        return None

    @staticmethod
    def _like(shown: Mapping[str, Any], record: Any) -> bool:
        comparison = compare_fields(shown, record)
        return len(comparison.matched) >= 2 and not comparison.mismatched

    def _find(self, item: Prepared, after: Listing, *, before_keys: frozenset[str] | None,
              record_id: str | None = None, accepted: bool = False) -> Found:
        visible = {n: v for n, v in bound_args(item.args).items() if item.args[n].handle is None}
        name, target = target_id(visible, item.capability.op_key.entity)
        previous = next((r.fields for r in item.baseline.records if r.key == target), None) \
            if item.baseline is not None and item.baseline.ok else None
        return find(item.capability.op_key.verb, expected_fields(visible, _quoted(item.quote)), before_keys, after,
                    record_id=record_id, accepted=accepted, target=target, target_name=name,
                    previous=previous or None)

    @staticmethod
    def _previous(capability: Capability, args: Mapping[str, BoundArg],
                  baseline: Listing | None) -> dict[str, Any]:
        """The fields of the record a write acts on, as they were before the send."""

        if baseline is None or not baseline.ok:
            return {}
        visible = {n: v for n, v in bound_args(args).items() if args[n].handle is None}
        _, target = target_id(visible, capability.op_key.entity)
        return {r.key: dict(r.fields) for r in baseline.records if r.key == target}

    def _send_note(self, item: Prepared, task_id: str, before: Listing | None) -> dict[str, Any]:
        """What a later read-back needs, recorded before the send so a crash loses nothing."""

        args = bound_args(item.args)
        visible = {n: v for n, v in args.items() if item.args[n].handle is None}
        name, target = target_id(visible, item.capability.op_key.entity)
        # A secret is listed, never keyed by its name: stored records redact whatever stands under "password".
        return {"task": task_id, "capability": item.capability.id, "args": visible,
                "secrets": [[n, a.handle, a.source.value] for n, a in sorted(item.args.items()) if a.handle],
                "sources": {n: a.source.value for n, a in item.args.items() if not a.handle},
                "expected": expected_fields(visible, _quoted(item.quote)),
                "baseline": sorted(before.keys()) if before is not None and before.ok else None,
                "target": target, "target_name": name, "sent_at": self.clock.now().isoformat(),
                "undo": _undo_record(item.undo)}

    async def _sent(self, intent: str) -> dict[str, Any] | None:
        return await self._latest(f"ev_{intent}_send")

    async def _latest(self, prefix: str) -> dict[str, Any] | None:
        """The newest of this writer's numbered records."""

        found: Evidence | None = None
        number = 1
        while (record := await self.evidence.get_evidence(f"{prefix}_{number}")) is not None:
            found, number = record, number + 1
        return None if found is None else thaw_json(found.observed.value)

    async def _earlier(self, capability: Capability, context: ExecutionContext, iid: str) -> list[str]:
        """Recent sends of the same operation: settle them first, then say so on the card."""

        now = self.clock.now()
        notes: list[str] = []
        for entry in await self.ledger.store.effects_for_operation(capability.op_key, since=now - _DUPLICATE_LOOKBACK):
            if entry.intent_id == iid:
                continue
            # A fresh "attempting" may be in flight elsewhere: only an orphaned or settled-as-unsure one is read.
            orphaned = (entry.state is EffectState.ATTEMPTING
                        and (now - entry.at).total_seconds() >= self.late_commit_s)
            if entry.state is EffectState.UNCONFIRMED or orphaned:
                note = await self._sent(entry.intent_id)
                if note is not None:
                    entry = await self._reconcile(str(note["task"]), entry, context)
            if entry.state in UNSETTLED:
                notes.append(f"a {capability.name} sent at {entry.at:%H:%M} UTC is still unconfirmed: "
                             "check the site before approving")
            elif entry.state in (EffectState.CONFIRMED, EffectState.MISMATCH) and now - entry.at <= _RECENT:
                notes.append(f"a {capability.name} was already done at {entry.at:%H:%M} UTC")
        return notes

    async def _limits(self, task: str, context: ExecutionContext, shown: Mapping[str, Any]) -> list[str]:
        stored = await self.ledger.store.constraints(task)
        merged = {c.id: c for c in (*stored.constraints, *context.constraints.constraints)}
        return list(violations(tuple(merged.values()), shown))

    async def _goal(self, task: str) -> str | None:
        record = await self.tasks.get_task(task) if self.tasks is not None else None
        return record.goal if record is not None else None

    async def _listing(self, capability: Capability, args: Mapping[str, BoundArg],
                       context: ExecutionContext, *, preparing: bool = False) -> Listing | None:
        if self.readback is None:
            return None
        try:
            listing = await self.readback.listing(capability, args, context)
        except Exception as error:  # a failed read is a result, not a crash
            if preparing and isinstance(error, NeedsSignIn):  # the person can sign in, then it is read
                raise
            logger.warning("read-back for %s failed: %s", capability.name, error)
            return Listing(ok=False, detail=f"{type(error).__name__}: {error}"[:300])
        if listing is not None:
            for record in listing.evidence:
                await self._keep(context.task_id, record)
        return listing

    async def _keep(self, task_id: str, record: Evidence) -> None:
        if await self.evidence.get_evidence(record.id) is None:
            await self.evidence.append_evidence(task_id, record)

    async def _record(self, task_id: str, context: ExecutionContext, capability: Capability, name: str, *, verb: str,
                      args: Mapping[str, BoundArg], value: Any, source: SourceRef | None = None) -> str:
        number = 1
        while await self.evidence.get_evidence(f"{name}_{number}") is not None:
            number += 1
        now = self.clock.now()
        sources = tuple(ArgSource(name=n, source=a.source, value=jsonable(a.value) if a.handle is None else None,
                                  evidence=a.evidence, handle=a.handle) for n, a in args.items())
        record = Evidence(id=f"{name}_{number}", node=context.node_id, step=context.step, at=now, read_at=now,
                          rung=capability.rung, capability=capability.id,
                          action=ActionSummary(verb=verb, description=capability.name, args=sources),
                          observed=Observation(kind="value", value=jsonable(value)), source=source or SourceRef())
        await self.evidence.append_evidence(task_id, record)
        return record.id

    @staticmethod
    def _source(listing: Listing | None) -> SourceRef | None:
        """Where the read-back came from, so a confirmed value can be traced to the site."""

        return listing.evidence[0].source if listing is not None and listing.evidence else None

    async def _result(self, entry: EffectEntry, detail: str = "") -> CommitResult:
        state = _STATE_OF[entry.state]
        evidence = await self.evidence.get_evidence(entry.read_back) if entry.read_back else None
        return CommitResult(state, evidence, detail or ("undone" if entry.state is EffectState.UNDONE else _SAYS[state]))

    def _until(self, request: ExpectedRequest, approval: Approval | None) -> ExpectedRequest:
        if isinstance(request, GuardedRequest) and request.expires_at is None:
            closes = self.clock.now() + _SEND_WINDOW
            return replace(request, expires_at=min(closes, approval.intent.expires) if approval else closes)
        return request

    @staticmethod
    def _commit_context(context: ExecutionContext, approval: Approval | None, iid: str) -> CommitContext:
        shared = {f.name: getattr(context, f.name) for f in fields(ExecutionContext)}
        return CommitContext(**shared, approval=approval, intent_id=iid)

    async def _acquire(self, account: AccountRef, context: ExecutionContext, iid: str) -> None:
        """One writer per account, held from first prepare to confirm (§13.8.3)."""

        cap = self.lease_wait_s if context.attended else max(self.lease_wait_s, constants.LEASE_WAIT_UNATTENDED_S)
        deadline = self.clock.monotonic() + cap
        told = False
        if (context.task_id, account) not in self._holds:
            holder = await self.leases.holder(account)
            if holder is not None and holder.task == context.task_id and holder.state is LeaseState.HELD:
                self._hosts.add((context.task_id, account))
        while await self.leases.try_acquire(account, context.task_id, attended=context.attended) is None:
            left = deadline - self.clock.monotonic()
            if left <= 0:
                raise AccountBusy(account.site, await self.leases.holder(account))
            if not told and self.events is not None:
                await self.events.emit(Event(EventType.WAIT, self.clock.now(), context.task_id, context.node_id,
                                             f"waiting for the account on {account.site}"))
                told = True
            await self.clock.sleep(min(_LEASE_POLL_S, left))
        self._holds.setdefault((context.task_id, account), set()).add(iid)

    async def _let_go(self, account: AccountRef, task_id: str, iid: str) -> None:
        holds = self._holds.get((task_id, account))
        if holds is None:
            return
        holds.discard(iid)
        if holds:
            return
        del self._holds[(task_id, account)]
        if (task_id, account) in self._hosts:
            self._hosts.discard((task_id, account))
            return
        try:
            await self.leases.release(account, task_id)
        except Exception as error:  # a commit in flight keeps it, or it already lapsed
            logger.info("lease on %s not released: %s", account.site, error)

    async def confirmed_values(self, task_id: str) -> list[TimedValue]:
        """What the read-back of each confirmed write showed (SAF-130)."""

        values: list[TimedValue] = []
        for entry in await self.ledger.store.effects(task_id):
            if entry.read_back is None:
                continue
            record = await self.evidence.get_evidence(entry.read_back)
            shown = thaw_json(record.observed.value) if record is not None else None
            fields_read = shown.get("fields") if isinstance(shown, dict) else None
            if record is None or not isinstance(fields_read, dict):
                continue
            for name, value in sorted(fields_read.items()):
                values.append(TimedValue(name=f"{entry.operation.entity}.{name}", value=value,
                                         class_=_class_of(name), read_at=record.read_at or record.at,
                                         evidence=record.id))
        return values


def _class_of(name: str) -> FreshnessClass:
    lowered = name.lower()
    if any(w in lowered for w in ("price", "total", "amount", "fee")):
        return FreshnessClass.PRICE
    if any(w in lowered for w in ("date", "time", "slot")):
        return FreshnessClass.SCHEDULE
    return FreshnessClass.BALANCE_STATUS


def _lists_records(listing: Listing, record: str) -> bool:
    """Whether the listing shows any record named like ``record`` (the same prefix and a number)."""

    prefix = re.match(r"[A-Za-z]*[-_]?", record)
    if prefix is None or not prefix[0]:
        return bool(listing.records)
    named = re.compile(rf"(?<![A-Za-z0-9]){re.escape(prefix[0])}[A-Za-z]?\d{{3,}}")
    return any(named.search(str(v)) for r in listing.records for v in (r.key, *r.fields.values()))
