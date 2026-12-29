"""What the store refuses: secrets, oversize records, rewrites of history, lost answers, blind re-sends."""

from __future__ import annotations

import logging
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.store import RecordRefused, SqliteStore, StoreClosed
from hydra_aci.core.testing import START, FakeClock, make_capability, make_evidence, make_key, make_timed

CARD = "4111 1111 1111 1111"


def _card(pause: str = "p1", task: str = "t1", **card: object) -> s.PauseRecord:
    body = s.PauseCard(reason=s.PauseReason.SEND, title="Send the message", site="x.example", **card)
    return s.PauseRecord(id=pause, task=task, card=body, created_at=START)


def _answer(record: s.PauseRecord, decision: str, *, seen: int | None = None, device: str = "laptop") -> s.PauseRecord:
    answer = s.PauseAnswer(decision=decision, version_seen=seen or record.version, device=device, at=START)
    return record.record(answer, START)


@pytest.mark.asyncio
async def test_secret_looking_payloads_are_refused_and_logged_without_the_value(
        store: SqliteStore, caplog: pytest.LogCaptureFixture) -> None:
    """LRN-92, SAF-31: refused before writing, whatever the caller.

    A capability cannot even be built with one (the schema refuses it); the
    records below can, so the store is what keeps them off the disk.
    """

    caplog.set_level(logging.WARNING, logger="hydra_aci.core.store")
    token = "ghp_" + "a1" * 18
    with pytest.raises(ValueError, match="secret"):
        make_capability(description=f"pay with {CARD}")
    writes = [
        store.put_task(s.TaskRecord(id="t1", goal=f"use card {CARD}", created_at=START, updated_at=START)),
        store.put_node("t1", s.TaskNode(id="n1", goal=f"send {token}")),
        store.put_constraints("t1", s.ConstraintLedger(constraints=(s.Constraint(id="c", text=CARD),))),
        store.put_pause(_card(action=f"authorise with bearer {token}")),
        store.put_rows("x.example", None, [{"password": make_timed("password", "hunter2")}]),
        store.pin_name("x.example", token, "reference"),
    ]
    for write in writes:
        with pytest.raises(s.SecretValueError):
            await write

    assert await store.get_task("t1") is None and await store.task_nodes("t1") == []
    assert await store.get_pause("p1") is None and await store.get_rows("x.example") == []
    assert "refused a" in caplog.text and CARD not in caplog.text and token not in caplog.text
    raw = (store.db.path.read_bytes() + Path(f"{store.db.path}-wal").read_bytes())
    assert token.encode() not in raw and CARD.encode() not in raw


@pytest.mark.asyncio
async def test_oversize_records_are_refused(store: SqliteStore) -> None:
    """Appendix B bounds: nothing unbounded reaches disk."""

    huge = make_evidence(verbatim=s.Span(text="é" * 65_536), observed=s.Observation(
        kind="value", value=["x" * 2_000] * 100))
    with pytest.raises(RecordRefused):
        await store.append_evidence("t1", huge)
    with pytest.raises(RecordRefused):
        await store.put_rows("x.example", None, [{"note": make_timed("note", "y" * 70_000)}])
    assert await store.evidence_for_task("t1") == []


@pytest.mark.asyncio
async def test_evidence_and_the_effect_log_cannot_be_rewritten(store: SqliteStore) -> None:
    """EXE-126: append-only, even against code that writes the database directly."""

    await store.append_evidence("t1", make_evidence())
    with pytest.raises(ValueError, match="append only"):
        await store.append_evidence("t1", make_evidence(node="other"))
    key = make_key(side_effect=s.SideEffect.FINANCIAL, verb=s.OperationVerb.CREATE, entity="Order")
    await store.put_effect("t1", s.EffectEntry(site="x.example", intent_id="i1", operation=key, at=START,
                                               cannot_undo=True))
    for statement in ("UPDATE evidence SET record = '{}'", "DELETE FROM evidence",
                      "UPDATE effect_log SET state = 'failed'", "DELETE FROM effect_log",
                      "INSERT OR REPLACE INTO evidence (id, task_id, node, record) VALUES ('ev_0001', 't', 'n', '{}')"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            await store.db.write(lambda c, q=statement: c.execute(q))
    assert len(await store.evidence_for_task("t1")) == 1 and len(await store.effect_history("i1")) == 1


@pytest.mark.asyncio
async def test_a_commit_is_never_sent_again_before_the_site_is_read_back(store: SqliteStore) -> None:
    """EXE-126, BUILD decision 9: only a read-back showing it did not land allows another send."""

    key = make_key(side_effect=s.SideEffect.FINANCIAL, verb=s.OperationVerb.CREATE, entity="Order")
    sending = s.EffectEntry(site="shop.example", intent_id="i1", operation=key, at=START, cannot_undo=True)
    await store.put_effect("t1", sending)
    with pytest.raises(ValueError, match="read back"):
        await store.put_effect("t1", sending)
    unconfirmed = sending.evolve(state=s.EffectState.UNCONFIRMED)
    await store.put_effect("t1", unconfirmed)
    with pytest.raises(ValueError, match="read back"):
        await store.put_effect("t1", sending)

    await store.put_effect("t1", sending.evolve(state=s.EffectState.FAILED))
    await store.put_effect("t1", sending)  # read back showed nothing: the person may say yes again
    await store.put_effect("t1", sending.evolve(state=s.EffectState.CONFIRMED, read_back="ev_1"))
    with pytest.raises(ValueError):
        await store.put_effect("t1", sending)
    with pytest.raises(ValueError, match="another task"):
        await store.put_effect("t2", sending.evolve(state=s.EffectState.CONFIRMED, read_back="ev_1"))
    other = make_key(side_effect=s.SideEffect.FINANCIAL, verb=s.OperationVerb.CANCEL, entity="Order")
    with pytest.raises(ValueError, match="keeps its operation"):
        await store.put_effect("t1", sending.evolve(operation=other, state=s.EffectState.CONFIRMED, read_back="e"))


@pytest.mark.asyncio
async def test_the_persons_limits_are_never_dropped_or_rewritten(store: SqliteStore) -> None:
    """§14.11.6."""

    first = s.Constraint(id="c1", text="under 400 euros", kind="budget")
    await store.put_constraints("t1", s.ConstraintLedger(constraints=(first,)))
    for ledger in (s.ConstraintLedger(), s.ConstraintLedger(constraints=(first.evolve(text="under 900"),))):
        with pytest.raises(ValueError, match="never dropped"):
            await store.put_constraints("t1", ledger)
    assert (await store.constraints("t1")).constraints == (first,)


@pytest.mark.asyncio
async def test_a_pause_only_gains_answers_and_loses_none(store: SqliteStore) -> None:
    """SPN-91, SPN-92: the host versions; stale writers lose the race, not the answer."""

    record = _card()
    await store.put_pause(record)
    await store.put_pause(record)  # the same card again is a no-op
    yes = _answer(record, "approve")
    with pytest.raises(ValueError, match="update_pause"):
        await store.put_pause(yes)
    assert await store.update_pause(yes, expected_version=1)
    stale = _answer(record, "decline", device="phone")
    assert not await store.update_pause(stale, expected_version=1)
    assert await store.get_pause("p1") == yes

    rewritten = yes.evolve(card=s.PauseCard(reason=s.PauseReason.SEND, title="Send more", site="x.example"))
    dropped = s.PauseRecord(id="p1", task="t1", card=record.card, created_at=START, version=3)
    longer = yes.evolve(expires_at=yes.expires_at - timedelta(seconds=1))
    for bad in (rewritten, dropped, longer):
        with pytest.raises(ValueError, match="only adds answers"):
            await store.update_pause(bad, expected_version=2)
    assert not await store.update_pause(_card("absent"), expected_version=1)


@pytest.mark.asyncio
async def test_a_pause_is_used_once_and_never_past_a_later_or_disagreeing_answer(
        store: SqliteStore, clock: FakeClock) -> None:
    """SPN-93, SPN-94: no order, no write."""

    record = _card()
    await store.put_pause(record)
    yes = _answer(record, "approve")
    await store.update_pause(yes, expected_version=1)
    assert not await store.consume_pause("p1", expected_version=1)  # resolved before the answer
    assert await store.consume_pause("p1", expected_version=2)
    assert not await store.consume_pause("p1") and not await store.consume_pause("p1", expected_version=2)
    assert await store.open_pauses() == []

    two = _card("p2")
    await store.put_pause(two)
    laptop = _answer(two, "approve")
    await store.update_pause(laptop, expected_version=1)
    phone = _answer(laptop, "decline", seen=1, device="phone")  # the phone never saw the yes
    await store.update_pause(phone, expected_version=2)
    assert phone.resolve(START).state is s.PauseState.CONFLICT
    assert not await store.consume_pause("p2")
    assert [p.id for p in await store.open_pauses("t1")] == ["p2"]

    unanswered, refused = _card("p3"), _card("p4")
    await store.put_pause(unanswered)
    await store.put_pause(refused)
    await store.update_pause(_answer(refused, "decline"), expected_version=1)
    assert not await store.consume_pause("p3") and not await store.consume_pause("p4")
    assert await store.close_pause("p4") and not await store.close_pause("p4")
    later = _answer((await store.get_pause("p4")), "approve")
    await store.update_pause(later, expected_version=2)  # the answer is still recorded ...
    assert not await store.consume_pause("p4")  # ... but a retired card authorises nothing
    clock.advance(s.constants.PAUSE_LIFETIME_S + 1)
    assert not await store.consume_pause("p3")
    assert await store.open_pauses() == []
    assert not await store.consume_pause("never-existed")


@pytest.mark.asyncio
async def test_a_closed_store_refuses_work(store_path: Path, clock: FakeClock) -> None:
    opened = SqliteStore(store_path, clock=clock)
    await opened.close()
    await opened.close()
    with pytest.raises(StoreClosed):
        await opened.sites()
