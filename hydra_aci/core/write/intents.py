"""What makes two sends the same act, and what a yes is bound to.

The intent id hashes the task, the command and the bound values with the
executor's formula, so a retry, a re-plan or a resumed task finds the earlier
send in the ledger instead of repeating it (§14.11.2). Single-use tokens alone
do not stop that: a fresh token for the same act replays it (arXiv:2608.01710).
A pause card is bound to a digest of what the person saw (command, values,
sources, amounts), not to evidence ids or read times, so a card prepared again
with the same values still matches its answer (§14.7's offline yes), and any
change does not.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from ..ports import BoundArg
from ..schema import (Approval, Intent, Limit, OperationKey, PauseAnswer, PauseCard, PauseRecord, TimedValue,
                      canonical_json, jsonable)

__all__ = ["approval_from", "bound_args", "card_binding", "digest", "intent_id", "same_bound"]


def digest(data: Any) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


def bound_args(args: Mapping[str, BoundArg]) -> dict[str, Any]:
    """Each argument as sent, a secret only by its handle."""

    return {name: arg.handle or jsonable(arg.value) for name, arg in sorted(args.items())}


def intent_id(task_id: str, capability_id: str, args: Mapping[str, BoundArg]) -> str:
    return f"intent_{digest([task_id, capability_id, bound_args(args)])[:32]}"


def card_binding(card: PauseCard) -> str:
    effect = card.side_effect.value if card.side_effect else None
    operation = card.operation.to_dict() if card.operation else None
    lines = [[line.label, jsonable(line.value), line.source.value if line.source else None, line.from_caller]
             for line in card.lines]
    bound = [[value.name, jsonable(value.value)] for value in card.bound]
    return digest([card.reason.value, card.capability, card.intent_id, operation, effect, card.site, lines, bound])


def same_bound(first: Sequence[TimedValue], second: Sequence[TimedValue]) -> bool:
    return canonical_json([[v.name, jsonable(v.value)] for v in first]) == canonical_json(
        [[v.name, jsonable(v.value)] for v in second])


def approval_from(record: PauseRecord, answer: PauseAnswer, *, operation: OperationKey, intent: str,
                  bound: Sequence[TimedValue]) -> Approval:
    """The person's recorded yes as an intent: every bound value must be unchanged at commit."""

    limits = tuple(Limit(name=value.name) for value in bound if value.name)
    return Approval(
        intent=Intent(card=record.id, operation=operation, intent_id=intent, bound=tuple(bound), limits=limits,
                      expires=record.expires_at, answered_on=answer.device),
        version_seen=answer.version_seen, given_at=answer.at)
