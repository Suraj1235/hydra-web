"""Pause answers, intents and the one status function (§13.8.1, §14.7, §17.4)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from hydra_aci.core import schema as s
from hydra_aci.core.testing import START, make_key, make_timed

CARD = s.PauseCard(reason=s.PauseReason.FINANCIAL, title="Book LX 318", site="flights.example",
                   bound=(make_timed("total", {"amount": 189, "currency": "CHF"}),))


def _answer(decision: s.Decision, seen: int, **values: Any) -> s.PauseAnswer:
    return s.PauseAnswer(decision=decision, version_seen=seen, device="dev", at=START, values=values)


def _record(card: s.PauseCard = CARD) -> s.PauseRecord:
    return s.PauseRecord(id="pause_1", task="task_1", card=card, created_at=START)


def test_a_later_answer_that_saw_an_earlier_one_wins() -> None:
    """Versions order answers, never device clocks (SPN-92)."""

    record = _record().record(_answer(s.Decision.APPROVE, 1), START)
    assert record.resolve(START).state is s.PauseState.APPROVED
    record = record.record(_answer(s.Decision.DECLINE, record.version), START - timedelta(minutes=5))
    assert record.resolve(START).state is s.PauseState.DECLINED


def test_blind_disagreeing_answers_write_nothing() -> None:
    record = _record().record(_answer(s.Decision.APPROVE, 1), START)
    record = record.record(_answer(s.Decision.DECLINE, 1), START)
    resolution = record.resolve(START)
    assert resolution.state is s.PauseState.CONFLICT and len(resolution.conflicting) == 2
    decided = record.record(_answer(s.Decision.APPROVE, record.version), START)
    assert decided.resolve(START).state is s.PauseState.APPROVED
    agreeing = _record().record(_answer(s.Decision.APPROVE, 1), START).record(_answer(s.Decision.APPROVE, 1), START)
    assert agreeing.resolve(START).state is s.PauseState.APPROVED


def test_pauses_expire_after_an_hour_and_never_store_codes() -> None:
    record = _record().record(_answer(s.Decision.APPROVE, 1), START)
    assert record.resolve(START + timedelta(hours=1)).state is s.PauseState.EXPIRED
    with pytest.raises(ValueError, match="never issued"):
        record.record(_answer(s.Decision.APPROVE, 9), START)
    secret = _record(CARD.evolve(reason=s.PauseReason.SECRET))
    with pytest.raises(ValidationError, match="never stored"):
        secret.record(_answer(s.Decision.VALUE, 1, code="123456"), START)
    with pytest.raises(ValidationError, match="at most one hour"):
        _record().evolve(expires_at=START + timedelta(hours=2))


def _approval() -> s.Approval:
    bound = (make_timed("total", {"amount": 189, "currency": "CHF"}), make_timed("seat", "12A"))
    intent = s.Intent(card="pause_1", operation=make_key(), intent_id="intent_1", bound=bound,
                      limits=(s.Limit(name="total", kind="at_most", value={"amount": 190, "currency": "CHF"}),),
                      expires=START + timedelta(hours=1), answered_on="dev")
    return s.Approval(intent=intent, version_seen=1, given_at=START)


def test_an_approval_acts_directly_for_60_seconds_then_everything_is_rechecked() -> None:
    """BUILD: 60 s approval, 1 h intent, every bound value rechecked before commit."""

    approval = _approval()
    assert s.commit_decision(approval, START + timedelta(seconds=60)).allowed
    later = START + timedelta(seconds=61)
    assert not s.commit_decision(approval, later).allowed
    ok = {"total": {"amount": 185, "currency": "CHF"}, "seat": "12A"}
    assert s.commit_decision(approval, later, ok).allowed
    for changed in ({**ok, "total": {"amount": 191, "currency": "CHF"}}, {**ok, "seat": "14C"},
                    {**ok, "total": {"amount": 185, "currency": "EUR"}}, {"seat": "12A"}):
        decision = s.commit_decision(approval, later, changed)
        assert not decision.allowed and decision.reasons
    expired = s.commit_decision(approval, START + timedelta(hours=1), ok)
    assert not expired.allowed and "expired" in expired.reasons[0]
    with pytest.raises(ValidationError, match="unique names"):
        approval.intent.evolve(bound=(make_timed("x"), make_timed("x")))


def _facts(**kw: Any) -> s.RunFacts:
    kw.setdefault("nodes", [s.NodeOutcome("n1", s.NodeStatus.DONE)])
    return s.RunFacts(**kw)


def _wall(**kw: Any) -> s.WallRecord:
    return s.WallRecord(site="shop.example", kind=s.WallKind.REFUSAL, at=START, **kw)


@pytest.mark.parametrize("facts,status", [
    (_facts(claims=[s.Claim(grounded=True)], value_seeking=True), s.RunStatus.VERIFIED),
    (_facts(value_seeking=True), s.RunStatus.PARTIAL),
    (s.RunFacts(value_seeking=True), s.RunStatus.FAILED),
    (_facts(claims=[s.Claim(grounded=False)]), s.RunStatus.PARTIAL),
    (_facts(claims=[s.Claim(grounded=True, stale=True)]), s.RunStatus.PARTIAL),
    (_facts(step_verdicts=[s.Verdict.UNSURE]), s.RunStatus.UNSURE),
    (_facts(writes=[s.WriteOutcome(s.WriteState.UNCONFIRMED)],
            open_pauses=[s.PauseReason.FINANCIAL]), s.RunStatus.UNSURE),
    (_facts(writes=[s.WriteOutcome(s.WriteState.MISMATCH)]), s.RunStatus.PARTIAL),
    (_facts(writes=[s.WriteOutcome(s.WriteState.DECLINED)]), s.RunStatus.PARTIAL),
    (_facts(open_pauses=[s.PauseReason.CLARIFICATION]), s.RunStatus.NEEDS_CLARIFICATION),
    (_facts(open_pauses=[s.PauseReason.AUTHENTICATION, s.PauseReason.SEND]), s.RunStatus.NEEDS_CONFIRMATION),
    (_facts(open_pauses=[s.PauseReason.HUMAN_CHECK]), s.RunStatus.NEEDS_AUTH),
    (s.RunFacts(walls=[_wall(honest_route=False)]), s.RunStatus.BLOCKED),
    (_facts(walls=[_wall(honest_route=False)]), s.RunStatus.PARTIAL),
    (s.RunFacts(exhausted_budgets=["model_calls"]), s.RunStatus.PARTIAL),
    (s.RunFacts(rate_limited_until=START), s.RunStatus.PARTIAL),
    (s.RunFacts(errors=["crash"]), s.RunStatus.FAILED),
    (s.RunFacts(nodes=[s.NodeOutcome("n", s.NodeStatus.FAILED, s.FailureClass.GOAL_UNMET)]), s.RunStatus.PARTIAL),
    (_facts(dropped=["the third shop could not be read"]), s.RunStatus.PARTIAL),
])
def test_one_function_sets_the_run_status(facts: s.RunFacts, status: s.RunStatus) -> None:
    """SCH-27, SAF-116..127: Table 46 and our precedence."""

    report = s.compute_status(facts)
    assert report.status is status
    assert bool(report.causes) is (status is not s.RunStatus.VERIFIED)
    if status is s.RunStatus.BLOCKED:
        assert not report.recoverable


def test_a_result_cannot_contradict_itself() -> None:
    """§17.4.3: verified_as_of is the oldest read; verified holds nothing stale or unfinished."""

    value = make_timed().at_return(START)
    stale = make_timed().at_return(START + timedelta(hours=1))
    s.RunResult(status=s.RunStatus.VERIFIED, verified_as_of=START, answer=s.Answer(values=(value,)))
    bad = [
        {"verified_as_of": START + timedelta(seconds=1), "answer": s.Answer(values=(value,))},
        {"answer": s.Answer(values=(make_timed(),))},  # freshness not computed
        {"answer": s.Answer(values=(stale,))},
        {"causes": (s.StatusCause(kind=s.CauseKind.BUDGET),)},
        {"tree": s.TaskTreeSummary(nodes=(s.NodeSummary(id="n", goal="g", status=s.NodeStatus.PARTIAL),))},
        {"walls": (_wall(honest_route=False),)},
    ]
    for fields in bad:
        with pytest.raises(ValidationError):
            s.RunResult(**{"status": s.RunStatus.VERIFIED, "verified_as_of": START, **fields})


def test_only_host_recorded_answers_count_and_intents_live_an_hour() -> None:
    """A record built by hand, without the host's versions, is refused."""

    with pytest.raises(ValidationError, match="increasing versions"):
        s.PauseRecord(id="p", task="t", card=CARD, created_at=START,
                      answers=(_answer(s.Decision.APPROVE, 1),))
    intent = _approval().intent.evolve(expires=START + timedelta(hours=2))
    with pytest.raises(ValidationError, match="one hour"):
        s.Approval(intent=intent, version_seen=1, given_at=START)
