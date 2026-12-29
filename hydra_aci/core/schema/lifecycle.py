"""Descriptor states, validation records and health (§11.10.3, §15.3, §15.4.5).

Why: what a descriptor may be used for grows with its state, and health
(h' = 0.8h + 0.2r) decides whether it is still offered as validated. A
command failing its check is not used.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final

from pydantic import Field

from . import constants
from .base import Id, SchemaModel, ShortText, Timestamp
from .enums import Verdict


class DescriptorState(StrEnum):
    OBSERVED = "observed"  # seen, no template yet: usable for nothing
    CANDIDATE = "candidate"  # reads in the run that found it; never a write, never served
    VALIDATED = "validated"  # any read, and a write's prepare step
    ADMITTED = "admitted"  # every later run, the plan's list, served out

    def may_advance_to(self, to: DescriptorState) -> bool:
        order = list(DescriptorState)
        return order.index(to) == order.index(self) + 1


class Use(StrEnum):
    READ_SAME_RUN = "read_same_run"
    READ = "read"
    PREPARE_WRITE = "prepare_write"
    PLAN_LIST = "plan_list"
    SERVE = "serve"  # MCP, command line, SDKs, WebMCP


ALLOWED_USES: Final[dict[DescriptorState, frozenset[Use]]] = {
    DescriptorState.OBSERVED: frozenset(),
    DescriptorState.CANDIDATE: frozenset({Use.READ_SAME_RUN}),
    DescriptorState.VALIDATED: frozenset({Use.READ_SAME_RUN, Use.READ, Use.PREPARE_WRITE}),
    DescriptorState.ADMITTED: frozenset(Use),
}


class ValidationKind(StrEnum):
    """Table 40."""

    PUBLISHED_READ = "published_read"
    LEARNED_READ = "learned_read"
    LEARNED_ACT = "learned_act"
    WORKFLOW_READS = "workflow_reads"
    WORKFLOW_ACTS = "workflow_acts"


class ValidationRun(SchemaModel):
    at: Timestamp
    verdict: Verdict
    fresh_session: bool = False
    pause_answered: bool = False
    params_digest: ShortText | None = None
    evidence: tuple[Id, ...] = ()


def satisfies_validation(kind: ValidationKind, runs: Sequence[ValidationRun]) -> bool:
    """Whether ``runs`` validate a command of this kind (re-runs use a fresh session)."""

    passed = [r for r in runs if r.verdict is Verdict.PASSED]
    if any(r.verdict is Verdict.FAILED for r in runs[-2:]):
        return False
    fresh = [r for r in passed if r.fresh_session]
    if kind is ValidationKind.PUBLISHED_READ:
        return bool(passed)
    if kind is ValidationKind.LEARNED_READ:
        return bool(fresh)
    if kind is ValidationKind.LEARNED_ACT:
        return len(passed) >= 2 and bool(fresh) and all(r.pause_answered for r in passed)
    if kind is ValidationKind.WORKFLOW_READS:
        return len(passed) >= 2 and bool(fresh) and len({r.params_digest for r in passed}) >= 2
    return len(passed) >= 2 and bool(fresh) and all(r.pause_answered for r in passed)


class Outcome(StrEnum):
    """The r in h' = 0.8h + 0.2r: 1, 0.5 (only after repair) or 0."""

    VERIFIED = "verified"
    VERIFIED_AFTER_REPAIR = "verified_after_repair"
    FAILED = "failed"

    @property
    def reward(self) -> float:
        return {"verified": 1.0, "verified_after_repair": 0.5, "failed": 0.0}[self.value]


def next_health(health: float, outcome: Outcome) -> float:
    return constants.HEALTH_KEEP * health + constants.HEALTH_GAIN * outcome.reward


class OfferLevel(StrEnum):
    VALIDATED = "validated"  # offered as validated (h >= .8)
    UNVALIDATED = "unvalidated"  # usable after a feasibility check, reported so
    DEMOTED = "demoted"  # h < .6 or 3 straight failures: shortlisted, re-validate
    RETIRED = "retired"  # never offered, kept


class ValidationRecord(SchemaModel):
    """Validation state and health, per capability or per layout."""

    state: DescriptorState = DescriptorState.CANDIDATE
    kind: ValidationKind | None = None
    health: Annotated[float, Field(ge=0.0, le=1.0)] = constants.HEALTH_INITIAL
    consecutive_failures: Annotated[int, Field(ge=0)] = 0
    rejected_repairs: Annotated[int, Field(ge=0)] = 0
    demoted: bool = False
    validated_at: Timestamp | None = None
    last_verified_at: Timestamp | None = None
    unvalidated_since: Timestamp | None = None
    runs: tuple[ValidationRun, ...] = ()
    unseen_params: tuple[str, ...] = ()  # published inputs not yet seen in use (merge)
    results_disagree: bool = False  # learned vs published: not validated until they agree

    def record_use(self, outcome: Outcome, at: datetime) -> ValidationRecord:
        """Health after one use; demotes below .6 or after 3 consecutive failures."""

        health = next_health(self.health, outcome)
        streak = self.consecutive_failures + 1 if outcome is Outcome.FAILED else 0
        demoted = self.demoted or health < constants.HEALTH_DEMOTE_BELOW - 1e-9 \
            or streak >= constants.HEALTH_DEMOTE_STREAK
        return self.evolve(
            health=health, consecutive_failures=streak, demoted=demoted,
            last_verified_at=self.last_verified_at if outcome is Outcome.FAILED else at,
            unvalidated_since=self.unvalidated_since or (at if demoted else None),
        )

    def record_repair(self, accepted: bool) -> ValidationRecord:
        return self.evolve(rejected_repairs=0 if accepted else self.rejected_repairs + 1)

    def revalidate(self, at: datetime) -> ValidationRecord:
        """A successful re-validation: validated again and no longer demoted."""

        state = self.state if self.state is DescriptorState.ADMITTED else DescriptorState.VALIDATED
        return self.evolve(state=state, demoted=False, consecutive_failures=0, validated_at=at,
                           unvalidated_since=None, results_disagree=False,
                           health=max(self.health, constants.HEALTH_INITIAL))

    def is_retired(self, now: datetime) -> bool:
        """5 rejected repairs in a row, or 30 days unvalidated without a verified use."""

        if self.rejected_repairs >= constants.RETIRE_REJECTED_REPAIRS:
            return True
        validated = self.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED) and not self.demoted
        if validated or self.unvalidated_since is None:
            return False
        latest = max(t for t in (self.unvalidated_since, self.last_verified_at) if t is not None)
        return now - latest >= timedelta(days=constants.RETIRE_UNVALIDATED_DAYS)

    def offer_level(self, now: datetime) -> OfferLevel:
        if self.is_retired(now):
            return OfferLevel.RETIRED
        if self.demoted or self.health < constants.HEALTH_DEMOTE_BELOW - 1e-9:
            return OfferLevel.DEMOTED
        if (self.state in (DescriptorState.VALIDATED, DescriptorState.ADMITTED)
                and self.health >= constants.HEALTH_OFFERED - 1e-9 and not self.results_disagree):
            return OfferLevel.VALIDATED
        return OfferLevel.UNVALIDATED
