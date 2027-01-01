"""The write protocol the spine drives (§14.7): lease, prepare, pause, commit once, confirm.

Why here and not in the executor: a commit may happen only behind the person's
answer (or, for a validated reversible write from their own goal, under it), at
most once per intent, and never again without first reading the site back. The
effect ledger and the journal record the attempt before anything is sent, so a
resume or a restart reconciles instead of repeating.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from ..ports import (SIGNED_OUT, ActRequest, BoundArg, CommitResult, EgressRefused, EventType, ExecutionContext,
                     PreparedWrite, SignInRequired, ValueProvenance)
from ..schema import (AccountRef, Approval, CardLine, Capability, DescriptorState, EffectEntry, EffectState,
                      Evidence, IllegalTransition, Intent, KernelUnit, NodeStatus, OfferLevel, OperationKey, Outcome,
                      PauseAnswer, PauseCard, PauseReason, PauseRecord, PauseState, SideEffect, SourcePolicy,
                      TaskState, TimedValue, WriteOutcome, WriteState, WallKind, WallRecord, constants, jsonable,
                      site_key)
from .ask import answer_for, open_card
from .context import approve, checkpoint, context_for, emit, identity_of, keep_evidence, origins_of
from .interfaces import Meter, SpineConfig, SpineDeps
from .journal import prepared_from, prepared_record
from .pauses import Pauses
from .recovery import Commands, Unreachable
from .state import Cancelled, RunState, Suspended
from .values import digest

logger = logging.getLogger("hydra_aci.core.spine")


@dataclass(frozen=True)
class WriteDone:
    state: WriteState
    intent_id: str = ""
    detail: str = ""
    evidence: str | None = None


@dataclass(frozen=True)
class Made:
    """A prepared write, and what deciding it found: whether it must ask, and what the card adds."""

    prepared: PreparedWrite
    reason: PauseReason | None  # None: the person's goal is enough for this validated reversible write
    earlier: tuple[EffectEntry, ...] = ()  # the same operation sent before
    over: str | None = None  # a total above the person's limit that does not forbid it


def is_validated(capability: Capability, now: datetime) -> bool:
    record = capability.validation
    return (record.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED)
            and record.offer_level(now) is OfferLevel.VALIDATED)


#: Words that make a stated limit cover the whole price, or say what to do above it.
_ASK_AGAIN = 3  # ours: cards shown again for changed values before the run gives up
_WHOLE_PRICE = re.compile(r"(?<![a-z])(?:including|incl\.?|in total|total|altogether|all in|delivered|"
                          r"(?:buy|order|book|pay) nothing)(?![a-z])", re.IGNORECASE)


def over_limit(goal: str, inputs: Mapping[str, object], prepared: PreparedWrite) -> tuple[str, bool] | None:
    """A prepared total above the person's stated maximum: what to tell them, and whether it forbids the write.

    Why two answers: "at most CHF 45 including delivery" is a limit on this total, so nothing is sent; "no
    more than CHF 60" may mean the item's price, so the person sees both figures on the card and decides.
    """

    def plain(name: str) -> object:
        value = inputs.get(name)
        return getattr(value, "value", value)

    limit = plain("max_price")
    total = next((v.value for v in prepared.bound if v.name == "total"), None)
    if not isinstance(limit, (int, float)) or not isinstance(total, Mapping):
        return None
    amount, currency = total.get("amount"), str(total.get("currency") or "")
    stated = str(plain("currency") or currency)
    if not isinstance(amount, (int, float)):
        return None
    if currency and stated != currency:
        return f"the total is in {currency} and your limit of {stated} {limit:g} cannot be compared", False
    if amount <= limit:
        return None
    return f"the total {currency} {amount:.2f} is above your limit of {stated} {limit:g}", bool(_WHOLE_PRICE.search(goal))


def _turned_away(key: str, done: WriteDone) -> bool:
    """A send the sign-in wall turned away before doing anything, not yet tried again."""

    return done.state is WriteState.FAILED and SIGNED_OUT in done.detail and not key.endswith("#again")


def _named(values: Sequence[TimedValue]) -> tuple[TimedValue, ...]:
    seen: dict[str, TimedValue] = {}
    for value in values:
        if value.name:
            seen.setdefault(value.name, value)
    return tuple(seen.values())


def approval_of(record: PauseRecord, answer: PauseAnswer, operation: OperationKey, intent: str,
                bound: Sequence[TimedValue]) -> Approval:
    """The person's recorded yes, bound to every value of what it approved."""

    return Approval(intent=Intent(card=record.id, operation=operation, intent_id=intent, bound=_named(bound),
                                  expires=record.expires_at, answered_on=answer.device),
                    version_seen=answer.version_seen, given_at=answer.at)


class Writes:
    def __init__(self, deps: SpineDeps, config: SpineConfig, pauses: Pauses, commands: Commands | None = None) -> None:
        self.deps = deps
        self.config = config
        self.pauses = pauses
        self.commands = commands  # a sign-in asked for while preparing goes to the person like any other wall
        self.held: dict[str, set[AccountRef]] = {}  # task id -> leases held until the run ends
        self.prepared: dict[str, PreparedWrite] = {}  # intent id -> the filled write (same process)

    # --- entry ---------------------------------------------------------------

    async def perform(self, state: RunState, key: str, node_id: str, meter: Meter, capability: Capability,
                      args: Mapping[str, BoundArg]) -> WriteDone:
        entry = state.journal.get(key)
        if entry and entry.get("stage") == "done":  # replay: never committed again
            done = self._replayed(entry)
            if _turned_away(key, done):
                return await self.perform(state, f"{key}#again", node_id, meter, capability, args)
            state.writes[key] = self._outcome(done)
            return done
        if entry and entry.get("stage") in ("paused", "committing"):
            return await self._continue(state, key, node_id, meter, entry)
        made = await self._make(state, key, node_id, meter, capability, args)
        if isinstance(made, WriteDone):
            return made
        return await self.offer(state, key, node_id, meter, made)

    async def hold(self, state: RunState, key: str, node_id: str, meter: Meter, capability: Capability,
                   args: Mapping[str, BoundArg]) -> Made | WriteDone:
        """Prepare a write of an all-or-none goal without offering it; a later process prepares it again."""

        entry = state.journal.get(key)
        if entry and entry.get("stage") == "done":  # replayed as settled: a set's write is never retried alone
            done = self._replayed(entry)
            state.writes[key] = self._outcome(done)
            return done
        if entry and entry.get("stage") in ("paused", "committing"):  # offered alone before the stop
            return await self.perform(state, key, node_id, meter, capability, args)
        if entry and entry.get("sending"):  # its set is being sent: the transaction reads it back
            saved = self._saved(entry)
            if saved is None:
                return await self._finish(state, key, node_id, capability, self._unsaved(str(entry.get("intent_id"))))
            return Made(await self._restored(state, node_id, meter, saved), None)
        if entry and entry.get("stage") == "held":
            prepared = await self._again(state, key, node_id, meter, entry)
            if isinstance(prepared, WriteDone):
                return prepared
            context = await context_for(self.deps, state, node_id, meter, prepared.capability)
            return await self._assess(state, key, node_id, prepared, context)
        made = await self._make(state, key, node_id, meter, capability, args)
        if isinstance(made, Made):
            state.journal.record(key, kind="write", stage="held", intent_id=made.prepared.intent_id,
                                 capability=capability.id, prepared=prepared_record(made.prepared))
            await checkpoint(self.deps, state, node_id, key)
        return made

    @staticmethod
    def _replayed(entry: Mapping[str, object]) -> WriteDone:
        return WriteDone(WriteState(str(entry["write_state"])), str(entry.get("intent_id") or ""),
                         str(entry.get("detail") or ""), str(entry["evidence"]) if entry.get("evidence") else None)

    async def _restored(self, state: RunState, node_id: str, meter: Meter,
                        prepared: PreparedWrite) -> PreparedWrite:
        """A write whose set was being sent: restored if it can be, else as saved (read back, never sent)."""

        restore = getattr(self.deps.writer, "restore", None)
        if restore is None:
            return prepared
        context = await context_for(self.deps, state, node_id, meter, prepared.capability)
        try:
            restored: PreparedWrite = await restore(prepared, context)
        except (Suspended, Cancelled):
            raise
        except Exception as exc:  # the transaction reads it back, or sends nothing for it
            logger.warning("restoring %s failed: %s", prepared.capability.name, exc)
            return prepared
        self.prepared[restored.intent_id] = restored
        return restored

    async def _make(self, state: RunState, key: str, node_id: str, meter: Meter, capability: Capability,
                    args: Mapping[str, BoundArg]) -> Made | WriteDone:
        refusal = self._refusal(state, capability)
        if refusal:
            return await self._finish(state, key, node_id, capability, WriteDone(WriteState.FAILED, detail=refusal))
        repeat = self._confirmed_before(state, capability, args)
        if repeat is not None:  # a re-plan asked for the same write again: it already happened
            return await self._finish(state, key, node_id, capability, repeat)
        if self.deps.writer is None:
            return await self._finish(state, key, node_id, capability,
                                      WriteDone(WriteState.FAILED, detail="no write protocol is configured"))
        account = self.account(state, capability)
        if not await self.lease(state, node_id, meter, account):
            return await self._finish(state, key, node_id, capability, WriteDone(
                WriteState.FAILED, detail=f"the {account.site} account is in use by another task"))
        context = await context_for(self.deps, state, node_id, meter, capability)
        try:
            await self._allow_reads(state, capability, args)
            try:
                prepared = await self.deps.writer.prepare(capability, args, context)
            except SignInRequired as signin:
                if self.commands is None:
                    raise
                await self.commands.wall(state, key, node_id, meter, f"prepare {capability.name}", WallRecord(
                    site=site_key(signin.url), kind=WallKind.SIGN_IN, url=signin.url, at=self.deps.clock.now()))
                prepared = await self.deps.writer.prepare(capability, args, context)
        except (Suspended, Cancelled, Unreachable):
            raise
        except Exception as exc:  # prepare sends nothing: a failure here is safe to report
            return await self._finish(state, key, node_id, capability, WriteDone(
                WriteState.FAILED, detail=f"could not prepare {capability.name}: {type(exc).__name__}: {exc}"[:500]))
        self.prepared[prepared.intent_id] = prepared
        await emit(self.deps, state, EventType.STEP, f"prepared {capability.name} (not sent)", node=node_id,
                   intent=prepared.intent_id)
        return await self._assess(state, key, node_id, prepared, context)

    async def _assess(self, state: RunState, key: str, node_id: str, prepared: PreparedWrite,
                      context: ExecutionContext, *, changed: tuple[str, ...] = ()) -> Made | WriteDone:
        """Whether the prepared write may go ahead at all, and whether it asks the person first.

        ``changed`` values since the person's yes always ask again.
        """

        capability, args = prepared.capability, prepared.args
        now = self.deps.clock.now()
        validated = is_validated(capability, now)
        waived = self.deps.policy.waives(capability, validated=validated, args=args, card=prepared.card)
        reason = None if waived else self.deps.policy.pause_for(capability, validated=validated,
                                                                asked_by=state.options.asked_by)
        decision = self.deps.policy.check_act(
            self._act(state, capability, args, validated, origins_of(state, capability)), waived=waived)
        if decision.outcome == "refuse":
            return await self._finish(state, key, node_id, capability, WriteDone(
                WriteState.FAILED, prepared.intent_id, f"refused: {decision.reason}"))
        if decision.outcome == "pause":
            reason = reason or decision.pause
        needed = getattr(self.deps.writer, "needs_pause", None)  # what the prepared state adds
        if reason is None and needed is not None:
            reason = needed(prepared, context)
        earlier = await self._earlier(state, prepared)
        over = over_limit(state.goal, state.inputs, prepared)
        if over and over[1]:
            return await self._finish(state, key, node_id, capability, WriteDone(
                WriteState.FAILED, prepared.intent_id, f"{over[0]}; nothing was sent"))
        planned = state.required_pause.get(key)
        if waived and planned in (PauseReason.SEND, PauseReason.DESTRUCTIVE, PauseReason.IDENTITY):
            planned = None  # the check's class pause, which the person's approval mode waives
        reason = reason or planned  # otherwise a pause the plan asks for is never dropped
        if over:
            reason = reason or PauseReason.UNVALIDATED_ACT  # never sent without the person seeing both figures
        if reason is None and (changed or state.options.show_plan_before_write or not (
                waived or state.options.asked_by.is_person and capability.side_effect is SideEffect.REVERSIBLE and validated)):
            reason = PauseReason.UNVALIDATED_ACT  # else only a validated reversible write of the person's skips it
        return Made(prepared, reason, tuple(earlier), over[0] if over else None)

    async def offer(self, state: RunState, key: str, node_id: str, meter: Meter, made: Made, *,
                    changed: tuple[str, ...] = (), asked: int = 0) -> WriteDone:
        """Send a prepared write: under the person's goal, or behind their answer to its card."""

        prepared, capability = made.prepared, made.prepared.capability
        if state.dry_run:
            return await self._finish(state, key, node_id, capability, WriteDone(
                WriteState.PREPARED, prepared.intent_id, "dry run: prepared, never committed"))
        if made.reason is None:
            return await self._commit(state, key, node_id, meter, prepared, self._goal_approval(state, prepared), None)
        card = self._card(state, prepared, made.reason, made.earlier, prepared.args, meter)
        notes = [f"changed since your yes: {'; '.join(changed)}"[:2000]] if changed else []
        if made.over:
            notes.append(made.over)
        card = card.evolve(lines=(*card.lines, *(CardLine(label="check", value=note) for note in notes),
                                  *(CardLine(label=label, value=value) for label, value in
                                    state.card_notes.get(key, ()))))
        # What the person answers is what the commit is checked against.
        prepared = self.prepared[prepared.intent_id] = replace(prepared, card=card)
        pause_id = await open_card(self.pauses, state, f"{key}#changed{asked}" if asked else key, node_id, card)
        state.journal.record(key, kind="write", stage="paused", pause_id=pause_id, intent_id=prepared.intent_id,
                             capability=capability.id, prepared=prepared_record(prepared), asked=asked)
        if asked:  # or a crash now would resume at "committing", though nothing was sent
            await checkpoint(self.deps, state, node_id, key)
        return await self._await(state, key, node_id, meter, prepared, pause_id)

    async def _ask_again(self, state: RunState, key: str, node_id: str, meter: Meter, prepared: PreparedWrite,
                         result: CommitResult) -> WriteDone:
        """Values changed after the yes, so nothing was sent: prepare again and show old beside new (§14.7)."""

        asked = int((state.journal.get(key) or {}).get("asked", 0))
        reprepare = getattr(self.deps.writer, "reprepare", None)
        if reprepare is None or asked >= _ASK_AGAIN:
            return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                result.state, prepared.intent_id, result.detail))
        self._clear_gate(state, prepared.intent_id)
        context = await context_for(self.deps, state, node_id, meter, prepared.capability)
        try:
            fresh = await reprepare(prepared, context)
        except (Suspended, Cancelled, Unreachable):
            raise
        except Exception as exc:  # preparing sends nothing either
            return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                WriteState.FAILED, prepared.intent_id, f"{result.detail}; not prepared again: {exc}"[:500]))
        await emit(self.deps, state, EventType.STEP, f"{prepared.capability.name} changed since your yes: "
                   "nothing sent, asking again", node=node_id, intent=fresh.intent_id)
        self.prepared[fresh.intent_id] = fresh
        made = await self._assess(state, key, node_id, fresh, context, changed=result.changed)
        if isinstance(made, WriteDone):
            return made
        return await self.offer(state, key, node_id, meter, made, changed=result.changed, asked=asked + 1)

    async def _continue(self, state: RunState, key: str, node_id: str, meter: Meter,
                        entry: Mapping[str, object]) -> WriteDone:
        intent_id = str(entry.get("intent_id") or "")
        if entry.get("stage") == "committing":  # sent, or about to be: read back, never send again
            saved = self._saved(entry)
            if saved is None:
                return await self._finish(state, key, node_id, None, self._unsaved(intent_id))
            return await self._reconcile(state, key, node_id, meter, saved)
        prepared = await self._again(state, key, node_id, meter, entry)
        if isinstance(prepared, WriteDone):
            return prepared
        return await self._await(state, key, node_id, meter, prepared, str(entry["pause_id"]))

    def _saved(self, entry: Mapping[str, object]) -> PreparedWrite | None:
        intent_id = str(entry.get("intent_id") or "")
        prepared = self.prepared.get(intent_id)
        if prepared is None:
            record = entry.get("prepared")
            if not isinstance(record, Mapping):
                return None
            prepared = self.prepared[intent_id] = prepared_from(record)
        return prepared

    @staticmethod
    def _unsaved(intent_id: str) -> WriteDone:
        return WriteDone(WriteState.UNCONFIRMED, intent_id, "the prepared write was not saved; check the site")

    async def _again(self, state: RunState, key: str, node_id: str, meter: Meter,
                     entry: Mapping[str, object]) -> PreparedWrite | WriteDone:
        """A write prepared before, ready to send: restored after a stop, with its account leased again."""

        intent_id = str(entry.get("intent_id") or "")
        prepared = self._saved(entry)
        if prepared is None:
            return await self._finish(state, key, node_id, None, self._unsaved(intent_id))
        restore = getattr(self.deps.writer, "restore", None)
        if restore is not None:  # prepared by an earlier process
            context = await context_for(self.deps, state, node_id, meter, prepared.capability)
            try:
                prepared = self.prepared[intent_id] = await restore(prepared, context)
            except (Suspended, Cancelled):
                raise
            except Exception as exc:  # restoring sends nothing
                return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                    WriteState.FAILED, intent_id, f"nothing sent: {exc}"[:500]))
        if not await self.lease(state, node_id, meter, self.account(state, prepared.capability)):  # SPN-99
            return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                WriteState.FAILED, intent_id, "the account is in use by another task"))
        return prepared

    async def _allow_reads(self, state: RunState, capability: Capability, args: Mapping[str, BoundArg]) -> None:
        """The writer's own reads (price, records) are part of this write: let the policy run them."""

        reads = getattr(self.deps.writer, "reads", None)
        found = await reads(capability, args) if reads is not None else ()
        for read in found:
            state.read_origins |= origins_of(state, read)
        approve(self.deps, state, tuple(read.id for read in found))

    def _confirmed_before(self, state: RunState, capability: Capability,
                          args: Mapping[str, BoundArg]) -> WriteDone | None:
        entry = state.journal.get(f"sent:{self._same(capability, args)}")
        if not entry:
            return None
        return WriteDone(WriteState.CONFIRMED, str(entry["intent_id"]), "already done in this run",
                         entry.get("evidence"))

    @staticmethod
    def _same(capability: Capability, args: Mapping[str, BoundArg]) -> str:
        return digest([capability.id, {n: a.value for n, a in args.items()}])

    # --- the pause -------------------------------------------------------------

    async def _await(self, state: RunState, key: str, node_id: str, meter: Meter, prepared: PreparedWrite,
                     pause_id: str) -> WriteDone:
        answered = await answer_for(self.deps, self.config, self.pauses, state, meter, pause_id)
        record, resolution = answered.record, answered.resolution
        capability = prepared.capability
        if resolution.state is PauseState.EXPIRED:
            self._clear_gate(state, prepared.intent_id)
            return await self._finish(state, key, node_id, capability, WriteDone(
                WriteState.FAILED, prepared.intent_id, "the pause expired before an answer"))
        if resolution.state is not PauseState.APPROVED or resolution.answer is None:
            self._clear_gate(state, prepared.intent_id)
            said = resolution.answer.note if resolution.answer is not None else None
            detail = ((f"you declined: {said}" if said else "you declined") if resolution.state is PauseState.DECLINED
                      else "answered with a value, not approved; ask again with the change")
            return await self._finish(state, key, node_id, capability,
                                      WriteDone(WriteState.DECLINED, prepared.intent_id, detail))
        approval = approval_of(record, resolution.answer, prepared.operation, prepared.intent_id, prepared.bound)
        return await self._commit(state, key, node_id, meter, prepared, approval, record.id)

    # --- commit and confirm -----------------------------------------------------

    def _goal_approval(self, state: RunState, prepared: PreparedWrite) -> Approval:
        """The person's own goal authorizes a validated reversible write (BUILD's pause rule)."""

        now = self.deps.clock.now()
        return Approval(intent=Intent(card=f"goal_{state.task.id}", operation=prepared.operation,
                                      intent_id=prepared.intent_id, bound=_named(prepared.bound),
                                      expires=now + timedelta(seconds=constants.APPROVAL_LIFETIME_S),
                                      answered_on="goal"),
                        version_seen=1, given_at=now)

    async def _commit(self, state: RunState, key: str, node_id: str, meter: Meter, prepared: PreparedWrite,
                      approval: Approval, pause_id: str | None) -> WriteDone:
        assert self.deps.writer is not None
        if pause_id is not None:  # SPN-94: the host's record still says yes, with nothing later
            latest = await self.pauses.current(pause_id)
            if latest is None or latest.resolution.state is not PauseState.APPROVED:
                why = "no record" if latest is None else latest.resolution.state.value
                return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                    WriteState.FAILED, prepared.intent_id, f"the answer changed ({why}); nothing was sent"))
            since = await self.deps.store.effects_for_operation(prepared.operation, since=latest.record.created_at)
            if any(e.intent_id != prepared.intent_id and e.state is not EffectState.FAILED for e in since):
                return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                    WriteState.FAILED, prepared.intent_id,
                    "the same operation was sent while the card was open; nothing more was sent"))
        now = self.deps.clock.now()
        if now >= approval.intent.expires:
            return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                WriteState.FAILED, prepared.intent_id, "the approval expired; nothing was sent"))
        if await self.deps.store.effect_by_intent(prepared.intent_id) is not None:
            return await self._reconcile(state, key, node_id, meter, prepared)
        validated = is_validated(prepared.capability, now)
        final = self.deps.policy.check_act(
            self._act(state, prepared.capability, prepared.args, validated, origins_of(state, prepared.capability),
                      approval),
            waived=self.deps.policy.waives(prepared.capability, validated=validated, args=prepared.args,
                                           card=prepared.card))
        if final.outcome != "allow":
            return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                WriteState.FAILED, prepared.intent_id, f"refused at commit: {final.reason}"))
        if await self.deps.kernel.state_of(KernelUnit.TASK, state.task.id) == TaskState.CANCELLED:
            raise Cancelled()
        if not getattr(self.deps.writer, "ledgers", False):
            await self.deps.store.put_effect(state.task.id, EffectEntry(
                site=prepared.capability.site, intent_id=prepared.intent_id, operation=prepared.operation, at=now,
                cannot_undo=True))
        state.journal.record(key, kind="write", stage="committing", intent_id=prepared.intent_id,
                             capability=prepared.capability.id, prepared=prepared_record(prepared))
        await checkpoint(self.deps, state, node_id, key)
        context = await context_for(self.deps, state, node_id, meter, prepared.capability)
        try:
            result = await self.deps.writer.commit(prepared, approval, context)
        except EgressRefused as exc:
            result = CommitResult(WriteState.FAILED, detail=f"refused before sending: {exc}"[:500])
        except Exception as exc:  # it may have left: only the site can say
            result = CommitResult(WriteState.UNCONFIRMED, detail=f"the commit raised {type(exc).__name__}")
        if result.changed:
            return await self._ask_again(state, key, node_id, meter, prepared, result)
        await emit(self.deps, state, EventType.STEP, f"sent {prepared.capability.name}: {result.state.value}",
                   node=node_id, intent=prepared.intent_id)
        if result.state is WriteState.UNCONFIRMED:  # read back again before anything else runs
            result = await self._confirm(state, node_id, meter, prepared, result)
        aside = getattr(self.deps.policy, "sets_aside", None)
        if result.state is WriteState.UNCONFIRMED and aside is not None \
                and aside(prepared.capability, prepared.args, prepared.card):
            # it can be taken out again, and an order shows the person what the basket holds; the run stays unsure
            state.journal.record(f"undoable:{prepared.intent_id}", kind="undoable")
        done = await self._settle_write(state, key, node_id, prepared, result)
        if _turned_away(key, done):  # nothing happened: prepare again and ask again, once
            state.writes.pop(key, None)
            return await self.perform(state, f"{key}#again", node_id, meter, prepared.capability, prepared.args)
        return done

    async def _reconcile(self, state: RunState, key: str, node_id: str, meter: Meter,
                         prepared: PreparedWrite) -> WriteDone:
        entry = await self.deps.store.effect_by_intent(prepared.intent_id)
        if entry is not None and entry.state is EffectState.CONFIRMED:
            return await self._finish(state, key, node_id, prepared.capability, WriteDone(
                WriteState.CONFIRMED, prepared.intent_id, "confirmed earlier", entry.read_back))
        result = await self._confirm(state, node_id, meter, prepared,
                                     CommitResult(WriteState.UNCONFIRMED, detail="resumed after a send"))
        return await self._settle_write(state, key, node_id, prepared, result)

    async def _confirm(self, state: RunState, node_id: str, meter: Meter, prepared: PreparedWrite,
                       before: CommitResult) -> CommitResult:
        assert self.deps.writer is not None
        context = await context_for(self.deps, state, node_id, meter, prepared.capability)
        try:
            try:
                after = await self.deps.writer.confirm(prepared, context)
            except SignInRequired as signin:  # reading only: the person signs in again, then the site is read
                if self.commands is None:
                    raise
                await self.commands.wall(state, f"confirm[{prepared.intent_id}]", node_id, meter,
                                         f"confirm {prepared.capability.name}", WallRecord(
                                             site=site_key(signin.url), kind=WallKind.SIGN_IN, url=signin.url,
                                             at=self.deps.clock.now()))
                after = await self.deps.writer.confirm(prepared, context)
        except (Suspended, Cancelled):
            raise
        except Exception as exc:
            return CommitResult(WriteState.UNCONFIRMED, before.evidence, f"read-back failed: {type(exc).__name__}")
        return after if after.state is not WriteState.PREPARED else before

    async def _settle_write(self, state: RunState, key: str, node_id: str, prepared: PreparedWrite,
                            result: CommitResult) -> WriteDone:
        if result.state is WriteState.CONFIRMED and result.evidence is None:
            result = CommitResult(WriteState.UNCONFIRMED, detail="no read-back evidence")  # never claimed unread
        if result.evidence is not None:
            await keep_evidence(self.deps, state, (result.evidence,))
            await state.tree.set(node_id, evidence=(*state.tree.nodes[node_id].evidence, result.evidence.id))
        read_back = result.evidence.id if result.evidence else None
        if result.state is WriteState.CONFIRMED:
            state.journal.record(f"sent:{self._same(prepared.capability, prepared.args)}", kind="sent",
                                 intent_id=prepared.intent_id, evidence=read_back)
        entry = await self.deps.store.effect_by_intent(prepared.intent_id)
        if entry is not None and entry.state is EffectState.ATTEMPTING:
            effect = {WriteState.CONFIRMED: EffectState.CONFIRMED, WriteState.MISMATCH: EffectState.MISMATCH,
                      WriteState.UNCONFIRMED: EffectState.UNCONFIRMED}.get(result.state, EffectState.FAILED)
            if effect in (EffectState.CONFIRMED, EffectState.MISMATCH) and read_back is None:
                effect = EffectState.UNCONFIRMED
            await self.deps.store.put_effect(state.task.id, entry.evolve(state=effect, read_back=read_back))
        self._clear_gate(state, prepared.intent_id)
        if result.state in (WriteState.CONFIRMED, WriteState.FAILED, WriteState.MISMATCH):
            outcome = Outcome.VERIFIED if result.state is WriteState.CONFIRMED else Outcome.FAILED
            await self._record_use(prepared.capability.id, outcome)
        if result.state in (WriteState.CONFIRMED, WriteState.UNCONFIRMED, WriteState.MISMATCH):
            args = ", ".join(f"{name}={str(arg.value)[:60]}" for name, arg in prepared.args.items() if arg.handle is None)
            state.journal.record(f"did:{prepared.intent_id}", kind="did", state=result.state.value,
                                 what=f"{prepared.capability.name} on {prepared.capability.site} ({args[:200]})")
        return await self._finish(state, key, node_id, prepared.capability,
                                  WriteDone(result.state, prepared.intent_id, result.detail, read_back))

    async def _record_use(self, capability_id: str, outcome: Outcome) -> None:
        """A stored command learns from its use. One made for a single press (never stored) has nothing to learn,
        and the run that sent it must not fail after the send."""

        if self.deps.learner is not None and await self.deps.store.get_capability(capability_id) is not None:
            await self.deps.learner.record_outcome(capability_id, outcome)

    def _clear_gate(self, state: RunState, intent_id: str) -> None:
        if state.gate is not None:
            state.gate.clear(intent_id)

    async def settle_part(self, state: RunState, key: str, node_id: str, prepared: PreparedWrite, done: WriteDone,
                          sent: CommitResult | None, evidence: Sequence[Evidence] = ()) -> WriteDone:
        """One write of a committed (or undone) transaction: the writer has ledgered it already.

        Not checkpointed here: the caller saves the whole set at once, so a stop never splits it.
        """

        for record in ([sent.evidence] if sent is not None and sent.evidence is not None else []) + list(evidence):
            await keep_evidence(self.deps, state, (record,))
            await state.tree.set(node_id, evidence=(*state.tree.nodes[node_id].evidence, record.id))
        if done.state is WriteState.CONFIRMED:
            state.journal.record(f"sent:{self._same(prepared.capability, prepared.args)}", kind="sent",
                                 intent_id=prepared.intent_id, evidence=done.evidence)
        self._clear_gate(state, prepared.intent_id)
        if sent is not None and sent.state in (WriteState.CONFIRMED, WriteState.FAILED, WriteState.MISMATCH):
            await self._record_use(prepared.capability.id,
                                   Outcome.VERIFIED if sent.state is WriteState.CONFIRMED else Outcome.FAILED)
        return await self._finish(state, key, node_id, prepared.capability, done, save=False)

    async def abandon(self, state: RunState, node_id: str, meter: Meter, prepared: PreparedWrite) -> None:
        """A prepared write that will not be sent frees the account it held."""

        abandon = getattr(self.deps.writer, "abandon", None)
        if abandon is not None:
            await abandon(prepared, await context_for(self.deps, state, node_id, meter, prepared.capability))

    async def _finish(self, state: RunState, key: str, node_id: str, capability: Capability | None,
                      done: WriteDone, *, save: bool = True) -> WriteDone:
        state.journal.record(key, kind="write", stage="done", write_state=done.state.value,
                             intent_id=done.intent_id, detail=done.detail, evidence=done.evidence,
                             capability=capability.id if capability else None, prepared=None)
        state.writes[key] = self._outcome(done)
        name = capability.name if capability else "the write"
        await emit(self.deps, state, EventType.STEP, f"{name}: {done.state.value}" + (f" ({done.detail})"
                   if done.detail else ""), node=node_id, write=done.state.value)
        if save:
            await checkpoint(self.deps, state, node_id, key)
        return done

    @staticmethod
    def _outcome(done: WriteDone) -> WriteOutcome:
        return WriteOutcome(state=done.state, intent_id=done.intent_id, detail=done.detail)

    # --- rules -----------------------------------------------------------------

    def _refusal(self, state: RunState, capability: Capability) -> str | None:
        now = self.deps.clock.now()
        if state.options.read_only:
            return "this run is read-only; writes are refused"
        if capability.validation.is_retired(now) or capability.availability.value in ("retired", "unavailable"):
            return f"{capability.name} is retired or unavailable"
        if capability.validation.state is DescriptorState.OBSERVED:
            return f"{capability.name} was only observed and cannot be run"
        return None

    def _act(self, state: RunState, capability: Capability, args: Mapping[str, BoundArg], validated: bool,
             origins: frozenset[str], approval: Approval | None = None) -> ActRequest:
        origin = sorted(origins)[0] if origins else None
        return ActRequest(approval=approval,
            task_id=state.task.id, side_effect=capability.side_effect, target_origin=origin,
            asked_by=state.options.asked_by, capability_id=capability.id, validated=validated,
            values=tuple(ValueProvenance(name, a.source, a.evidence) for name, a in args.items()),
            read_origins=frozenset(state.read_origins), write_origins=frozenset(state.write_origins))

    async def _earlier(self, state: RunState, prepared: PreparedWrite) -> list[EffectEntry]:
        since = self.deps.clock.now() - timedelta(seconds=self.config.duplicate_window_s)
        found = await self.deps.store.effects_for_operation(prepared.operation, since=since)
        return [e for e in found if e.intent_id != prepared.intent_id and e.state is not EffectState.FAILED]

    def _card(self, state: RunState, prepared: PreparedWrite, reason: PauseReason, earlier: Sequence[EffectEntry],
              args: Mapping[str, BoundArg], meter: Meter) -> PauseCard:
        lines = list(prepared.card.lines)
        shown = {line.label for line in lines}
        for name, arg in args.items():  # a value that did not come from the person is marked
            if name not in shown and arg.source in (SourcePolicy.CALLER, SourcePolicy.MODEL_CHOICE,
                                                    SourcePolicy.PAGE_OPTION):
                lines.append(CardLine(label=name, value=jsonable(arg.value), source=arg.source,
                                      from_caller=arg.source is SourcePolicy.CALLER))
        if earlier:
            lines.append(CardLine(label="already done", value=f"this was already sent at "
                                  f"{earlier[-1].at:%H:%M} UTC ({earlier[-1].state.value})"))
        bound = state.meter.budget.model_calls
        if bound is not None:  # SPN-76: the figure the run is held to, on the card
            lines.append(CardLine(label="model calls", value=f"{meter.usage.model_calls} used, at most {bound}"))
        sent = sum(1 for k in state.journal.keys() if k.startswith("sent:"))
        if sent:
            lines.append(CardLine(label="sent in this run", value=f"{sent} change(s) already confirmed"))
        return prepared.card.evolve(reason=reason, lines=tuple(lines), asked_by=state.options.asked_by,
                                    intent_id=prepared.intent_id, capability=prepared.capability.id,
                                    operation=prepared.operation, side_effect=prepared.capability.side_effect,
                                    bound=tuple(prepared.bound))

    # --- leases -------------------------------------------------------------

    def account(self, state: RunState, capability: Capability) -> AccountRef:
        return AccountRef(site=capability.site, identity=identity_of(state, capability),
                          account_id=self.config.account_id)

    async def lease(self, state: RunState, node_id: str, meter: Meter, account: AccountRef) -> bool:
        """One writer per account (§13.8.3): wait, then give up naming the holder."""

        leases = self.deps.leases
        if leases is None:
            return True
        held = self.held.setdefault(state.task.id, set())
        if account not in held:
            await self._free_later(state.task.id, account)
        if await leases.try_acquire(account, state.task.id, attended=state.attended) is not None:
            held.add(account)
            return True
        holder = await leases.holder(account)
        since = f" since {holder.acquired_at:%H:%M} UTC" if holder else ""
        await emit(self.deps, state, EventType.WAIT,
                   f"waiting: another task is changing the {account.site} account{since}", node=node_id)
        cap = constants.LEASE_WAIT_ATTENDED_S if state.attended else constants.LEASE_WAIT_UNATTENDED_S
        deadline = self.deps.clock.monotonic() + cap
        meter.hold("lease")
        waiting = state.tree.nodes[node_id].status is NodeStatus.RUNNING
        if waiting:
            await state.tree.move(node_id, "wait")
        try:
            while self.deps.clock.monotonic() < deadline:
                await self.deps.clock.sleep(self.config.lease_poll_s)
                if await leases.try_acquire(account, state.task.id, attended=state.attended) is not None:
                    held.add(account)
                    return True
            return False
        finally:
            meter.unhold("lease")
            if waiting:
                await state.tree.move(node_id, "resume")

    async def _free_later(self, task_id: str, account: AccountRef) -> None:
        """Leases are taken in one order so that no two tasks wait on each other (§13.8.3). A task that goes on to
        a site earlier in that order lets go of the later ones, whose writes are done, and takes them again when
        it next writes there. One whose send is still in flight is kept, and the order check then refuses."""

        assert self.deps.leases is not None
        held = self.held.get(task_id, set())
        later = sorted((a for a in held if a.order_key > account.order_key), key=lambda a: a.order_key)
        if not later:
            return
        sending = {e.site for e in await self.deps.store.effects(task_id) if e.state is EffectState.ATTEMPTING}
        for ahead in later:
            if ahead.site in sending:
                continue
            try:
                await self.deps.leases.release(ahead, task_id)
            except IllegalTransition:
                pass  # already freed or lost
            held.discard(ahead)

    async def renew(self, state: RunState) -> None:
        if self.deps.leases is None:
            return
        for account in sorted(self.held.get(state.task.id, ()), key=lambda a: a.order_key):
            try:
                await self.deps.leases.renew(account, state.task.id)
            except IllegalTransition:
                self.held[state.task.id].discard(account)

    async def release(self, state: RunState) -> None:
        if self.deps.leases is None:
            return
        for account in sorted(self.held.pop(state.task.id, set()), key=lambda a: a.order_key):
            holder = await self.deps.leases.holder(account)
            if holder is None or holder.task != state.task.id:
                continue  # expired, yielded or already freed with the task
            await self.deps.leases.release(account, state.task.id)
