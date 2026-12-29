"""An all-or-none goal: its writes are prepared as the program reaches them and committed as one.

Why held and not sent in turn (§14.11.10): the person said "all of it or none of it", so nothing
may leave until every write is prepared and its cancel terms read. The program runs as written; a
write is held until something needs its result or the program ends. Then the held writes go to the
person on one card and the transaction commits them, cheapest to undo first, cancelling what it
sent if one fails. A write that cannot be prepared means none is sent, and a set that did not all
happen is reported from the ledger, naming what still stands.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any

from ..ports import BoundArg, CommitResult, EventType, PreparedWrite, SignInRequired
from ..schema import (Approval, CallOp, Capability, CardLine, DoneOp, EffectState, Evidence, ForEachOp, FreshnessClass,
                      HumanOp, IfOp, KernelUnit, LiteralValue, ObserveOp, PauseCard, PauseState, PlanOp, Predicate,
                      TaskState, TimedValue, VarRef, WallKind, WallRecord, WriteState, site_key, site_names,
                      template_refs, thaw_json)
from .ask import answer_for, open_card
from .context import approve, checkpoint, context_for, emit, origins_of
from .interfaces import ComposedWrites, Meter, TransactionOutcome
from .state import Cancelled, Held, Report, Stop
from .values import Result, digest
from .writes import WriteDone, approval_of, over_limit

if TYPE_CHECKING:
    from .program import ProgramRunner

TOGETHER = "together"  # journal keys: why the set broke and its report; "together[<first write>]" each commit
_STANDS = (WriteState.CONFIRMED, WriteState.MISMATCH)


def uses(op: PlanOp) -> set[str]:
    """The result names an operation reads, anywhere inside it."""

    if isinstance(op, CallOp):
        return _names(op.args.values())
    if isinstance(op, ObserveOp):
        return {r.name for r in (op.question.of, *op.question.also) if r is not None}
    if isinstance(op, IfOp):
        return _condition(op.cond).union(*(uses(o) for o in (*op.then, *op.otherwise)))
    if isinstance(op, ForEachOp):
        return {op.over.name}.union(*(uses(o) for o in op.body))
    if isinstance(op, HumanOp):
        return _names([op.step.value]) if op.step.value is not None else set()
    if isinstance(op, DoneOp):
        return {r.name for r in op.answer.refs() if isinstance(r, VarRef)}
    return set()


def _condition(cond: Predicate) -> set[str]:
    return _names([v for v in (cond.left, cond.right) if v is not None]).union(*(_condition(c) for c in cond.clauses))


def _names(values: Iterable[Any]) -> set[str]:
    found: set[str] = set()
    for value in values:
        if isinstance(value, VarRef):
            found.add(value.name)
        elif isinstance(value, LiteralValue) and isinstance(value.value, str):  # composed text
            try:
                found |= {r.name for r in template_refs(value.value) if isinstance(r, VarRef)}
            except ValueError:
                continue
    return found


def _reference(evidence: Evidence | None, capability: Capability) -> str | None:
    """What the site calls the record a confirmed write made, from its read-back."""

    value = thaw_json(evidence.observed.value) if evidence is not None else None
    if not isinstance(value, dict):
        return None
    fields = value.get("fields") or {}
    name = str(getattr(capability.binding, "record", "reference"))
    found = fields.get(name) or value.get("record")
    return str(found) if found else None


class AllOrNone:
    def __init__(self, runner: ProgramRunner) -> None:
        self.runner = runner
        self.deps, self.config, self.state = runner.deps, runner.config, runner.state
        self.writes, self.pauses = runner.writes, runner.pauses

    @property
    def broken(self) -> str:
        return str((self.state.journal.get(TOGETHER) or {}).get("broken") or "")

    def restore(self) -> None:
        """At the start of a walk the held writes are rebuilt from the journal; a report stays."""

        self.state.held = []
        record = self.state.journal.get(TOGETHER) or {}
        if record.get("report"):
            values = tuple(TimedValue.model_validate(dict(v)) for v in record.get("values") or ())
            self.state.report = Report(str(record["report"]), values)

    def needs(self, ops: Sequence[PlanOp]) -> bool:
        binds = {h.bind for h in self.state.held if h.bind}
        return bool(binds) and any(uses(op) & binds for op in ops)

    async def write(self, op: CallOp, capability: Capability, key: str, scope: dict[str, Result], node_id: str,
                    meter: Meter, args: dict[str, BoundArg]) -> None:
        """One write of the set: prepared and held, or replayed."""

        entry = self.state.journal.get(key)
        settled = bool(entry and (entry.get("stage") == "done" or entry.get("sending")))
        if self.broken and not settled:
            self.runner._drop(node_id, f"{capability.name} was not run: {self.broken}")
            return
        if self.deps.transactions is None and not settled:
            self._break("it cannot be guaranteed here", report="All or none: nothing was sent, because no "
                        "transaction support is configured.")
            return
        made = await self.writes.hold(self.state, key, node_id, meter, capability, args)
        action = digest([capability.id, key])
        if isinstance(made, WriteDone):  # replayed, or it could not be prepared
            if made.state is WriteState.CONFIRMED and op.bind:
                scope[op.bind] = self.runner._confirmed(made.evidence, capability)
            if settled:
                return
            if made.state is not WriteState.CONFIRMED:
                why = f"{capability.name} on {capability.site} could not go ahead ({made.detail})"
                self._break(why, report=f"All or none: nothing was sent. {why}.")
            await self.runner._after_step(key, node_id, meter, action, made.state.value,
                                          progressed=made.state is WriteState.CONFIRMED)
            return
        self.state.held.append(Held(key, node_id, op.bind, made))
        await self.runner._after_step(key, node_id, meter, action, "held", progressed=True)

    async def flush(self, scope: dict[str, Result], node_id: str, meter: Meter) -> None:
        """Send the held writes: all of them behind one card, or none."""

        held = list(self.state.held)
        if not held:
            return
        entry = self.state.journal.get(self._group(held)) or {}
        if self.broken and entry.get("stage") != "committing":
            await self._unsent(held, node_id, meter, WriteState.FAILED, self.broken.removeprefix("all or none: "))
        elif len(held) == 1 and not entry:
            item = held[0]  # one write is its own set: the ordinary card and commit
            done = await self.writes.offer(self.state, item.key, item.node, meter, item.write)
            self._bind(item, done, scope)
            if done.state is not WriteState.CONFIRMED:
                self._break(f"{item.write.prepared.capability.name} did not happen ({done.detail})")
        else:
            await self._commit(held, scope, node_id, meter)
        self.state.held = []

    @staticmethod
    def _group(held: Sequence[Held]) -> str:
        return f"{TOGETHER}[{held[0].key}]"

    async def _commit(self, held: Sequence[Held], scope: dict[str, Result], node_id: str, meter: Meter) -> None:
        deps, state = self.deps, self.state
        transactions = deps.transactions
        assert transactions is not None
        group = self._group(held)
        entry = state.journal.get(group) or {}
        parts = [h.write.prepared for h in held]
        contexts = [await context_for(deps, state, h.node, meter, p.capability) for h, p in zip(held, parts)]
        if entry.get("card") is not None:  # shown before: the card as the person saw it, parts in its order
            index = {p.intent_id: i for i, p in enumerate(parts)}
            if any(i not in index for i in entry["order"]):  # the finisher reports each from the ledger
                raise Stop("all or none: part of the set was not saved before the stop; check each site")
            order = [index[i] for i in entry["order"]]
            tx = transactions.recall(PauseCard.model_validate(thaw_json(entry["card"])), [parts[i] for i in order],
                                     [contexts[i] for i in order])
        else:
            tx = transactions.compose(parts, contexts)
            over = over_limit(state.goal, state.inputs, tx)  # type: ignore[arg-type]  # the whole set's total
            if over and over[1]:
                await self._unsent(held, node_id, meter, WriteState.FAILED, over[0])
                return
            tx = transactions.annotate(tx, self._lines(tx, held, meter, over[0] if over else None))
        if entry.get("stage") == "committing":
            approval = Approval.model_validate(thaw_json(entry["approval"]))
        else:
            approved = await self._ask(tx, group, held, node_id, meter)
            if approved is None:
                state.journal.record(group, stage="done")
                await checkpoint(deps, state, node_id, group)
                return
            approval = approved
        result = await self._send(tx, approval, group, node_id, meter)
        await self._settle(tx, result, held, scope, node_id)
        state.journal.record(group, stage="done")
        await checkpoint(deps, state, node_id, group)

    async def _ask(self, tx: ComposedWrites, group: str, held: Sequence[Held], node_id: str,
                   meter: Meter) -> Approval | None:
        """One card for the whole set; None when nothing may be sent."""

        deps, state = self.deps, self.state
        pause_id = await open_card(self.pauses, state, group, node_id, tx.card)
        state.journal.record(group, kind="together", stage="paused", pause_id=pause_id, card=tx.card.to_dict(),
                             order=[p.intent_id for p in tx.parts])
        await checkpoint(deps, state, node_id, group)
        answered = await answer_for(deps, self.config, self.pauses, state, meter, pause_id)
        record, resolution = answered.record, answered.resolution
        if resolution.state is not PauseState.APPROVED or resolution.answer is None:
            declined = resolution.state is PauseState.DECLINED
            await self._unsent(held, node_id, meter, WriteState.DECLINED if declined else WriteState.FAILED,
                               "you declined" if declined else f"the card is {resolution.state.value}")
            return None
        ours = {p.intent_id for p in tx.parts}
        for part in tx.parts:
            since = await deps.store.effects_for_operation(part.operation, since=record.created_at)
            if any(e.intent_id not in ours and e.state is not EffectState.FAILED for e in since):
                await self._unsent(held, node_id, meter, WriteState.FAILED,
                                   f"{part.capability.name} was sent by someone else while the card was open")
                return None
        if await deps.kernel.state_of(KernelUnit.TASK, state.task.id) == TaskState.CANCELLED:
            raise Cancelled()
        approval = approval_of(record, resolution.answer, tx.operation, tx.id, tx.bound)
        state.journal.record(group, stage="committing", approval=approval.to_dict())
        for item in held:  # from here a part is read back after a stop, never prepared again
            state.journal.record(item.key, sending=True)
        await checkpoint(deps, state, node_id, group)
        return approval

    async def _send(self, tx: ComposedWrites, approval: Approval, group: str, node_id: str,
                    meter: Meter) -> TransactionOutcome:
        deps, state = self.deps, self.state
        assert deps.transactions is not None

        async def unwinding(why: str) -> None:  # recorded before the first cancel: nothing more is sent
            state.journal.record(group, broken=why[:1000])
            await checkpoint(deps, state, node_id, group)

        context = await context_for(deps, state, node_id, meter)
        for attempt in (1, 2):
            broken = str((state.journal.get(group) or {}).get("broken") or "")
            try:
                return await deps.transactions.commit(tx, approval, context, allow=self._allow, broken=broken,
                                                      unwinding=unwinding)
            except SignInRequired as signin:  # reading back: the person signs in, then it runs again
                if attempt == 2:
                    raise
                await self.runner.commands.wall(state, f"{group}#signin", node_id, meter, "confirm the writes",
                                                WallRecord(site=site_key(signin.url), kind=WallKind.SIGN_IN,
                                                           url=signin.url, at=deps.clock.now()))
        raise AssertionError("unreachable")

    def _allow(self, capability: Capability) -> None:
        """The card named this cancel: it joins the task's commands and write origins."""

        self.state.commands[capability.id] = capability
        self.state.write_origins |= origins_of(self.state, capability)
        approve(self.deps, self.state, (capability.id,))

    async def _settle(self, tx: ComposedWrites, result: TransactionOutcome, held: Sequence[Held],
                      scope: dict[str, Result], node_id: str) -> None:
        await emit(self.deps, self.state, EventType.STEP, f"all or none: {result.state} ({result.detail})",
                   node=node_id)
        sent = {p.intent_id: r for p, r in result.commits}
        cancelled = {p.intent_id: r for p, r in result.undone}
        for item in held:
            part = item.write.prepared
            commit, cancel = sent.get(part.intent_id), cancelled.get(part.intent_id)
            done = self._done(part, commit, cancel)
            evidence = [cancel.evidence] if cancel is not None and cancel.evidence is not None else []
            await self.writes.settle_part(self.state, item.key, item.node, part, done, commit, evidence)
            self._bind(item, done, scope)
        if result.state != "committed":
            text, values = self._report(tx, sent, cancelled, result)
            self._break(f"the set did not complete ({result.detail})", report=text, values=values)

    @staticmethod
    def _done(part: PreparedWrite, commit: CommitResult | None, cancel: CommitResult | None) -> WriteDone:
        if cancel is not None:
            return WriteDone(WriteState.FAILED, part.intent_id, "done, then cancelled: all or none",
                             cancel.evidence.id if cancel.evidence else None)
        if commit is None:
            return WriteDone(WriteState.FAILED, part.intent_id, "not sent: all or none")
        state = WriteState.FAILED if commit.state is WriteState.PREPARED else commit.state
        return WriteDone(state, part.intent_id, commit.detail, commit.evidence.id if commit.evidence else None)

    def _bind(self, item: Held, done: WriteDone, scope: dict[str, Result]) -> None:
        if done.state is WriteState.CONFIRMED and item.bind:
            scope[item.bind] = self.runner._confirmed(done.evidence, item.write.prepared.capability)

    def _lines(self, tx: ComposedWrites, held: Sequence[Held], meter: Meter, over: str | None) -> list[CardLine]:
        """What the single card would have said of each write on its own."""

        number = {p.intent_id: i for i, p in enumerate(tx.parts, 1)}
        lines = []
        for item in held:
            n = number[item.write.prepared.intent_id]
            if item.write.earlier:
                last = item.write.earlier[-1]
                lines.append(CardLine(label=f"{n}. already done",
                                      value=f"this was already sent at {last.at:%H:%M} UTC ({last.state.value})"))
            if item.write.over:
                lines.append(CardLine(label=f"{n}. check", value=item.write.over))
        if over:
            lines.append(CardLine(label="check", value=over))
        bound = self.state.meter.budget.model_calls
        if bound is not None:  # SPN-76: the figure the run is held to, on the card
            lines.append(CardLine(label="model calls", value=f"{meter.usage.model_calls} used, at most {bound}"))
        return lines

    async def _unsent(self, held: Sequence[Held], node_id: str, meter: Meter, outcome: WriteState,
                      why: str) -> None:
        for item in held:
            part = item.write.prepared
            await self.writes.abandon(self.state, item.node, meter, part)
            await self.writes.settle_part(self.state, item.key, item.node, part,
                                          WriteDone(outcome, part.intent_id, f"not sent: {why}"), None)
        await emit(self.deps, self.state, EventType.STEP, f"all or none: nothing sent ({why})", node=node_id)
        self._break(why, report=f"All or none: nothing was sent. {why[0].upper()}{why[1:]}.")
        await checkpoint(self.deps, self.state, node_id, TOGETHER)

    def _report(self, tx: ComposedWrites, sent: dict[str, CommitResult], cancelled: dict[str, CommitResult],
                result: TransactionOutcome) -> tuple[str, list[TimedValue]]:
        """What happened on each site, in commit order, with the records' names from their read-backs."""

        names = site_names(self.state.goal, [p.capability.site for p in tx.parts])
        said: list[str] = []
        values: list[TimedValue] = []
        for part in tx.parts:
            name, what = names.get(part.capability.site) or part.capability.site, part.capability.name
            commit, cancel = sent.get(part.intent_id), cancelled.get(part.intent_id)
            evidence = commit.evidence if commit is not None else None
            reference = _reference(evidence, part.capability) if commit and commit.state in _STANDS else None
            if reference is not None and evidence is not None:
                values.append(TimedValue(name=f"{what}.reference", value=reference,
                                         class_=FreshnessClass.BALANCE_STATUS,
                                         read_at=evidence.read_at or evidence.at, evidence=evidence.id))
            label = f"{what} ({reference})" if reference else what
            if cancel is not None:
                said.append(f"{name}: {label} was done, then cancelled")
            elif commit is None:
                said.append(f"{name}: {what} was not sent")
            elif commit.state in _STANDS:
                said.append(f"{name}: {label} stands")
            elif commit.state is WriteState.UNCONFIRMED:
                said.append(f"{name}: {what} may have gone through")
            else:
                said.append(f"{name}: {what} failed ({commit.detail[:200]})")
        head = ("All or none: nothing is left done." if result.state in ("undone", "not_sent")
                else "All or none could not be kept: check what still stands.")
        stuck = [f"To settle: {'; '.join(result.stuck)}."] if result.stuck else []
        return " ".join([head, "; ".join(said) + ".", *stuck]), values

    def _break(self, why: str, *, report: str | None = None, values: Sequence[TimedValue] = ()) -> None:
        """From here nothing more of the set is sent; ``report`` becomes the run's answer."""

        self.state.journal.record(TOGETHER, kind="together", broken=self.broken or f"all or none: {why}"[:500])
        if report is not None:
            self.state.journal.record(TOGETHER, report=report[:2000], values=[v.to_dict() for v in values])
            self.state.report = Report(report[:2000], tuple(values))
            self.state.dropped.append(self.broken[:500])
