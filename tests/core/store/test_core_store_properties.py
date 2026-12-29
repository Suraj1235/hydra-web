"""Property tests: no interleaving loses an answer, sends twice or revives a finished commit."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from hydra_aci.core import schema as s
from hydra_aci.core.store import EFFECT_NEXT, SqliteStore, StoreConflict
from hydra_aci.core.testing import START, FakeClock, make_key

DEVICES = st.sampled_from(["laptop", "phone", "node"])
DECISIONS = st.sampled_from(["approve", "decline"])


class PauseAndLedgerMachine(RuleBasedStateMachine):
    """Devices answer from possibly stale views while the host consumes and commits."""

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.tmp.name) / "s.db", clock=FakeClock())
        self.answers = 0
        self.consumed = 0
        self.views: dict[str, s.PauseRecord] = {}
        self.sent: list[s.EffectState] = []  # the recorded states of one intent
        key = make_key(side_effect=s.SideEffect.SEND, verb=s.OperationVerb.SUBMIT, entity="Message")
        self.entry = s.EffectEntry(site="x.example", intent_id="i", operation=key, at=START, cannot_undo=True)

    def _run(self, awaitable):  # type: ignore[no-untyped-def]
        return self.loop.run_until_complete(awaitable)

    @initialize()
    def show_card(self) -> None:
        card = s.PauseCard(reason=s.PauseReason.SEND, title="Send", site="x.example")
        record = s.PauseRecord(id="p", task="t", card=card, created_at=START)
        self._run(self.store.put_pause(record))
        self.views = {device: record for device in ("laptop", "phone", "node")}

    @rule(device=DEVICES)
    def sync(self, device: str) -> None:
        self.views[device] = self._run(self.store.get_pause("p"))

    @rule(device=DEVICES, decision=DECISIONS)
    def answer(self, device: str, decision: str) -> None:
        seen = self.views[device].version
        answer = s.PauseAnswer(decision=decision, version_seen=seen, device=device, at=START)
        while True:  # the host's compare-and-set loop
            current = self._run(self.store.get_pause("p"))
            if self._run(self.store.update_pause(current.record(answer, START), expected_version=current.version)):
                break
        self.answers += 1

    @rule()
    def consume(self) -> None:
        current = self._run(self.store.get_pause("p"))
        state = current.resolve(START).state
        if self._run(self.store.consume_pause("p", expected_version=current.version)):
            assert state is s.PauseState.APPROVED  # only a settled yes is ever used
            self.consumed += 1

    @rule(state=st.sampled_from(list(s.EffectState)))
    def record_effect(self, state: s.EffectState) -> None:
        needs_read_back = state in (s.EffectState.CONFIRMED, s.EffectState.MISMATCH, s.EffectState.UNDONE)
        entry = self.entry.evolve(state=state, read_back="ev" if needs_read_back else None)
        allowed = not self.sent or state in EFFECT_NEXT[self.sent[-1]]
        try:
            self._run(self.store.put_effect("t", entry))
        except StoreConflict:
            assert not allowed
        else:
            assert allowed
            self.sent.append(state)

    @invariant()
    def nothing_is_lost_or_used_twice(self) -> None:
        record = self._run(self.store.get_pause("p"))
        if record is None:
            return
        assert len(record.answers) == self.answers
        assert [a.version for a in record.answers] == list(range(2, 2 + self.answers))
        assert self.consumed <= 1
        history = [e.state for e in self._run(self.store.effect_history("i"))]
        assert history == self.sent
        # A second send only ever follows a read-back showing the first did not land.
        for before, after in zip(history, history[1:], strict=False):
            assert after is not s.EffectState.ATTEMPTING or before is s.EffectState.FAILED

    def teardown(self) -> None:
        self._run(self.store.close())
        self.loop.close()
        self.tmp.cleanup()


TestPauseAndLedger = PauseAndLedgerMachine.TestCase
TestPauseAndLedger.settings = settings(max_examples=30, stateful_step_count=25, deadline=None,
                                       suppress_health_check=[HealthCheck.too_slow])
