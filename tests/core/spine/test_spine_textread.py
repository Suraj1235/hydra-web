"""An observe of a document reads one value out of it, and keeps only what it states."""

from __future__ import annotations

import pytest
from spine_support import FakeDecider, FakePlanner, World, call, done, passed, row

from hydra_aci.core.schema import ObserveKind, ObserveOp, OperationVerb, PlanProgram, RunStatus, VarRef
from hydra_aci.core.testing import FakeExtractor
from hydra_aci.core.testing.factories import make_capability, make_key, make_timed

PAGE = make_capability(key=make_key(verb=OperationVerb.GET, entity="Document"), params=())
TEXT = "# Rate limits\n\n| Plan | Requests per minute |\n| Pro | 900 |\n"


def observe() -> ObserveOp:
    return ObserveOp(question=ObserveKind(expect="integer", of=VarRef(name="r1"), question="Pro plan limit"),
                     bind="r2")


@pytest.mark.asyncio
@pytest.mark.parametrize(("read", "status"), [("900", RunStatus.VERIFIED), ("1200", RunStatus.FAILED)])
async def test_the_value_must_be_stated_by_the_text(read: str, status: RunStatus) -> None:
    world = World(planner=FakePlanner(PlanProgram(ops=(call(PAGE, "r1"), observe(), done("{r2}")))),
                  results={PAGE.id: [passed("ev_0001", values={"text": make_timed("text", TEXT)})]},
                  extractor=FakeExtractor({"Pro plan limit": read}))
    await world.add(PAGE)

    result = await world.spine().run("How many requests per minute does the Pro plan allow?")

    values = [v.value for v in result.answer.values] if result.answer else []
    assert (result.status, values) == (status, [read] if status is RunStatus.VERIFIED else [])


NOTE = "Attendees: Nora, Marco.\n- Nora: book the room\n- Marco: order lunch\n- Nora: send the minutes\n"


@pytest.mark.asyncio
async def test_a_persons_lines_of_a_note_become_a_list_that_keeps_how_it_was_read() -> None:
    listing = ObserveOp(question=ObserveKind(expect="list", of=VarRef(name="r1", path=("text",)),
                                             question="Nora's action items"), bind="r2")
    world = World(planner=FakePlanner(PlanProgram(ops=(call(PAGE, "r1"), listing, done("{r2}")))),
                  results={PAGE.id: [passed("ev_note", values={"text": make_timed("text", NOTE, evidence="ev_note")})]})
    await world.add(PAGE)

    result = await world.spine().run("List Nora's action items")

    assert result.status is RunStatus.VERIFIED
    assert result.answer is not None and result.answer.text == "book the room; send the minutes"
    record = await world.store.get_evidence(result.answer.values[0].evidence)
    assert record.observed.value["count"] == 2 and result.answer.values[0].derived_from == ("ev_note",)


MAIL = make_capability(key=make_key(verb=OperationVerb.LIST, entity="Message"), params=())
MESSAGES = (row("ev_mail", name="Scheduled maintenance", text="We upgrade on 9 January."),
            row("ev_mail", name="Your support request", text="Your ticket CL-T4821 is resolved. No action is needed."))


@pytest.mark.asyncio
async def test_one_value_is_read_out_of_the_chosen_record_and_its_fields_stay() -> None:
    def ask(kind: str, question: str, bind: str, of: str) -> ObserveOp:
        return ObserveOp(question=ObserveKind(expect=kind, of=VarRef(name=of), question=question), bind=bind)

    program = PlanProgram(ops=(call(MAIL, "r1"), ask("Message", "the message about my support request", "r2", "r1"),
                               ask("string", "the ticket number", "r3", "r2"),
                               ask("boolean", "whether I need to do anything", "r4", "r2"),
                               done("ticket={r3} action_needed={r4} subject={r3.name}")))
    decider = FakeDecider(choices=["r1"])
    world = World(planner=FakePlanner(program), results={MAIL.id: [passed("ev_mail", *MESSAGES)]}, decider=decider)
    await world.add(MAIL)

    result = await world.spine().run("What is my support ticket number, and do I need to do anything?")

    assert "message" not in decider.asked[0].split()  # every row is a message: the word picks none
    assert result.answer is not None
    assert result.answer.text == "ticket=CL-T4821 action_needed=no subject=Your support request"
