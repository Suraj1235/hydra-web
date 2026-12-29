"""A button's held request as a command: its inputs, the only request it may send, and relearning (§15.4.4)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from hydra_aci.core.learn.buttons import carries, compile_press, expected_of, relearned
from hydra_aci.core.page.press import Pressed
from hydra_aci.core.ports import CapturedRequest
from hydra_aci.core.safety import EffectClassifier
from hydra_aci.core.schema import (Capability, ElementDescriptor, ElementRef, FormFactor, HumanStep, Layout,
                                   PageBinding, SideEffect, SourcePolicy, Use, VariantKey, Verb)

AT = datetime(2027, 1, 11, tzinfo=timezone.utc)
SITE = "127.0.0.1:8000"
NAME = ElementDescriptor(role="textbox", name="Your name")
BODY = b'{"class_id":"GC07","name":"Nora Keller","csrf_token":"a1b2c3d4e5f6a7b8"}'
REQUEST = CapturedRequest(id="r1", method="POST", url=f"http://{SITE}/api/book", held=True,
                          request_headers={"content-type": "application/json"}, request_body=BODY)


def clicks(*names: str) -> tuple[HumanStep, ...]:
    return tuple(HumanStep(verb=Verb.CLICK, target=ElementDescriptor(role="button", name=n)) for n in names)


def pressed(*names: str, factor: FormFactor = FormFactor.WIDE, request: CapturedRequest = REQUEST) -> Pressed:
    layout = Layout(form_factor=factor, variant=VariantKey(host=SITE))
    return Pressed(clicks(*names), request, "Thursday 14 January 07:30 Spin", "Book Spin on Thursday?",
                   ((NAME, "Nora Keller"),), layout)


def compiled(found: Pressed, record: str = "GC07", verbs: tuple[str, ...] = ("book",)) -> Capability | None:
    return compile_press(found, record={"id": record, "date": "2027-01-14"}, noun="class", read_name="search-classes",
                         inputs={"person_name": "Nora Keller"}, verbs=verbs, page_url=f"http://{SITE}/", site=SITE,
                         at=AT, classifier=EffectClassifier())


def test_the_record_and_the_person_become_inputs_and_the_token_is_left_to_the_page() -> None:
    command = compiled(pressed("Book Spin Thursday 14 January 07:30", "Confirm booking"))
    assert command is not None and command.is_pressed and command.name == "book_class"
    assert command.side_effect is SideEffect.FINANCIAL and command.may_use(Use.PREPARE_WRITE, found_in_this_run=True)
    inputs = {p.name: (p.source_policy, p.required) for p in command.params}
    assert inputs == {"class_id": (SourcePolicy.PAGE_OPTION, True), "name": (SourcePolicy.GOAL, False)}
    assert any(isinstance(r, ElementRef) and r.descriptor.name == "Your name" for r in command.params[1].maps_to)
    assert command.binding is not None and command.binding.body.template == {"class_id": "{class_id}",
                                                                            "name": "{name}"}


def test_only_the_request_for_the_named_record_may_leave() -> None:
    command = compiled(pressed("Book", "Confirm booking"))
    assert command is not None
    allowed = expected_of(command, {"class_id": "GC07"}, REQUEST)
    assert allowed is not None and dict(allowed.body_fields) == {"$.class_id": "GC07", "$.name": "Nora Keller"}
    assert expected_of(command, {"class_id": "GC08"}, REQUEST) is None  # another class
    assert expected_of(command, {"class_id": "GC07", "name": "Alex"}, REQUEST) is None  # another person
    added = replace(REQUEST, request_body=b'{"class_id":"GC07","name":"Nora Keller","insurance":true}')
    assert expected_of(command, {"class_id": "GC07"}, added) is None  # something added
    assert expected_of(command, {"class_id": "GC07"}, replace(REQUEST, url=f"http://{SITE}/api/cancel")) is None


def test_no_command_from_another_record_or_another_act() -> None:
    assert compiled(pressed("Book", "Confirm booking"), record="GC99") is None
    assert compiled(pressed("Add to favourites")) is None  # the goal says book
    numbered = replace(REQUEST, request_body=b'{"quantity":7}')
    assert not carries(numbered, "7") and carries(replace(REQUEST, request_body=b'{"class_id":7}'), "7")


def test_a_changed_page_is_repaired_and_a_new_layout_learned() -> None:
    command = compiled(pressed("Book Spin Thursday", "Confirm booking"))
    assert command is not None
    assert relearned(command, pressed("Book Yoga Monday", "Confirm booking"), at=AT) is None  # the same presses
    repaired = relearned(command, pressed("⋯", "Reserve spot", "Yes, reserve"), at=AT)
    assert repaired is not None and repaired.version == command.version + 1 and len(repaired.layouts) == 1
    binding = repaired.layouts[0].binding
    assert isinstance(binding, PageBinding) and [s.target.name for s in binding.steps][0] == "⋯"
    assert repaired.binding == command.binding  # what is sent never changes
    narrow = relearned(command, pressed("Later", "Details", "Book this class", factor=FormFactor.NARROW), at=AT)
    assert narrow is not None and narrow.version == command.version and len(narrow.layouts) == 2
