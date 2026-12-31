"""The text plan language: what parses, what is refused, the grammars and the prompt's example."""

from __future__ import annotations

import re

import pytest

from hydra_aci.core.model.prompts import PLAN_INSTRUCTIONS
from hydra_aci.core.plan import HydraPlanCompiler, PlanSyntaxError, parse_plan, parse_repair
from hydra_aci.core.plan.grammar import plan_grammar, repair_grammar
from hydra_aci.core.schema import (CallOp, Capability, DoneOp, ForEachOp, GoalRef, HumanOp, IfOp, ObserveOp,
                                   OperationVerb, PauseOp, PauseReason, SideEffect, SourcePolicy, SubOp, VarRef, Verb)

from plan_support import TODAY, FakeGoal, command


def test_every_operation_of_the_language_parses() -> None:
    """SPN-08: call, human, observe, if, for, sub, pause and done, and nothing else."""

    program = parse_plan('''# outline comments are ignored
r1 = call shop.search_products(query=goal.query, max_price=50)
r2 = observe r1.items : Product
if r1.items[0].price < 20 and not empty r1.items:
  call shop.add_to_cart(product_id=r2.id, quantity=1)
else:
  pause clarification "Which one?"
for item in r1.items max 3:
  human click "Details"
sub node_7
done answer="{r1.items[0].title}"''').program
    kinds = [type(op) for _, op in program.walk()]
    assert kinds == [CallOp, ObserveOp, IfOp, CallOp, PauseOp, ForEachOp, HumanOp, SubOp, DoneOp]
    call = program.ops[0]
    assert isinstance(call, CallOp) and call.args["query"] == GoalRef(key="query")


@pytest.mark.parametrize("text", [
    "import os", "while true:\n  call a.b()", "def f():\n  pass", "eval('1')", "exec(x)", "x = lambda: 1",
    "r = call shop.search(query=open('/etc/passwd').read())", "r = [call a.b() for x in y]", "class A: pass",
    "r = call a.b(x=1 + 2)", "call a.b(**args)", "try:\n  call a.b()\nexcept:\n  pass", "goto ops[0]",
    "return 1", "r = call a.b(x=f\"{y}\" if z else 1)", "await call a.b()",
])
def test_code_never_parses(text: str) -> None:
    """BUILD decision 2: the plan is data parsed by our own parser, never Python."""

    with pytest.raises(PlanSyntaxError):
        parse_plan(text)


def test_a_repeated_identical_argument_is_dropped_and_a_conflicting_one_refused() -> None:
    program = parse_plan('call shop.search_products(query="x", max_price=200, max_price=200)\ndone').program
    call = program.ops[0]
    assert isinstance(call, CallOp) and set(call.args) == {"query", "max_price"}
    with pytest.raises(PlanSyntaxError, match="two different values"):
        parse_plan('call shop.search_products(query="x", max_price=200, max_price=300)')


@pytest.mark.parametrize(("text", "verbs"), [
    ("click 2", [(Verb.CLICK, "date_input", None)]),
    ("click next_month\ntype date_input goal.date", [
        (Verb.CLICK, "next_month", None), (Verb.TYPE, "date_input", GoalRef(key="date"))]),
    ("choose 1 r1.items[0].id", [(Verb.CHOOSE, "next_month", VarRef(name="r1", path=("items", 0, "id")))]),
    ("scroll", [(Verb.SCROLL, None, None)]),
])
def test_a_repair_names_only_offered_candidates(text: str, verbs: list[tuple[Verb, str | None, object]]) -> None:
    """SUR-19: one or two operations over the candidates shown, by id or listed number."""

    repair = parse_repair(text, ["next_month", "date_input"])
    assert [(s.verb, s.target, s.value) for s in repair.steps] == verbs


@pytest.mark.parametrize("text", [
    "click submit_button",  # not offered
    "click 3",
    'type date_input "2027-01-20"',  # a literal could change what a write sends
    "type date_input",
    "hover 1",  # driver gestures are not repair operations
    "drag 1",
    "call flights.book()",
    "scroll\nscroll\nscroll",  # at most two
    "",
    'click 1\npause clarification "why"',
])
def test_a_repair_outside_its_limits_is_refused(text: str) -> None:
    with pytest.raises(PlanSyntaxError):
        parse_repair(text, ["next_month", "date_input"])


def test_a_repair_can_ask_the_person() -> None:
    repair = parse_repair('pause clarification "Which date?"', ["next_month"])
    assert repair.question == "Which date?" and not repair.steps


_RULE = re.compile(r"^([a-zA-Z0-9-]+) ::= (.*)$")


def _undefined(grammar: str) -> set[str]:
    """Rule names used but not defined; string and character classes are removed first."""

    rules = dict(m.groups() for m in map(_RULE.match, grammar.splitlines()) if m)
    assert len(rules) == len(grammar.strip().splitlines()), "every line is one rule"
    used: set[str] = set()
    for body in rules.values():
        stripped = re.sub(r'"(?:\\.|[^"\\])*"', " ", body)
        stripped = re.sub(r"\[(?:\\.|[^\]\\])*\]", " ", stripped)
        stripped = re.sub(r"\{[0-9,]+\}", " ", stripped)
        used |= set(re.findall(r"[a-zA-Z][a-zA-Z0-9-]*", stripped))
    return used - set(rules)


def test_the_grammars_define_every_rule_they_use(catalogue: list[Capability]) -> None:
    for grammar in (plan_grammar(catalogue, ["origin", "date"], human=True), plan_grammar(catalogue),
                    plan_grammar([], ["x"]), repair_grammar(["a", "b"]), repair_grammar([])):
        assert _undefined(grammar) == set()
        assert not any("_" in m[1] for m in map(_RULE.match, grammar.splitlines()) if m), "GBNF names have no _"


def test_the_grammar_allows_each_optional_argument_once(catalogue: list[Capability]) -> None:
    grammar = plan_grammar(catalogue)
    rule = next(line for line in grammar.splitlines() if line.startswith("cap") and "shop.search_products(" in line)
    assert rule.count("max_price=") == 1 and rule.count("sort=") == 1


def test_the_grammar_offers_page_steps_only_with_a_page(catalogue: list[Capability]) -> None:
    assert "human" not in plan_grammar(catalogue)
    assert "human click" in plan_grammar(catalogue, human=True)


def test_the_prompts_example_passes_the_check() -> None:
    """The example the model is shown must itself be a plan the harness accepts."""

    example = PLAN_INSTRUCTIONS.split("Example, for a site not listed here.")[1]
    goal_words = re.search(r'GOAL "([^"]+)"', example)
    assert goal_words is not None
    program = "\n".join(line for line in example.split("\n")[1:] if line and not line.startswith("Output"))
    shown = [
        command("aquarium.next_tour", OperationVerb.GET, "Event", [],
                {"type": "object", "properties": {"id": {"type": "string"}, "starts_at": {"type": "string"}}}),
        command("aquarium.join_tour", OperationVerb.CREATE, "EventReservation",
                [("tour_id", "string", True, SourcePolicy.PAGE_OPTION, {})],
                {"type": "object", "properties": {"starts_at": {"type": "string"}}}, effect=SideEffect.REVERSIBLE),
    ]
    goal = FakeGoal(goal_words[1], requested=frozenset({SideEffect.REVERSIBLE}))
    checked = HydraPlanCompiler(today=TODAY).compile(program, shortlist=shown, inputs=goal)
    assert checked.ok, checked.findings
    assert [type(op) for op in checked.program.ops] == [CallOp, CallOp, DoneOp]
    assert checked.pauses == () and PauseReason.CLARIFICATION not in checked.pauses


def test_a_sentence_before_the_program_is_skipped_and_code_is_not() -> None:
    from hydra_aci.core.plan.parser import _strip_wrapping

    talk = "I'll help you book both. Let me start by checking availability for both services.\n\ncall a.b()\ndone"
    assert _strip_wrapping(talk) == "call a.b()\ndone"
    for code in ("while true:\n  call a.b()", 'click 1\npause clarification "why"', "I cannot do that."):
        assert _strip_wrapping(code) == code
