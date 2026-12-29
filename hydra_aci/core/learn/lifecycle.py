"""Validation runs, health after a use, demotion, retirement and workflow health (§15.3-15.5).

Why pure functions: the same rules run inside one store transaction for a use,
a validation and a repair, so no path can promote a command another path would
refuse. Readings from BUILD.md and the spec's open points:

* h' = 0.8h + 0.2r on every use; offered as validated at h >= .8, demoted below
  .6 or after 3 consecutive failures, retired after 5 rejected repairs or 30
  days unvalidated without a verified use.
* A demoted command is validated again only by runs made after it was demoted.
* Validation needs an exact postcondition on the command and on every step that
  acts (LRN-50).
* A workflow is as healthy as its weakest part (LRN-63); a part that is demoted
  or retired takes the workflow's validated status with it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime

from ..schema import (Availability, Capability, DescriptorState, Layout, OfferLevel, Outcome, ValidationKind,
                      ValidationRecord, ValidationRun, Verb, Verdict, WorkflowBinding, constants,
                      satisfies_validation)

KEPT_RUNS = 20
# Verbs that only look: they need no postcondition of their own.
_LOOKING = frozenset({Verb.FIND, Verb.READ, Verb.WAIT, Verb.SCROLL})


def weak_steps(capability: Capability) -> tuple[int, ...]:
    """Guided steps that act without an exact postcondition (they block validation, LRN-50)."""

    return tuple(index for index, step in enumerate(capability.steps)
                 if step.human is not None and step.human.verb not in _LOOKING and not step.expect.is_exact)


def checkable(capability: Capability) -> bool:
    """Nothing is missing for validation: a binding, steps, an exact postcondition, no weak step."""

    return not capability.missing_for_validation() and not weak_steps(capability)


def validation_kind(capability: Capability) -> ValidationKind:
    """Table 40. A request that first looks its values up is a workflow of reads."""

    write = capability.side_effect.is_write
    derived = any(getattr(value, "request", None) is not None
                  for binding in capability.request_bindings() for value in getattr(binding, "derived", ()))
    if isinstance(capability.binding, WorkflowBinding) or derived:
        return ValidationKind.WORKFLOW_ACTS if write else ValidationKind.WORKFLOW_READS
    if write:
        return ValidationKind.LEARNED_ACT
    return ValidationKind.PUBLISHED_READ if capability.source.is_published else ValidationKind.LEARNED_READ


def add_run(capability: Capability, run: ValidationRun) -> Capability:
    """Record one validation run and promote the command when its kind's rule is met."""

    record = capability.validation
    computed = validation_kind(capability)
    stricter_kind = computed in (ValidationKind.WORKFLOW_READS, ValidationKind.WORKFLOW_ACTS)
    kind = computed if stricter_kind else record.kind or computed
    record = record.evolve(kind=kind, runs=(*record.runs, run)[-KEPT_RUNS:])
    counted = [r for r in record.runs
               if not record.demoted or record.unvalidated_since is None or r.at >= record.unvalidated_since]
    if run.verdict is Verdict.FAILED:
        if record.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED) and not record.demoted:
            record = record.evolve(demoted=True, unvalidated_since=run.at)
    elif run.verdict is Verdict.PASSED and satisfies_validation(kind, counted) and checkable(capability) \
            and not record.results_disagree:
        if record.demoted:
            record = record.revalidate(run.at)
        elif record.state in (DescriptorState.OBSERVED, DescriptorState.CANDIDATE):
            record = record.evolve(state=DescriptorState.VALIDATED, validated_at=run.at, unvalidated_since=None)
        record = record.evolve(last_verified_at=run.at)
    return capability.evolve(validation=record)


def _same_layout(a: Layout | None, b: Layout | None) -> bool:
    return a is not None and b is not None and a.form_factor == b.form_factor and a.same_page_as(b)


def after_use(capability: Capability, outcome: Outcome, *, at: datetime, layout: Layout | None = None,
              session_started: datetime | None = None) -> Capability:
    """Health, demotion and retirement after one real use.

    A confirmed use of an unvalidated write is one clean run with the person's
    pause answered: an unvalidated write never runs without it (§16.4).
    """

    unvalidated_write = capability.side_effect.is_write \
        and capability.validation.offer_level(at) is not OfferLevel.VALIDATED
    record = capability.validation.record_use(outcome, at)
    used = capability.evolve(
        validation=record,
        layouts=tuple(entry.evolve(validation=entry.validation.record_use(outcome, at))
                      if _same_layout(entry.layout, layout) else entry for entry in capability.layouts),
        alternate_bindings=tuple(entry.evolve(validation=entry.validation.record_use(outcome, at))
                                 if _same_layout(entry.layout, layout) else entry
                                 for entry in capability.alternate_bindings),
    )
    if unvalidated_write and outcome is not Outcome.FAILED:
        used = add_run(used, ValidationRun(at=at, verdict=Verdict.PASSED, fresh_session=True, pause_answered=True))
    elif outcome is Outcome.VERIFIED and used.validation.state is DescriptorState.CANDIDATE:
        # Table 40: a published read is validated when its call succeeds and the shape matches; a learned
        # read needs a second pass in a fresh session, which a later visit's use is.
        earlier = capability.validation.last_verified_at
        fresh = bool(earlier and session_started and earlier < session_started)
        kind = validation_kind(used)
        if kind is ValidationKind.PUBLISHED_READ or (kind is ValidationKind.LEARNED_READ and fresh):
            used = add_run(used, ValidationRun(at=at, verdict=Verdict.PASSED, fresh_session=fresh))
    return retire_if_due(used, at)


def retire_if_due(capability: Capability, at: datetime) -> Capability:
    """Retired commands are kept as history and never offered."""

    if capability.availability is not Availability.RETIRED and capability.validation.is_retired(at):
        return capability.evolve(availability=Availability.RETIRED)
    return capability


def parts_of(workflow: Capability) -> tuple[str, ...]:
    binding = workflow.binding
    return tuple(node.capability for node in binding.nodes) if isinstance(binding, WorkflowBinding) else ()


def workflow_health(workflow: Capability, parts: Mapping[str, Capability | None], at: datetime) -> Capability:
    """The workflow's record pulled down to its weakest part; a gone or retired part blocks it."""

    found: list[Capability | None] = [parts.get(part) for part in parts_of(workflow)]
    if not found:
        return workflow
    record: ValidationRecord = workflow.validation
    gone = any(part is None or part.availability is Availability.RETIRED for part in found)
    present: Sequence[Capability] = [part for part in found if part is not None]
    health = min((part.validation.health for part in present), default=0.0)
    broken = gone or any(part.validation.demoted for part in present) \
        or health < constants.HEALTH_DEMOTE_BELOW - 1e-9
    record = record.evolve(health=min(health, record.health) if not gone else 0.0,
                           demoted=record.demoted or broken,
                           unvalidated_since=record.unvalidated_since or (at if broken else None))
    availability = workflow.availability
    if gone and availability is Availability.AVAILABLE:
        availability = Availability.UNAVAILABLE
    return workflow.evolve(validation=record, availability=availability)
