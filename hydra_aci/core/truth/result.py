"""The run result, built from records (§11.8, §17.1, §17.4).

Why one builder: every value in a result comes from an evidence record and
carries its read time; the status is computed from claims, writes, pauses and
walls; anything asked for and not done is listed, never narrowed in silence.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from ..ports import Clock, EvidenceStore, ExecutionContext, Sentence
from ..schema import (PERSON, Answer, ArtifactRef, Caller, Claim, Cost, EffectEntry, Evidence,
                      FreshnessStatus, NodeSummary, PauseRecord, PauseState, RunFacts, RunResult, RunStatus, TaskNode,
                      TaskTreeSummary, TimedValue, Verdict, WallRecord, verified_as_of)
from ..schema.keys import CapabilityId
from .status import evidence_counts, headline, node_outcomes, run_status, write_outcomes
from .values import RereadPass, at_return

__all__ = ["ResultBuilder", "RunRecord", "person_summary"]


@dataclass(frozen=True)
class RunRecord:
    """Everything a finished (or stopped) run holds."""

    asked_by: Caller = PERSON
    value_seeking: bool = False
    answer_text: str = ""
    values: Sequence[TimedValue] = ()
    write_values: Sequence[TimedValue] = ()  # what each write's read-back showed (SAF-130)
    removed: Sequence[tuple[Sentence, str]] = ()  # ungrounded sentences and why
    missing: Sequence[str] = ()  # placeholders no step produced
    dropped: Sequence[str] = ()  # asked for and not done
    nodes: Sequence[TaskNode] = ()
    root: str | None = None
    effects: Sequence[EffectEntry] = ()
    declined: Sequence[str] = ()
    not_sent: Sequence[str] = ()
    verdicts: Sequence[Verdict] = ()  # verdicts still standing after recovery
    pauses: Sequence[PauseRecord] = ()
    walls: Sequence[WallRecord] = ()
    cost: Cost = Cost()
    learned: Sequence[CapabilityId] = ()
    artifacts: Sequence[ArtifactRef] = ()
    budgets: Sequence[str] = ()  # exhausted budgets, by name
    rate_limited_until: datetime | None = None
    errors: Sequence[str] = ()
    cancelled: bool = False


class ResultBuilder:
    def __init__(self, evidence: EvidenceStore, *, clock: Clock, rereader: RereadPass | None = None) -> None:
        self.evidence, self.clock, self.rereader = evidence, clock, rereader

    async def _records(self, values: Sequence[TimedValue]) -> dict[str, Evidence]:
        found: dict[str, Evidence] = {}
        for value in values:
            for evidence_id in (value.evidence, *value.derived_from):
                if evidence_id not in found:
                    record = await self.evidence.get_evidence(evidence_id)
                    if record is not None:
                        found[evidence_id] = record
        return found

    async def build(self, record: RunRecord, *, context: ExecutionContext | None = None,
                    max_age_s: float | None = None) -> RunResult:
        unique: dict[tuple[str | None, str], TimedValue] = {}
        for value in (*record.values, *record.write_values):
            unique.setdefault((value.name, value.evidence), value)
        returned = await at_return(tuple(unique.values()), clock=self.clock, rereader=self.rereader,
                                   context=context, max_age_s=max_age_s)
        records = await self._records(returned.values)
        claims = [Claim(grounded=v.evidence in records and all(d in records for d in v.derived_from),
                        stale=v.status is FreshnessStatus.STALE or (v.name or v.evidence) in returned.too_old,
                        name=v.name or v.evidence)
                  for v in returned.values]
        claims += [Claim(grounded=False, name=name) for name in record.missing]
        dropped = [*record.dropped, *(f"not found: {name}" for name in record.missing)]
        now = self.clock.now()
        open_pauses = tuple(p.card.reason for p in record.pauses
                            if p.resolve(now).state in (PauseState.OPEN, PauseState.CONFLICT))
        report = run_status(RunFacts(
            value_seeking=record.value_seeking, claims=claims,
            writes=write_outcomes(record.effects, declined=record.declined, not_sent=record.not_sent),
            nodes=node_outcomes(record.nodes), step_verdicts=record.verdicts, open_pauses=open_pauses,
            walls=record.walls, exhausted_budgets=record.budgets, rate_limited_until=record.rate_limited_until,
            dropped=dropped, errors=record.errors, cancelled=record.cancelled))
        text = record.answer_text
        if record.removed:
            text += "".join(f"\n(removed: {reason})" for _, reason in record.removed)
        answer = Answer(text=text[:65_000], values=returned.values) if text or returned.values else None
        tree = TaskTreeSummary(root=record.root, nodes=tuple(
            NodeSummary(id=n.id, goal=n.goal, status=n.status, children=n.children) for n in record.nodes))
        return RunResult(status=report.status, verified_as_of=verified_as_of(returned.values, now),
                         asked_by=record.asked_by, answer=answer, artifacts=tuple(record.artifacts), tree=tree,
                         pauses=tuple(record.pauses), walls=tuple(record.walls), cost=record.cost,
                         learned=tuple(record.learned), causes=report.causes)


def person_summary(result: RunResult, evidence: Mapping[str, Evidence]) -> str:
    """The first lines a person reads: outcome, counts, what is stale and what was not done."""

    values = result.answer.values if result.answer else ()
    lines: list[str] = [headline(result.status)]
    if values:
        lines.append(evidence_counts(values, evidence))
    for value in values:
        if value.status is FreshnessStatus.STALE:
            lines.append(f"{value.name}: read {value.read_at:%Y-%m-%d %H:%M} UTC, stale")
    if result.status is not RunStatus.VERIFIED:
        lines += [f"- {c.kind.value}: {c.detail}" if c.detail else f"- {c.kind.value}" for c in result.causes]
    return "\n".join(lines)
