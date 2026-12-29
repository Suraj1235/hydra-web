"""Invariants of the descriptor and its states (§11.2, §11.10.3)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from hydra_aci.core import schema as s
from hydra_aci.core.testing import make_capability, make_element, make_key, make_param

FINANCIAL = make_key(s.OperationVerb.SUBMIT, "Order", side_effect=s.SideEffect.FINANCIAL)


@pytest.mark.parametrize("fields,message", [
    ({"key": FINANCIAL, "pause": None}, "must pause"),
    ({"key": FINANCIAL, "pause": s.PausePoint(kind=s.PauseKind.SEND)}, "must pause"),
    ({"key": FINANCIAL, "kind": s.Kind.READ}, "read cannot"),
    ({"binding": s.HttpBinding(method="DELETE", url="https://flights.example/x")}, "not a read"),
    ({"binding": s.GraphQlBinding(endpoint="https://flights.example/g", document="mutation { buy }")},
     "not a read"),
    ({"binding": s.PageBinding(steps=(s.HumanStep(verb=s.Verb.READ),))}, "per layout"),
    ({"params": (make_param("origin"), make_param("origin"))}, "unique"),
    ({"steps": (s.GuidedStep(say="type", human=s.HumanStep(
        verb=s.Verb.TYPE, target=make_element("textbox", "City"), value=s.ParamRef(name="nope"))),)},
     "unknown parameters"),
])
def test_unsafe_descriptors_cannot_be_built(fields: dict[str, Any], message: str) -> None:
    """SCH-04: side effects and pauses are typed, enforced fields; SCH-20 steps use parameters."""

    with pytest.raises(ValidationError, match=message):
        make_capability(**fields)


@pytest.mark.parametrize("missing", [
    {"binding": None},
    {"steps": ()},
    {"post": (), "expected": s.Expectation(text="a list of flights")},
])
def test_a_validated_command_without_binding_steps_or_exact_check_is_refused(missing: dict[str, Any]) -> None:
    """SCH-03: validator rejects absence; SCH-19 text alone never decides."""

    with pytest.raises(ValidationError, match="needs"):
        make_capability(state=s.DescriptorState.VALIDATED, **missing)
    candidate = make_capability(state=s.DescriptorState.CANDIDATE, **missing)
    assert candidate.missing_for_validation()


def test_text_only_expectations_are_weak() -> None:
    weak = s.Expectation(text="the order page")
    assert weak.strength is s.Strength.WEAK and not weak.is_exact
    assert s.Expectation(url="https://x.example/done").strength is s.Strength.EXACT
    with pytest.raises(ValidationError, match="no exact part"):
        s.Expectation(strength=s.Strength.EXACT, text="done")
    with pytest.raises(ValidationError):
        s.GuidedStep(say="drag it", human=s.HumanStep(verb=s.Verb.DRAG))
    with pytest.raises(ValidationError):
        s.HumanStep(verb=s.Verb.TYPE, target=make_element())


def test_layout_bindings_are_page_or_component_and_one_per_layout() -> None:
    """SCH-14."""

    narrow = s.Layout(form_factor=s.FormFactor.NARROW, variant=s.VariantKey(host="m.f.example", landmarks=("b", "a")))
    assert narrow.variant.landmarks == ("a", "b")
    page = s.PageBinding(steps=(s.HumanStep(verb=s.Verb.READ),))
    entry = s.LayoutBinding(layout=narrow, binding=page)
    with pytest.raises(ValidationError, match="component or page"):
        s.LayoutBinding(layout=narrow, binding=s.HttpBinding(method="GET", url="https://f.example/"))
    with pytest.raises(ValidationError, match="one binding per layout"):
        make_capability(layouts=(entry, entry))
    command = make_capability(layouts=(entry,))
    same_page = s.Layout(form_factor=s.FormFactor.MEDIUM, variant=narrow.variant)
    wide = s.Layout(form_factor=s.FormFactor.WIDE, variant=s.VariantKey(host="www.f.example"))
    assert command.layout_binding(same_page) == entry
    assert command.layout_binding(wide) is None
    assert s.FormFactor.for_width(599) is s.FormFactor.NARROW and s.FormFactor.for_width(1024) is s.FormFactor.WIDE


def test_each_state_allows_only_its_uses() -> None:
    """Table 20 (SCH-41..43): candidates read in their run only; published writes may commit first visit."""

    candidate = make_capability(state=s.DescriptorState.CANDIDATE)
    assert candidate.may_use(s.Use.READ_SAME_RUN, found_in_this_run=True)
    assert not candidate.may_use(s.Use.READ_SAME_RUN) and not candidate.may_use(s.Use.SERVE, found_in_this_run=True)
    observed = make_capability(state=s.DescriptorState.OBSERVED)
    assert not observed.may_use(s.Use.READ_SAME_RUN, found_in_this_run=True)
    validated = make_capability(state=s.DescriptorState.VALIDATED)
    assert validated.may_use(s.Use.READ) and not validated.may_use(s.Use.SERVE)
    write = make_capability(key=FINANCIAL, state=s.DescriptorState.CANDIDATE)
    assert not write.may_use(s.Use.PREPARE_WRITE, found_in_this_run=True)
    assert not write.may_use(s.Use.READ, found_in_this_run=True)
    published = make_capability(key=FINANCIAL, state=s.DescriptorState.CANDIDATE, source=s.Source.WEBMCP,
                                trust=s.Trust.PUBLISHED)
    assert published.may_use(s.Use.PREPARE_WRITE, found_in_this_run=True)
    assert not published.may_use(s.Use.PREPARE_WRITE)
    assert s.DescriptorState.CANDIDATE.may_advance_to(s.DescriptorState.VALIDATED)
    assert not s.DescriptorState.CANDIDATE.may_advance_to(s.DescriptorState.ADMITTED)


def test_a_workflow_binding_is_acyclic() -> None:
    call = lambda name: s.CapabilityCall(name=name, capability="cap_" + "1" * 32)  # noqa: E731
    with pytest.raises(ValidationError, match="cycle"):
        s.WorkflowBinding(nodes=(call("a"), call("b")),
                          edges=(s.Edge(**{"from": "a", "to": "b", "inputs": {"x": "$.y"}}),
                                 s.Edge(**{"from": "b", "to": "a", "inputs": {"x": "$.y"}})))
    with pytest.raises(ValidationError, match="unknown node"):
        s.WorkflowBinding(nodes=(call("a"),), edges=(s.Edge(**{"from": "a", "to": "z", "inputs": {}}),))


def test_bindings_refuse_credentials_in_urls_and_non_http() -> None:
    for url in ("ftp://x.example/a", "https://u:p@x.example/a", "/relative"):
        with pytest.raises(ValidationError):
            s.HttpBinding(method="GET", url=url)
    with pytest.raises(ValidationError):
        s.Pagination(style="cursor", next_path="$.next")
    with pytest.raises(ValidationError):
        s.Pagination(style="link_header", max_pages=21)
    assert s.url_matches("https://x.example/a/{id}?b=2", "https://x.example/a/7?c=1&b=2")
    assert not s.url_matches("https://x.example/a/{id}", "https://x.example/a/7/edit")
    assert s.url_matches("/cart*", "https://x.example/cart/view")
    assert s.json_path_values({"r": [{"p": 1}, {"p": 2}]}, "$.r[*].p") == [1, 2]
    assert s.field_paths({"r": [{"p": 1, "q": {"z": 0}}]}) == {"$.r[*].p", "$.r[*].q.z"}
    with pytest.raises(s.BadPath):
        s.parse_json_path("$..p")


def test_every_template_slot_is_filled_by_a_param_a_derived_value_or_the_vault() -> None:
    """An executable binding (SCH-02): tokens and earlier ids are derived, never stored."""

    places = s.HttpBinding(method="GET", url="https://t.example/api/places?q={origin}")
    availability = s.HttpBinding(
        method="GET", url="https://t.example/api/free?lat={place.lat}&d={destination}",
        headers={"x-csrf-token": "{csrf}", "authorization": "Bearer {secret:t_key}"},
        derived=(s.DerivedValue(name="place.lat", origin="response", selector="$.results[0].lat", request=places),
                 s.DerivedValue(name="csrf", origin="meta", selector="csrf-token", one_time=True)))
    assert availability.placeholders() == {"origin", "destination"}
    make_capability(binding=availability)
    with pytest.raises(ValidationError, match="nothing fills"):
        make_capability(binding=s.HttpBinding(method="GET", url="https://t.example/x?token={csrf}"))
    with pytest.raises(ValidationError, match="must be a read"):
        s.DerivedValue(name="x", origin="response", selector="$.x",
                       request=s.HttpBinding(method="POST", url="https://t.example/x"))
    with pytest.raises(ValidationError, match="producing request"):
        s.DerivedValue(name="x", origin="response", selector="$.x")


def test_demoted_commands_are_not_served_and_learned_ones_never_claim_published() -> None:
    """Health: demoted is still shortlisted, not offered; SCH-41."""

    demoted = make_capability(validation=s.ValidationRecord(state=s.DescriptorState.ADMITTED, demoted=True))
    assert demoted.may_use(s.Use.PLAN_LIST) and not demoted.may_use(s.Use.SERVE)
    retired = make_capability(availability=s.Availability.RETIRED)
    assert not retired.may_use(s.Use.READ)
    with pytest.raises(ValidationError, match="declares"):
        make_capability(trust=s.Trust.PUBLISHED, source=s.Source.DOM)


@pytest.mark.parametrize("headers", [{"Host": "evil.example"}, {"x-a": "1\r\nX-B: 2"}, {"bad header": "1"},
                                     {"Transfer-Encoding": "chunked"}])
def test_header_templates_cannot_redirect_or_smuggle(headers: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="header"):
        s.HttpBinding(method="GET", url="https://x.example/", headers=headers)
