"""What the run facts say, computed by one function and never set by the code that ran a step (§17.4.3).

The function is :func:`~hydra_aci.core.schema.compute_status`; this module only
turns records (effect ledger, task nodes, values) into its facts, and states the
outcome a person reads first (§17.4.6).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Literal

from ..schema import (EffectEntry, EffectState, Evidence, NodeOutcome, RunStatus, StatusReport, TaskNode, TimedValue,
                      Verdict, WriteOutcome, WriteState, compute_status)

__all__ = ["evidence_counts", "headline", "node_outcomes", "run_status", "write_outcomes"]

run_status = compute_status
"""The one function (§17.4.3): there is deliberately no other way to set a status."""

_WRITES = {EffectState.ATTEMPTING: WriteState.UNCONFIRMED, EffectState.UNCONFIRMED: WriteState.UNCONFIRMED,
           EffectState.CONFIRMED: WriteState.CONFIRMED, EffectState.MISMATCH: WriteState.MISMATCH,
           EffectState.FAILED: WriteState.FAILED, EffectState.UNDONE: WriteState.FAILED}


def write_outcomes(effects: Iterable[EffectEntry], *, declined: Sequence[str] = (),
                   not_sent: Sequence[str] = ()) -> list[WriteOutcome]:
    """Each ledger entry, plus writes the person declined or that were prepared and never sent."""

    outcomes = [WriteOutcome(_WRITES[e.state], e.intent_id,
                             f"{e.operation.verb.value} {e.operation.entity} on {e.site}"
                             + (" was cancelled again" if e.state is EffectState.UNDONE else ""))
                for e in effects]
    outcomes += [WriteOutcome(WriteState.DECLINED, detail=item) for item in declined]
    outcomes += [WriteOutcome(WriteState.PREPARED, detail=item) for item in not_sent]
    return outcomes


def node_outcomes(nodes: Iterable[TaskNode], failures: Mapping[str, str] | None = None) -> list[NodeOutcome]:
    failures = failures or {}
    return [NodeOutcome(id=n.id, status=n.status, detail=failures.get(n.id, n.goal)) for n in nodes]


def headline(status: RunStatus) -> Literal["done", "not finished", "failed"]:
    """Done only when verified; not finished is the default for anything unconfirmed."""

    if status is RunStatus.VERIFIED:
        return "done"
    return "failed" if status in (RunStatus.BLOCKED, RunStatus.FAILED) else "not finished"


def evidence_counts(values: Sequence[TimedValue], evidence: Mapping[str, Evidence]) -> str:
    """"6 fields, 4 confirmed on the page, 2 not confirmed" (SAF-133)."""

    def confirmed(value: TimedValue) -> bool:
        record = evidence.get(value.evidence)
        return record is not None and (record.check.post is Verdict.PASSED or record.action.verb == "confirm")

    sure = sum(1 for v in values if confirmed(v))
    plural = "" if len(values) == 1 else "s"
    return f"{len(values)} field{plural}, {sure} confirmed on the page, {len(values) - sure} not confirmed"


__all__ += ["StatusReport"]
