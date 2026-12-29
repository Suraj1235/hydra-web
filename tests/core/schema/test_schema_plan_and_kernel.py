"""Plan operations, budgets and the kernel's tables (§11.6, §13.6, §13.8)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from hydra_aci.core import schema as s
from hydra_aci.core.testing import make_capability


@pytest.mark.parametrize("data", [
    {"ops": []},
    {"ops": [{"type": "eval", "code": "1"}]},
    {"ops": [{"type": "call", "cap": "book()"}]},
    {"ops": [{"type": "for_each", "over": {"type": "var", "name": "r"}, "item": "x", "max": 10_000,
              "body": [{"type": "sub", "node": "n"}]}]},
    {"ops": [{"type": "if", "cond": {"op": "eq", "left": {"type": "literal", "value": 1}}, "then": []}]},
    {"ops": [{"type": "human", "step": {"verb": "swipe"}}]},
    {"ops": [{"type": "done", "answer": {"text": "{__import__('os')}"}}]},
])
def test_plans_hold_no_code_and_only_bounded_loops(data: dict[str, Any]) -> None:
    """SCH-22, SPN-08: unknown ops, unbounded loops and code are refused."""

    with pytest.raises(ValidationError):
        s.PlanProgram.model_validate(data)


def test_plans_are_walked_and_bounded_in_nesting() -> None:
    inner: tuple[s.PlanOp, ...] = (s.CallOp(cap=make_capability().id),)
    for _ in range(s.constants.PLAN_MAX_NESTING):
        inner = (s.IfOp(cond=s.Predicate(op="empty", left=s.VarRef(name="r")), then=inner),)
    with pytest.raises(ValidationError, match="nested"):
        s.PlanProgram(ops=inner)
    program = s.PlanProgram(ops=inner[0].then)
    assert [path for path, _ in program.walk()][:2] == ["ops[0]", "ops[0].then[0]"]
    assert len(program.calls()) == 1
    assert s.template_refs("{{x}} {best.price} {r1[0]} {goal.city}") == (
        s.VarRef(name="best", path=("price",)), s.VarRef(name="r1", path=(0,)), s.GoalRef(key="city"))


def test_budgets_bound_calls_and_children_never_exceed_parents() -> None:
    """n + 2 + e + r, and exhaustion names the budget."""

    assert s.call_bound(1, extractor_reads=0, repairs=2) == 5
    parent = s.Budget(model_calls=5, wall_seconds=600)
    assert parent.covers(s.Budget(model_calls=5, wall_seconds=60))
    assert not parent.covers(s.Budget(model_calls=6, wall_seconds=60))
    assert not parent.covers(s.Budget(wall_seconds=60))
    used = s.Usage(model_calls=5, active_seconds=600, waited_seconds=10_000)
    assert parent.exhausted(used) == ("model_calls", "wall_seconds")


def test_only_table_35_transitions_happen() -> None:
    """SPN-88/89: exhaustive over (unit, state, event); anything else is refused."""

    states = {s.KernelUnit.TASK: s.TaskState, s.KernelUnit.NODE: s.NodeStatus,
              s.KernelUnit.CONTEXT: s.ContextState, s.KernelUnit.LEASE: s.LeaseState}
    for unit, table in s.TRANSITIONS.items():
        events = {event for _, event in table}
        for state in states[unit]:
            for event in events:
                if (state.value, event) in table:
                    for target in table[(state.value, event)]:
                        assert s.next_state(unit, state, event, target) == target
                else:
                    with pytest.raises(s.IllegalTransition):
                        s.next_state(unit, state, event)
    with pytest.raises(s.IllegalTransition, match="unspecified"):
        s.next_state(s.KernelUnit.NODE, "running", "finish")
    with pytest.raises(s.IllegalTransition):
        s.next_state(s.KernelUnit.TASK, "running", "finish", "unsure")
    assert s.next_state(s.KernelUnit.NODE, "waiting", "timeout", "blocked") == "blocked"
    for terminal in ("done", "partial", "failed", "cancelled"):
        with pytest.raises(s.IllegalTransition):
            s.next_state(s.KernelUnit.TASK, terminal, "cancel")


def test_leases_are_taken_in_one_order() -> None:
    """§13.8.3: by site then account, so transactions cannot deadlock."""

    refs = [s.AccountRef(site=site, identity="person_session", account_id=a)
            for site, a in (("b.example", "1"), ("a.example", "2"), ("a.example", "1"))]
    assert [(r.site, r.account_id) for r in sorted(refs, key=lambda r: r.order_key)] == [
        ("a.example", "1"), ("a.example", "2"), ("b.example", "1")]


def test_pause_reasons_map_to_statuses_and_classes_to_pauses() -> None:
    assert s.PauseKind.for_side_effect(s.SideEffect.IDENTITY) is s.PauseKind.IDENTITY
    assert s.PauseKind.for_side_effect(s.SideEffect.REVERSIBLE) is None
    assert s.stricter(s.SideEffect.FINANCIAL, s.SideEffect.SEND) is s.SideEffect.FINANCIAL
    assert [e.value for e in s.SideEffect] == ["none", "read", "reversible", "send", "identity", "financial",
                                               "destructive"]
    assert s.PauseReason.SECRET.run_status is s.RunStatus.NEEDS_CONFIRMATION
    assert s.Verdict.combine([]) is s.Verdict.UNSURE
    assert s.Verdict.combine([s.Verdict.PASSED, s.Verdict.UNSURE]) is s.Verdict.UNSURE
