"""Pauses, suspend and resume: only the person answers, and one answer commits once."""

from __future__ import annotations

import asyncio

import pytest
from spine_support import (FakePauseChannel, FakePlanner, World, book_flight, call, done, goal, money, passed,
                           program, row, search_flights, var)

from hydra_aci.core.ports import PauseReply
from hydra_aci.core.schema import (Caller, Decision, GrantRefused, PauseAnswer, RunStatus, SideEffect, TaskState,
                                   WriteState)

pytestmark = pytest.mark.asyncio

GOAL = "Book the cheapest flight ZRH to LHR"


def booking_world(*, person: FakePauseChannel, effect: SideEffect = SideEffect.FINANCIAL) -> World:
    flights, book = search_flights(), book_flight(effect)
    plan = program(call(flights, "r1", origin=goal("origin"), destination=goal("destination")),
                   call(book, "r2", flight_id=var("r1", 0, "id")), done("{r1[0].price}, {r2.reference}"))
    return World(planner=FakePlanner(plan, inputs={"origin": "ZRH", "destination": "LHR"}),
                 results={flights.id: [passed("ev_f", row("ev_f", id="LX318", price=money(189)))]}, person=person)


async def seed(world: World, effect: SideEffect = SideEffect.FINANCIAL) -> None:
    await world.add(search_flights(), book_flight(effect))


async def answer_in_store(world: World, pause_id: str, decision: Decision) -> None:
    """What a person-only surface does: record the answer on the host's record."""

    record = await world.store.get_pause(pause_id)
    assert record is not None
    answer = PauseAnswer(decision=decision, version_seen=record.version, device="phone", at=world.clock.now())
    assert await world.store.update_pause(record.record(answer, world.clock.now()), expected_version=record.version)


async def test_an_unattended_run_suspends_and_a_resume_commits_exactly_once() -> None:
    """§14.11: suspend with a checkpoint; resume replays finished steps, then commits once."""

    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)
    spine = world.spine()

    first = await spine.run(GOAL)
    assert first.status is RunStatus.NEEDS_CONFIRMATION
    assert world.writer.commits == []
    task = next(iter(world.store.tasks))
    assert await world.kernel.state_of("task", task) == TaskState.SUSPENDED  # type: ignore[arg-type]
    assert world.store.checkpoints[task].plan is not None
    assert all(lease.suspended for lease in world.leases.held.values())

    pause_id = first.pauses[0].id
    await answer_in_store(world, pause_id, Decision.APPROVE)
    second = await spine.resume(pause_id)

    assert second.status is RunStatus.VERIFIED, second.causes
    assert second.answer is not None and second.answer.text == "CHF 189, ABC123"
    assert len(world.writer.commits) == 1 and len(world.writer.prepared) == 1
    assert world.executed() == [search_flights().id]  # the read was replayed, not repeated
    assert len(world.planner.calls) == 1


async def test_two_concurrent_resumes_commit_once() -> None:
    """Consume-once: the answer is claimed before anything acts on it."""

    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)
    spine = world.spine()
    pause_id = (await spine.run(GOAL)).pauses[0].id
    await answer_in_store(world, pause_id, Decision.APPROVE)

    results = await asyncio.gather(spine.resume(pause_id), spine.resume(pause_id))

    assert len(world.writer.commits) == 1
    assert RunStatus.VERIFIED in {r.status for r in results}
    again = await spine.resume(pause_id)
    assert again.status is RunStatus.VERIFIED and len(world.writer.commits) == 1


async def test_a_resume_after_a_restart_uses_the_checkpoint_and_the_prepared_write() -> None:
    """A new process rebuilds the run from the store; the card's prepared write is the one sent."""

    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)
    pause_id = (await world.spine().run(GOAL)).pauses[0].id
    await answer_in_store(world, pause_id, Decision.APPROVE)

    result = await world.spine().resume(pause_id)  # a fresh spine: nothing parked in memory

    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.answer is not None and result.answer.text == "CHF 189, ABC123"
    assert len(world.writer.prepared) == 1 and len(world.planner.calls) == 1
    prepared, approval = world.writer.commits[0]
    assert prepared.intent_id == approval.intent.intent_id == world.writer.prepared[0].intent_id


async def test_resume_never_answers_and_an_unanswered_pause_stays() -> None:
    """§22.3.4: resume collects; it cannot approve."""

    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)
    spine = world.spine()
    pause_id = (await spine.run(GOAL)).pauses[0].id

    result = await spine.resume(pause_id)

    assert result.status is RunStatus.NEEDS_CONFIRMATION and world.writer.commits == []


async def test_a_withdrawn_request_cancels_without_writing() -> None:
    """A caller may withdraw its own request; the prepared write is never sent."""

    caller = Caller(caller="Trip Planner", caller_id="caller_1")
    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)
    from hydra_aci.core.ports import RunOptions

    spine = world.spine()
    pause_id = (await spine.run(GOAL, options=RunOptions(asked_by=caller))).pauses[0].id
    with pytest.raises(GrantRefused):
        await spine.resume(pause_id, withdraw=True, asked_by=Caller(caller="Other", caller_id="caller_2"))

    result = await spine.resume(pause_id, withdraw=True, asked_by=caller)

    assert result.status is RunStatus.PARTIAL and world.writer.commits == []
    assert world.person.withdrawn == [pause_id]
    assert await world.kernel.state_of("task", next(iter(world.store.tasks))) == TaskState.CANCELLED  # type: ignore[arg-type]


async def test_disagreeing_answers_write_nothing_and_show_the_card_again() -> None:
    """SPN-93: two same-version answers that disagree commit nothing."""

    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)
    spine = world.spine()
    pause_id = (await spine.run(GOAL)).pauses[0].id
    await answer_in_store(world, pause_id, Decision.APPROVE)
    record = await world.store.get_pause(pause_id)
    assert record is not None
    no = PauseAnswer(decision=Decision.DECLINE, version_seen=1, device="laptop", at=world.clock.now())
    await world.store.update_pause(record.record(no, world.clock.now()), expected_version=record.version)

    result = await spine.resume(pause_id)

    assert result.status is RunStatus.NEEDS_CONFIRMATION and world.writer.commits == []


async def test_an_expired_pause_writes_nothing() -> None:
    """A card lives one hour from first shown."""

    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)
    spine = world.spine()
    pause_id = (await spine.run(GOAL)).pauses[0].id
    world.clock.advance(3601)

    result = await spine.resume(pause_id)

    assert world.writer.commits == []
    assert result.status is RunStatus.PARTIAL
    assert any("expired" in c.detail for c in result.causes)


async def test_the_same_operation_sent_while_the_card_was_open_is_not_sent_again() -> None:
    """SPN-99/SPN-108: the duplicate check repeats before commit."""

    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)
    spine = world.spine()
    pause_id = (await spine.run(GOAL)).pauses[0].id
    from hydra_aci.core.schema import EffectEntry

    world.clock.advance(5)
    other = EffectEntry(site="flights.example", intent_id="intent_other", operation=book_flight().op_key,
                        at=world.clock.now(), cannot_undo=True)
    await world.store.put_effect("task_other", other)
    await answer_in_store(world, pause_id, Decision.APPROVE)

    result = await spine.resume(pause_id)

    assert world.writer.commits == []
    assert any("while the card was open" in c.detail for c in result.causes)


async def test_a_validated_reversible_write_from_the_person_runs_without_a_pause() -> None:
    """BUILD: no pause for a validated reversible command from the person's own goal."""

    from hydra_aci.core.schema import ValidationRecord, DescriptorState

    reversible = SideEffect.REVERSIBLE
    world = booking_world(person=FakePauseChannel(), effect=reversible)
    validated = book_flight(reversible, validation=ValidationRecord(state=DescriptorState.ADMITTED))
    await world.add(search_flights(), validated)

    result = await world.spine().run(GOAL)

    assert world.person.presented == []
    assert result.status is RunStatus.VERIFIED, result.causes
    prepared, approval = world.writer.commits[0]
    assert approval.intent.answered_on == "goal"
    assert approval.intent.intent_id == prepared.intent_id


async def test_an_outside_callers_reversible_write_pauses() -> None:
    """BUILD: any write from an outside caller's goal pauses."""

    from hydra_aci.core.ports import RunOptions
    from hydra_aci.core.schema import DescriptorState, ValidationRecord

    reversible = SideEffect.REVERSIBLE
    world = booking_world(person=FakePauseChannel(), effect=reversible)
    await world.add(search_flights(), book_flight(reversible,
                                                  validation=ValidationRecord(state=DescriptorState.ADMITTED)))

    result = await world.spine().run(GOAL, options=RunOptions(asked_by=Caller(caller="Bot", caller_id="c9")))

    assert result.status is RunStatus.NEEDS_CONFIRMATION and world.writer.commits == []


async def test_an_attended_person_is_waited_for_and_a_one_time_code_is_never_stored() -> None:
    """The secret travels in the reply only."""

    class CodeChannel(FakePauseChannel):
        async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
            record = self.presented[-1]
            from pydantic import SecretStr

            return PauseReply(PauseAnswer(decision=Decision.APPROVE, version_seen=record.version, device="term",
                                          at=record.created_at), secret=SecretStr("123456"))

    world = booking_world(person=CodeChannel())
    await seed(world)

    result = await world.spine().run(GOAL)

    assert result.status is RunStatus.VERIFIED
    stored = next(iter(world.store.pauses.values()))
    assert all("123456" not in str(a.values) for a in stored.answers)
    assert "123456" not in str([c.to_dict() for c in world.store.checkpoints.values()])


async def test_a_crash_after_sending_is_reconciled_by_reading_back_on_resume() -> None:
    """Effect exactly-once: a journalled send is never sent again."""

    class Dying(Exception):
        pass

    world = booking_world(person=FakePauseChannel([Decision.APPROVE]))
    await seed(world)
    original = world.writer.commit

    async def send_then_die(prepared, approval, context):  # type: ignore[no-untyped-def]
        await original(prepared, approval, context)
        raise KeyboardInterrupt  # the process dies after the request left

    world.writer.commit = send_then_die  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await world.spine().run(GOAL)
    assert len(world.writer.commits) == 1
    task = next(iter(world.store.tasks))
    pause_id = next(iter(world.store.pauses))
    await world.kernel.apply_task(task, "suspend")  # what kernel recovery does after a stop
    world.writer.commit = original  # type: ignore[method-assign]
    assert pause_id in world.store.consumed  # claimed before the send; a real store keeps it

    result = await world.spine().resume(pause_id)

    assert len(world.writer.commits) == 1 and world.writer.confirms
    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.answer is not None and "ABC123" in result.answer.text
    _ = WriteState


async def test_an_upload_waits_for_the_person_and_a_decline_uploads_nothing() -> None:
    """A file leaving for a site is never a silent step."""

    from spine_support import element, snapshot
    from hydra_aci.core.schema import ElementDescriptor, HumanOp, HumanStep, Verb

    upload = HumanOp(step=HumanStep(verb=Verb.UPLOAD, target=ElementDescriptor(role="button", name="Attach CV"),
                                    value={"type": "goal", "key": "file"}))
    world = World(planner=FakePlanner(program(upload, done("ok")), inputs={"file": "cv.pdf"}),
                  person=FakePauseChannel([Decision.DECLINE]), snap=snapshot(element("u", "button", "Attach CV")))

    result = await world.spine().run("apply with my CV", "https://jobs.example/")

    assert world.executed() == []
    assert world.person.presented[0].card.reason.value == "unvalidated_act"
    assert result.status is RunStatus.PARTIAL


async def test_the_callers_call_budget_caps_the_run() -> None:
    """RunOptions.budget is a ceiling over the computed bound."""

    from hydra_aci.core.ports import RunOptions
    from hydra_aci.core.schema import Budget, CauseKind

    world = booking_world(person=FakePauseChannel(attended=False))
    await seed(world)

    result = await world.spine().run(GOAL, options=RunOptions(budget=Budget(model_calls=0)))

    assert result.cost.model_calls == 0 and world.writer.commits == []
    assert any(c.kind is CauseKind.BUDGET for c in result.causes)


async def test_a_resume_while_the_run_itself_still_waits_changes_nothing() -> None:
    """Only a suspended task is resumed; the waiting run takes its own answer."""

    import asyncio

    class Slow(FakePauseChannel):
        def __init__(self) -> None:
            super().__init__()
            self.release = asyncio.Event()

        async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
            await self.release.wait()
            record = self.presented[-1]
            return PauseReply(PauseAnswer(decision=Decision.APPROVE, version_seen=record.version, device="term",
                                          at=record.created_at))

    person = Slow()
    world = booking_world(person=person)
    await seed(world)
    spine = world.spine()
    running = asyncio.create_task(spine.run(GOAL))
    while not person.presented:
        await asyncio.sleep(0)
    pause_id = person.presented[0].id
    await answer_in_store(world, pause_id, Decision.APPROVE)

    with pytest.raises(Exception, match="no result yet"):
        await spine.resume(pause_id)
    person.release.set()
    result = await running

    assert result.status is RunStatus.VERIFIED, result.causes
    assert len(world.writer.commits) == 1
