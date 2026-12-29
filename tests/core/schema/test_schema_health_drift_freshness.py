"""Health, validation, drift and freshness formulas (§15.3, §15.4, §15.8)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from hydra_aci.core import schema as s
from hydra_aci.core.testing import START, make_timed

VALIDATED = s.ValidationRecord(state=s.DescriptorState.VALIDATED)


def test_health_is_the_weighted_history_of_outcomes() -> None:
    """h' = 0.8h + 0.2r with r = 1, 0.5 (after repair), 0; starts 0.8."""

    assert s.next_health(0.8, s.Outcome.VERIFIED) == pytest.approx(0.84)
    assert s.next_health(0.8, s.Outcome.VERIFIED_AFTER_REPAIR) == pytest.approx(0.74)
    once = VALIDATED.record_use(s.Outcome.FAILED, START)
    assert once.health == pytest.approx(0.64) and not once.demoted
    assert once.offer_level(START) is s.OfferLevel.UNVALIDATED
    twice = once.record_use(s.Outcome.FAILED, START)
    assert twice.demoted and twice.offer_level(START) is s.OfferLevel.DEMOTED
    assert VALIDATED.offer_level(START) is s.OfferLevel.VALIDATED
    assert twice.revalidate(START).offer_level(START) is s.OfferLevel.VALIDATED


def test_three_straight_failures_demote_even_from_high_health() -> None:
    record = VALIDATED.evolve(health=1.0)
    for _ in range(3):
        record = record.record_use(s.Outcome.FAILED, START)
    assert record.consecutive_failures == 3 and record.demoted


def test_retirement_after_rejected_repairs_or_a_month_unvalidated() -> None:
    record = VALIDATED
    for _ in range(5):
        record = record.record_repair(accepted=False)
    assert record.offer_level(START) is s.OfferLevel.RETIRED
    idle = VALIDATED.record_use(s.Outcome.FAILED, START).record_use(s.Outcome.FAILED, START)
    assert not idle.is_retired(START + timedelta(days=29))
    assert idle.is_retired(START + timedelta(days=30))


def test_validation_needs_fresh_sessions_and_answered_pauses() -> None:
    """Table 40: one run never validates a learned act; warm state is not validation."""

    def run(**kw):
        return s.ValidationRun(at=START, verdict=s.Verdict.PASSED, **kw)

    warm = run(pause_answered=True)
    fresh = run(pause_answered=True, fresh_session=True)
    assert not s.satisfies_validation(s.ValidationKind.LEARNED_ACT, [fresh])
    assert not s.satisfies_validation(s.ValidationKind.LEARNED_ACT, [warm, warm])
    assert s.satisfies_validation(s.ValidationKind.LEARNED_ACT, [warm, fresh])
    assert not s.satisfies_validation(s.ValidationKind.LEARNED_READ, [run()])
    same = run(fresh_session=True, params_digest="a")
    assert not s.satisfies_validation(s.ValidationKind.WORKFLOW_READS, [same, same])
    assert s.satisfies_validation(s.ValidationKind.WORKFLOW_READS,
                                  [same, run(fresh_session=True, params_digest="b")])


@pytest.mark.parametrize("kwargs,level", [
    ({"elements": [s.ElementReading(recorded=1.0, best=0.9, runner_up=0.2)]}, s.DriftLevel.HEALTHY),
    ({"elements": [s.ElementReading(recorded=0.9, best=0.75, runner_up=0.2)]}, s.DriftLevel.DRIFTING),  # 0.17
    ({"elements": [s.ElementReading(recorded=0.7, best=0.66, runner_up=0.62)]}, s.DriftLevel.DRIFTING),  # margin
    ({"elements": [s.ElementReading(recorded=1.0, best=0.65, runner_up=0.1)]}, s.DriftLevel.BROKEN),  # 0.35
    ({"elements": [s.ElementReading(recorded=0.8, best=0.74, runner_up=0.1, write=True)]}, s.DriftLevel.BROKEN),
    ({"elements": [s.ElementReading(recorded=0.6, best=0.55, runner_up=0.1)]}, s.DriftLevel.BROKEN),
    ({"recorded_fields": {"$.a", "$.b"}, "observed_fields": {"$.a"}, "bound_fields": {"$.b"}},
     s.DriftLevel.BROKEN),
    ({"route_drift": True}, s.DriftLevel.BROKEN),
    ({"label_changed": True}, s.DriftLevel.BROKEN),
])
def test_drift_levels(kwargs: dict, level: s.DriftLevel) -> None:
    """Table 41, including the doc's open case (an unresolved read is broken)."""

    assert s.assess_drift(**kwargs).level is level


def test_binding_thresholds_are_stricter_for_writes() -> None:
    assert s.meets_binding_threshold(0.62, 0.54, write=False)
    assert not s.meets_binding_threshold(0.74, 0.10, write=True)
    assert not s.meets_binding_threshold(0.90, 0.80, write=True)
    assert s.element_score(1, 1, 1) == pytest.approx(1.0)
    assert s.shape_drift({"a", "b"}, {"a", "c"}) == pytest.approx(2 / 3)


@pytest.mark.parametrize("cls,window", [
    ("live_inventory", 60), ("price", 900), ("balance_status", 3600), ("schedule", 86400),
    ("slow_record", 86400), ("rare_record", 30 * 86400), ("write_bound", 0),
])
def test_freshness_windows(cls: str, window: int) -> None:
    """Table 80."""

    assert s.freshness_window(s.FreshnessClass(cls)) == window
    assert s.freshness_window(s.FreshnessClass(cls), {s.FreshnessClass(cls): window * 2}) == window


def test_status_is_computed_at_return_and_a_dossier_only_tightens() -> None:
    """SCH-28, SCH-30, LRN-81: fresh until T, stale after; never lengthened."""

    value = make_timed()
    fresh = value.at_return(START + timedelta(minutes=14))
    assert fresh.status is s.FreshnessStatus.FRESH and fresh.fresh_until == START + timedelta(minutes=15)
    assert value.at_return(START + timedelta(minutes=16)).status is s.FreshnessStatus.STALE
    tight = {s.FreshnessClass.PRICE: 60.0}
    assert value.at_return(START + timedelta(minutes=2), tight).status is s.FreshnessStatus.STALE
    bound = value.revalidated(START + timedelta(hours=1))
    assert bound.status is s.FreshnessStatus.CURRENT and bound.read_at == START + timedelta(hours=1)
    with pytest.raises(ValidationError):
        value.evolve(status=s.FreshnessStatus.FRESH)
    with pytest.raises(ValidationError):
        s.TimedValue(value=1, class_="price", evidence="e")  # no untimed values
    assert s.verified_as_of([bound, value], START + timedelta(days=1)) == START
