"""Every schema type has a one-to-one, deterministic JSON form (SCH-06)."""

from __future__ import annotations

import copy
import json
import pickle
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from hydra_aci.core import schema as s
from hydra_aci.core.testing import START, make_capability, make_element, make_evidence, make_key, make_timed


def _intent() -> s.Intent:
    return s.Intent(card="pause_1", operation=make_key(), intent_id="intent_1",
                    bound=(make_timed(),), expires=START + timedelta(hours=1), answered_on="dev_1")


def _samples() -> list[s.SchemaModel]:
    element = make_element(row_key="LX 318", attrs={"data-test": "go"}, near=("From",), path="main > button")
    capability = make_capability(
        params=(s.Param(name="origin", ty={"type": "string"}, source_policy=s.SourcePolicy.GOAL,
                        maps_to=(s.QueryParam(key="from"), s.ElementRef(descriptor=element),
                                 s.UrlToken(position=s.TokenPos(index=1)), s.McpArg(name="o"),
                                 s.BodyPath(path="$.q.origin")),
                        language=s.LangPolicy(type="fixed", tag="en-GB"), example="ZRH"),),
        layouts=(s.LayoutBinding(
            layout=s.Layout(form_factor=s.FormFactor.NARROW, variant=s.VariantKey(host="m.flights.example")),
            binding=s.PageBinding(steps=(s.HumanStep(verb=s.Verb.TYPE, target=element,
                                                     value=s.ParamRef(name="origin")),))),),
    )
    program = s.PlanProgram(ops=(
        s.CallOp(cap=capability.id, args={"origin": s.GoalRef(key="origin")}, bind="r1"),
        s.IfOp(cond=s.Predicate(op="not_empty", left=s.VarRef(name="r1")),
               then=(s.ForEachOp(over=s.VarRef(name="r1"), item="row", max=3,
                                 body=(s.ObserveOp(question=s.ObserveKind(expect="Offer"), bind="x"),)),),
               otherwise=(s.PauseOp(reason=s.PauseReason.CLARIFICATION),)),
        s.HumanOp(step=s.HumanStep(verb=s.Verb.READ)),
        s.SubOp(node="node_2"),
        s.DoneOp(answer=s.AnswerTemplate(text="{r1[0].price} at {goal.time}")),
    ))
    card = s.PauseCard(reason=s.PauseReason.FINANCIAL, title="Book", site="flights.example",
                       bound=(make_timed(),), lines=(s.CardLine(label="total", value={"amount": 1.5}),))
    record = s.PauseRecord(id="pause_1", task="task_1", card=card, created_at=START)
    record = record.record(s.PauseAnswer(decision=s.Decision.APPROVE, version_seen=1, device="d", at=START), START)
    timed = make_timed().at_return(START)
    return [
        element,
        capability,
        program,
        s.TaskNode(id="node_1", goal="g", plan=program, inputs={"d": s.GoalValue(value="2027-01-20", source=s.SourcePolicy.GOAL)},
                   outputs={"price": make_timed()}),
        make_evidence(value={"a": [1, 2.5, None, True]}, class_=s.FreshnessClass.PRICE),
        _intent(),
        record,
        s.RunResult(status=s.RunStatus.VERIFIED, verified_as_of=START, answer=s.Answer(text="x", values=(timed,))),
        s.SiteProfile(site="flights.example", last_explored=START, dossier=s.Dossier(session_ttl=60)),
        s.Checkpoint(task="t", node="n", step=3, at=START, plan=program, bindings={"p": timed}),
        s.TaskRecord(id="t", goal="g", created_at=START, updated_at=START),
        s.AccountLease(account=s.AccountRef(site="shop.example", identity=s.IdentityMode.PERSON_SESSION,
                                            account_id="a1"),
                       task="t", acquired_at=START, renewed_at=START, expires_at=START + timedelta(minutes=10)),
        s.Grant(sites=(s.SiteGrant(site="shop.example", read=s.ReadKind.PERSONAL),)),
        s.ConstraintLedger(constraints=(s.Constraint(id="c1", text="under CHF 40", kind="budget", value=40),)),
    ]


@pytest.mark.parametrize("model", _samples(), ids=lambda m: type(m).__name__)
def test_every_record_reads_back_equal_and_hashes_the_same(model: s.SchemaModel) -> None:
    """SCH-06: the JSON form is one-to-one and canonical (RFC 8785)."""

    data = model.to_json()
    again = type(model).model_validate_json(data)
    assert again == model
    assert again.to_json() == data
    assert type(model).model_validate(json.loads(data)) == model


@pytest.mark.parametrize("model", _samples(), ids=lambda m: type(m).__name__)
def test_records_can_be_dumped_copied_and_pickled(model: s.SchemaModel) -> None:
    """The first IR raised on deepcopy, pickle and dump; records must not."""

    assert copy.deepcopy(model) == model
    assert pickle.loads(pickle.dumps(model)) == model
    json.dumps(model.to_dict())
    type(model).model_json_schema()


def test_equal_instants_in_any_offset_serialise_identically() -> None:
    """Determinism: timestamps are aware and stored in UTC."""

    zurich = timezone(timedelta(hours=1))
    a = s.TimedValue(value=1, class_="price", read_at=datetime(2027, 1, 12, 14, 0, tzinfo=zurich), evidence="e")
    b = s.TimedValue(value=1, class_="price", read_at=datetime(2027, 1, 12, 13, 0, tzinfo=timezone.utc), evidence="e")
    assert a.to_json() == b.to_json()
    assert json.loads(a.to_json())["class"] == "price"


def test_a_naive_timestamp_is_refused() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        s.TimedValue(value=1, class_="price", read_at=datetime(2027, 1, 1), evidence="e")


def test_free_json_is_frozen_and_strict() -> None:
    """I-JSON only: finite numbers, string keys, safe integers, no mutation."""

    value = s.GoalValue(value={"list": [1, {"b": 2}]}, source=s.SourcePolicy.GOAL).value
    with pytest.raises(TypeError):
        value["list"] = []
    with pytest.raises(TypeError):
        value["list"][1]["b"] = 3
    for bad in (float("nan"), float("inf"), {1: 2}, 2**60, object()):
        with pytest.raises(ValidationError):
            s.GoalValue(value=bad, source=s.SourcePolicy.GOAL)
    assert s.jsonable({"order": 2**60, "x": float("nan")}) == {"order": str(2**60), "x": None}


def test_unknown_fields_are_refused_and_evolve_revalidates() -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        s.GoalValue.model_validate({"value": 1, "source": "goal", "surprise": True})
    capability = make_capability()
    with pytest.raises(ValidationError, match="must match op_key"):
        capability.evolve(side_effect=s.SideEffect.FINANCIAL)


def test_element_fingerprint_is_a_string_on_the_wire_and_ignores_the_css_path() -> None:
    """u64 would be rounded by JavaScript, so it travels as a decimal string."""

    a = make_element(path="div:nth-child(1)")
    b = make_element(path="div:nth-child(9)")
    assert a.fingerprint == b.fingerprint
    assert json.loads(a.to_json())["fingerprint"] == str(a.fingerprint)
    assert s.ElementDescriptor.model_validate_json(a.to_json()) == a


def test_capability_field_names_are_the_documents() -> None:
    """§11.2 field names, plus the one documented addition ``alternate_bindings``."""

    doc = ["schema_version", "id", "op_key", "op_class", "fingerprint", "site", "namespace", "name",
           "description", "intent_tags", "kind", "rung", "source", "params", "output", "binding", "layouts",
           "steps", "expected", "pre", "post", "side_effect", "pause", "auth", "identity", "trust",
           "validation", "drift", "version", "cost", "fallback_ids", "provenance", "redaction", "availability"]
    fields = list(s.Capability.model_fields)
    assert [f for f in fields if f != "alternate_bindings"] == doc
    assert "schema" in json.loads(make_capability().to_json())["output"]
    assert list(s.Intent.model_fields) == ["card", "operation", "intent_id", "bound", "limits", "expires",
                                           "answered_on"]
    assert list(s.RunResult.model_fields)[:10] == ["status", "verified_as_of", "asked_by", "answer", "artifacts",
                                                   "tree", "pauses", "walls", "cost", "learned"]


def test_the_documents_mcp_result_example_reads_as_a_run_result() -> None:
    """§22 (p211) verbatim: status, timed values, caller, cost."""

    example = {
        "status": "verified", "verified_as_of": "2027-01-12T14:02:11+01:00",
        "asked_by": {"caller": "Trip Planner on this laptop", "grant": "read-only"},
        "answer": {"text": "CHF 189 at 07:05", "values": [
            {"name": "price", "value": {"amount": 189, "currency": "CHF"}, "class": "price",
             "read_at": "2027-01-12T14:02:11+01:00", "fresh_until": "2027-01-12T14:17:11+01:00",
             "evidence": "ev_7f3a"},
            {"name": "depart", "value": "07:05", "class": "schedule", "read_at": "2027-01-12T14:02:11+01:00",
             "fresh_until": "2027-01-13T14:02:11+01:00", "evidence": "ev_7f3a"}]},
        "cost": {"model_calls": 1, "bound": 5, "input_tokens": 775, "cached_input_tokens": 730,
                 "output_tokens": 61, "requests": 1, "wall_ms": 2140},
        "learned": [],
    }
    result = s.RunResult.model_validate(example)
    assert result.status is s.RunStatus.VERIFIED and not result.asked_by.is_person
    assert s.PERSON.is_person and not s.Caller(caller="person", outside=True).is_person
    with pytest.raises(ValidationError, match="outside caller"):
        s.Caller(caller="Planner", outside=False)
    assert [v.status for v in result.answer.values] == [s.FreshnessStatus.FRESH] * 2
    price = result.answer.values[0]
    assert price.fresh_until == price.read_at + timedelta(seconds=s.freshness_window(price.class_))
    assert result.to_dict()["answer"]["values"][0]["class"] == "price"
