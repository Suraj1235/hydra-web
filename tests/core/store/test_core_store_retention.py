"""Retention (Appendix B): bounded, at most hourly, never dropping what safety or evidence needs."""

from __future__ import annotations

from datetime import timedelta

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import START, FakeClock, make_evidence, make_key, make_timed


async def _finished_task(store: SqliteStore, task: str, age_s: int, *, state: s.TaskState = s.TaskState.DONE,
                         site: str = "shop.example") -> None:
    at = START - timedelta(seconds=age_s)
    await store.put_task(s.TaskRecord(id=task, goal="g", state=state, created_at=at, updated_at=at))
    await store.append_evidence(task, make_evidence(f"ev_{task}", url=f"https://{site}/p"))


@pytest.mark.asyncio
async def test_each_site_keeps_its_newest_traces_and_nothing_unsettled_is_dropped(
        store: SqliteStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """LRN-90: 500 traces per site (lowered here); running, in-flight and open-pause tasks stay."""

    monkeypatch.setattr(s.constants, "TRACES_PER_SITE", 2)
    key = make_key(side_effect=s.SideEffect.FINANCIAL, verb=s.OperationVerb.CREATE, entity="Order")
    await _finished_task(store, "newest", 10)
    await _finished_task(store, "second", 20)
    await _finished_task(store, "old-done", 30)
    await _finished_task(store, "old-running", 40, state=s.TaskState.RUNNING)
    await _finished_task(store, "old-in-flight", 50)
    await store.put_effect("old-in-flight", s.EffectEntry(site="shop.example", intent_id="i1", operation=key,
                                                          at=START, cannot_undo=True))
    await _finished_task(store, "old-waiting", 60)
    card = s.PauseCard(reason=s.PauseReason.SEND, title="Send", site="shop.example")
    await store.put_pause(s.PauseRecord(id="p", task="old-waiting", card=card, created_at=START))
    await _finished_task(store, "old-cited", 70)
    await store.put_effect("old-cited", s.EffectEntry(site="shop.example", intent_id="i2", operation=key, at=START,
                                                      state=s.EffectState.CONFIRMED, read_back="ev_old-cited",
                                                      cannot_undo=True))
    await _finished_task(store, "other-site", 80, site="bank.example")

    report = await store.prune(force=True)

    kept = {name for name in ("newest", "second", "old-done", "old-running", "old-in-flight", "old-waiting",
                              "old-cited", "other-site") if await store.get_task(name) is not None}
    assert kept == {"newest", "second", "old-running", "old-in-flight", "old-waiting", "other-site"}
    assert report is not None and report.tasks == 2
    assert await store.get_evidence("ev_old-done") is None
    assert await store.get_evidence("ev_old-cited") is not None  # the ledger still cites it
    assert await store.effect_by_intent("i2") is not None  # duplicate checks need the ledger


@pytest.mark.asyncio
async def test_rows_and_their_evidence_go_after_24_months(store: SqliteStore, clock: FakeClock) -> None:
    """Appendix B Table 78: store rows are kept 24 months by default."""

    await _finished_task(store, "t", 0)
    row = {"order": make_timed("order", "A1", evidence="ev_t")}
    await store.put_rows("shop.example", None, [row], key=["order"])
    clock.advance(timedelta(days=700).total_seconds())
    await store.prune(force=True)
    assert await store.get_rows("shop.example") == [row]
    clock.advance(timedelta(days=60).total_seconds())
    report = await store.prune(force=True)
    assert report is not None and report.rows == 1
    assert await store.get_rows("shop.example") == []


@pytest.mark.asyncio
async def test_pruning_runs_at_most_once_an_hour(store: SqliteStore, clock: FakeClock) -> None:
    """LRN-90: maintenance never taxes every write."""

    assert await store.prune() is None  # it ran when the store opened
    clock.advance(s.constants.PRUNE_MIN_INTERVAL_S - 1)
    assert await store.prune() is None
    clock.advance(1)
    assert await store.prune() is not None
    assert await store.prune() is None
