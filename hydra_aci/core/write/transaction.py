"""All-or-none writes across sites, with undo (§14.11.10, EXE-136 to EXE-140).

Why this order: every write is prepared and its cancel terms read while nothing
is sent; the cheapest to undo commits first and what cannot be undone last (the
saga's pivot), so a likely failure happens while everything before it can still
be taken back. One card names every write and every cancel Hydra may make;
nothing the card does not name is undone.

Why a commit can run twice: the effect ledger is the only record of what was
sent (§14.11.2). Run again after a stop, it reads each sent write back, sends
only what was never sent, sends nothing more once one failed, and cancels only
what is not cancelled yet.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from ..ports import BoundArg, CommitResult, ExecutionContext
from ..schema import (Approval, Capability, CardLine, EffectEntry, EffectState, FreshnessClass, Intent, Limit,
                      LiteralValue, OperationKey, OperationVerb, PauseCard, PauseReason, SideEffect, SourcePolicy,
                      TimedValue, WriteState, stricter)
from .errors import AlreadySent, ApprovalError, WriteRefused
from .intents import digest
from .inverse import undo_order
from .match import find
from .writer import HydraWriter, Prepared

__all__ = ["Part", "PreparedTransaction", "Transaction", "TransactionResult"]

_RANK = {PauseReason.FINANCIAL: 5, PauseReason.DESTRUCTIVE: 4, PauseReason.IDENTITY: 3, PauseReason.SEND: 2,
         PauseReason.SECRET: 1}
_LANDED = (WriteState.CONFIRMED, WriteState.MISMATCH)

Allow = Callable[[Capability], None]  # the host admits a cancel the card named into the task's commands


@dataclass(frozen=True)
class Part:
    capability: Capability
    args: Mapping[str, BoundArg]
    context: ExecutionContext


@dataclass(frozen=True)
class PreparedTransaction:
    id: str  # the intent the one card asks for
    parts: tuple[Prepared, ...]  # in commit order
    contexts: tuple[ExecutionContext, ...]
    card: PauseCard
    operation: OperationKey  # the last, hardest-to-undo write
    bound: tuple[TimedValue, ...]


@dataclass(frozen=True)
class TransactionResult:
    state: Literal["committed", "undone", "partial", "not_sent"]
    commits: tuple[tuple[Prepared, CommitResult], ...] = ()
    undone: tuple[tuple[Prepared, CommitResult], ...] = ()
    stuck: tuple[str, ...] = ()  # what the person must still settle, by site
    detail: str = ""


class Transaction:
    def __init__(self, writer: HydraWriter) -> None:
        self.writer = writer

    async def prepare(self, parts: Sequence[Part]) -> PreparedTransaction:
        """Prepare every write and read its cancel terms. Nothing is sent."""

        if len(parts) < 2 or len({p.context.task_id for p in parts}) != 1:
            raise ValueError("a transaction is two or more writes of one task")
        writer = self.writer
        accounts = [(writer.accounts(p.capability, p.context), p.context) for p in parts]
        marker = "tx_" + digest([p.capability.id for p in parts])[:24]
        held: list[tuple[Prepared, ExecutionContext]] = []
        try:
            # Leases in (site, account) order before the first prepare, so no two tasks deadlock.
            for account, context in sorted(accounts, key=lambda a: a[0].order_key):
                await writer._acquire(account, context, marker)
            for part in parts:
                held.append((await writer.prepare(part.capability, part.args, part.context), part.context))
        except BaseException:
            for item, item_context in held:
                await writer.abandon(item, item_context)
            raise
        finally:
            for account, context in accounts:
                await writer._let_go(account, context.task_id, marker)
        return self.compose([p for p, _ in held], [c for _, c in held])

    def compose(self, parts: Sequence[Prepared], contexts: Sequence[ExecutionContext]) -> PreparedTransaction:
        """The one card for writes already prepared, in commit order (cheapest to undo first)."""

        ordered = sorted(zip(parts, contexts, strict=True), key=lambda item: undo_order(item[0].undo))
        prepared = tuple(p for p, _ in ordered)
        card, bound = self._card(prepared)
        intent = "intent_tx_" + digest([p.intent_id for p in prepared])[:24]
        card = card.evolve(intent_id=intent)
        return PreparedTransaction(intent, prepared, tuple(c for _, c in ordered), card, prepared[-1].operation, bound)

    def annotate(self, tx: PreparedTransaction, lines: Sequence[CardLine]) -> PreparedTransaction:
        """The host's own lines (what was sent before, the model calls) on the card it will ask with."""

        return replace(tx, card=tx.card.evolve(lines=(*tx.card.lines, *lines)))

    def recall(self, card: PauseCard, parts: Sequence[Prepared],
               contexts: Sequence[ExecutionContext]) -> PreparedTransaction:
        """The transaction as the person answered it, its parts (in card order) restored after a stop."""

        assert card.intent_id is not None
        return PreparedTransaction(card.intent_id, tuple(parts), tuple(contexts), card, parts[-1].operation, card.bound)

    @staticmethod
    def _card(parts: tuple[Prepared, ...]) -> tuple[PauseCard, tuple[TimedValue, ...]]:
        reason = max((p.card.reason for p in parts), key=lambda r: _RANK.get(r, 0))
        effect = stricter(*(p.capability.side_effect for p in parts))
        order = "; ".join(f"{i}. {p.capability.name} on {p.capability.site}"
                          + (" (cannot be undone)" if p.undo.cannot_undo else "")
                          for i, p in enumerate(parts, 1))
        lines = [CardLine(label="order", value=order),
                 CardLine(label="guarantee", value="all of these or none, as far as each site lets one be cancelled")]
        bound: list[TimedValue] = []
        total = _total(parts)
        if total is not None:
            lines.append(CardLine(label="total", value=total.value))
            bound.append(total)
        for number, part in enumerate(parts, 1):
            lines.append(CardLine(label=f"{number}. write", value=f"{part.capability.name} on {part.capability.site}"))
            lines += [line.evolve(label=f"{number}. {line.label}") for line in part.card.lines if line.label != "undo"]
            lines.append(CardLine(label=f"{number}. if a later write fails", value=part.undo.describe()))
            bound += [value.evolve(name=f"w{number}.{value.name}") for value in part.bound]
        sites = ", ".join(sorted({p.capability.site for p in parts}))
        card = PauseCard(reason=reason, title=f"All or none: {len(parts)} writes on {sites}"[:2000],
                         site=parts[-1].capability.site,
                         action="all of these happen, or each one made is cancelled as far as its site allows",
                         side_effect=effect, operation=parts[-1].operation, capability=parts[-1].capability.id,
                         lines=tuple(lines), bound=tuple(bound), asked_by=parts[0].card.asked_by)
        return card, tuple(bound)

    async def commit(self, tx: PreparedTransaction, approval: Approval, context: ExecutionContext, *,
                     allow: Allow | None = None, broken: str = "",
                     unwinding: Callable[[str], Awaitable[None]] | None = None) -> TransactionResult:
        """Commit in order, reading each back; on failure undo in reverse.

        ``broken`` is why an earlier run of this commit stopped sending; ``unwinding`` is told the
        reason before the first cancel, so the host records that nothing more may be sent.
        """

        writer = self.writer
        sent = [await writer.ledger.store.effect_by_intent(p.intent_id) for p in tx.parts]
        try:
            record = await writer.desk.check(approval, card=tx.card, operation=tx.operation, intent_id=tx.id,
                                             bound=tx.bound, task_id=context.task_id)
        except ApprovalError as error:
            if not any(sent):
                return TransactionResult("not_sent", detail=f"nothing sent: {error.reason}")
            return await self._halted(tx, sent, f"nothing more sent: {error.reason}")
        if not any(sent) and not broken:
            # Recheck every write before the first one is sent.
            for part, part_context in zip(tx.parts, tx.contexts):
                try:
                    fresh = await writer.quoter.quote(part.capability, part.args, part_context)
                except Exception as error:  # cannot read it, so nothing is sent
                    return TransactionResult("not_sent", detail=f"nothing sent: {part.capability.name}: {error}"[:500])
                changes = writer._changes(part, fresh, _derived(approval, part.operation, part.intent_id, part.bound))
                if changes:
                    return TransactionResult("not_sent", detail=(f"nothing sent: {part.capability.name}: "
                                                                 f"{'; '.join(changes)}")[:800])
            if not await writer.desk.consume(record.id):
                return TransactionResult("not_sent", detail="nothing sent: this approval was already used")
        commits: list[tuple[Prepared, CommitResult]] = []
        stopped = bool(broken)
        for part, part_context, entry in zip(tx.parts, tx.contexts, sent):
            if entry is not None:  # sent by this run's earlier attempt: read back, never sent again
                result = await writer.confirm(part, part_context)
            elif stopped:
                continue
            else:
                result = await writer._commit(part, part_context,
                                              _derived(approval, part.operation, part.intent_id, part.bound), None)
                if result.state is WriteState.UNCONFIRMED:
                    result = await writer.confirm(part, part_context)
            commits.append((part, result))
            stopped = stopped or result.state is not WriteState.CONFIRMED
        if not stopped and len(commits) == len(tx.parts):
            return TransactionResult("committed", tuple(commits), detail="every write is confirmed")
        return await self._undo(tx, approval, commits, broken, allow, unwinding)

    async def _halted(self, tx: PreparedTransaction, sent: Sequence[EffectEntry | None],
                      why: str) -> TransactionResult:
        """No valid yes is left: read what was sent, send nothing, and leave it to the person."""

        commits = [(p, await self.writer.confirm(p, c))
                   for p, c, e in zip(tx.parts, tx.contexts, sent) if e is not None]
        stuck = tuple(f"{p.capability.site}: {p.capability.name} stands; cancel it or approve again"
                      for p, r in commits if r.state in _LANDED)
        return TransactionResult("partial" if stuck else "not_sent", tuple(commits), stuck=stuck, detail=why[:1000])

    async def _undo(self, tx: PreparedTransaction, approval: Approval,
                    commits: list[tuple[Prepared, CommitResult]], broken: str, allow: Allow | None,
                    unwinding: Callable[[str], Awaitable[None]] | None) -> TransactionResult:
        store = self.writer.ledger.store
        already = {p.intent_id for p, _ in commits
                   if (e := await store.effect_by_intent(p.intent_id)) is not None and e.state is EffectState.UNDONE}
        failure = next(((p, r) for p, r in commits
                        if p.intent_id not in already and r.state is not WriteState.CONFIRMED), None)
        if broken:
            detail = broken
        elif failure is not None:
            detail = f"{failure[0].capability.name} on {failure[0].capability.site} failed: {failure[1].detail}"
        else:
            detail = "a later write was not sent"
        if unwinding is not None:
            await unwinding(detail)
        undone: list[tuple[Prepared, CommitResult]] = []
        stuck = [f"{p.capability.site}: {p.capability.name} may have gone through; check it and cancel it if it did"
                 for p, r in commits if r.state is WriteState.UNCONFIRMED]
        contexts = dict(zip((p.intent_id for p in tx.parts), tx.contexts))
        for part, result in reversed(commits):
            if part.intent_id in already:
                undone.append((part, result))
                continue
            if result.state not in _LANDED:
                continue
            try:
                cancel = await self._cancel(part, contexts[part.intent_id], approval, allow)
            except Exception as error:  # the rest are still cancelled, and the person is told this one stands
                why = error.reason if isinstance(error, WriteRefused) else f"{type(error).__name__}: {error}"
                stuck.append(f"{part.capability.site}: {part.capability.name} stands ({why})"[:500])
                continue
            if cancel is None:
                stuck.append(f"{part.capability.site}: {part.capability.name} stands; it cannot be undone")
            elif cancel.state is WriteState.CONFIRMED:
                undone.append((part, cancel))
            else:
                stuck.append(f"{part.capability.site}: cancelling {part.capability.name} did not confirm "
                             f"({cancel.detail})")
        landed = bool(undone) or any(r.state in _LANDED for _, r in commits)
        state: Literal["undone", "partial", "not_sent"] = "partial" if stuck else "undone" if landed else "not_sent"
        return TransactionResult(state, tuple(commits), tuple(undone), tuple(stuck), detail[:1000])

    async def _cancel(self, part: Prepared, context: ExecutionContext, approval: Approval,
                      allow: Allow | None) -> CommitResult | None:
        """The cancel the card named, through the same write protocol; mark the original undone."""

        writer = self.writer
        entry = await writer.ledger.store.effect_by_intent(part.intent_id)
        if entry is None or entry.inverse is None or writer.commands is None:
            return None
        capability = await writer.commands.get_capability(entry.inverse.capability)
        if capability is None:
            return None
        args = {name: BoundArg(value.value, SourcePolicy.PAGE_OPTION, evidence=entry.read_back)
                for name, value in entry.inverse.args.items() if isinstance(value, LiteralValue)}
        if not args or len(args) != len(entry.inverse.args):
            raise WriteRefused("the record to cancel is not known")
        if allow is not None:
            allow(capability)
        try:
            prepared = await writer.prepare(capability, args, context, trusted=frozenset(args))
        except AlreadySent as earlier:  # a cancel sent before a stop: the ledger holds how it ended
            result = await writer._result(earlier.entry)
        except WriteRefused:
            result = await self._cancelled_already(capability, args, context)
        else:
            result = await writer._commit(prepared, context,
                                          _derived(approval, prepared.operation, prepared.intent_id, prepared.bound),
                                          None)
            if result.state is WriteState.UNCONFIRMED:
                result = await writer.confirm(prepared, context)
        if result.state is WriteState.CONFIRMED and result.evidence is not None:
            undone = entry.evolve(state=EffectState.UNDONE, read_back=result.evidence.id)
            await writer.ledger.store.put_effect(context.task_id, undone)
        return result

    async def _cancelled_already(self, capability: Capability, args: Mapping[str, BoundArg],
                                 context: ExecutionContext) -> CommitResult:
        """The cancel could not be prepared: fine only if the site shows the record cancelled already."""

        listing = await self.writer._listing(capability, args, context)
        if listing is not None and listing.ok and listing.evidence:
            target = str(next(iter(args.values())).value)
            found = find(OperationVerb.CANCEL, {}, None, listing, target=target)
            if found.kind == "found":
                return CommitResult(WriteState.CONFIRMED, listing.evidence[0], f"already cancelled: {found.detail}")
        raise WriteRefused("the cancel could not be prepared, and the site does not show it cancelled")


def _total(parts: Sequence[Prepared]) -> TimedValue | None:
    """What the whole set costs, only when every payment states its price in one currency."""

    found: list[tuple[TimedValue, float, str]] = []
    for part in parts:
        value = next((v for v in part.bound if v.name == "total"), None)
        money = value.value if value is not None else None
        if value is not None and isinstance(money, Mapping) and isinstance(money.get("amount"), (int, float)):
            found.append((value, float(money["amount"]), str(money.get("currency") or "")))
        elif part.capability.side_effect is SideEffect.FINANCIAL:
            return None
    if not found or len({currency for _, _, currency in found}) != 1:
        return None
    return TimedValue(name="total", value={"amount": round(sum(a for _, a, _ in found), 2), "currency": found[0][2]},
                      class_=FreshnessClass.PRICE, read_at=min(v.read_at for v, _, _ in found),
                      evidence=found[0][0].evidence, derived_from=tuple(v.evidence for v, _, _ in found)[:32])


def _derived(approval: Approval, operation: OperationKey, intent: str, bound: tuple[TimedValue, ...]) -> Approval:
    """The one yes, as the intent for one write the card named."""

    limits = tuple(Limit(name=v.name) for v in bound if v.name)
    return Approval(intent=Intent(card=approval.intent.card, operation=operation, intent_id=intent, bound=bound,
                                  limits=limits, expires=approval.intent.expires,
                                  answered_on=approval.intent.answered_on),
                    version_seen=approval.version_seen, given_at=approval.given_at)
