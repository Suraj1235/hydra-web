"""Separate processes on one store compete for one account and one bucket (SPN-96, SPN-109)."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.store import SqliteStore

WORKERS, ROUNDS = 4, 5

CHILD = textwrap.dedent("""
    import asyncio, json, sys, time
    from pathlib import Path
    from hydra_aci.core import schema as s
    from hydra_aci.core.kernel import SqliteKernel
    from hydra_aci.core.store import SqliteStore

    path, worker, rounds = sys.argv[1], sys.argv[2], int(sys.argv[3])
    account = s.AccountRef(site="shop.example", identity="person_session", account_id="me")
    key = s.OperationKey(site="shop.example", side_effect="financial", verb="create", entity="Order")

    async def main():
        async with SqliteStore(path) as store:
            kernel = SqliteKernel(store, poll_s=0.01)
            while not Path(path + ".go").exists():
                time.sleep(0.005)
            held, sent = [], []
            for index in range(rounds):
                task = f"w{worker}.{index}"
                await kernel.apply_task(task, "plan")
                await kernel.apply_task(task, "start")
                await kernel.leases.acquire(account, task, attended=True, wait_cap_s=60)
                start = time.monotonic()
                entry = s.EffectEntry(site="shop.example", intent_id=task, operation=key, at=store.clock.now(),
                                      cannot_undo=True)
                await kernel.begin_commit(account, task, entry)
                await asyncio.sleep(0.01)
                await store.put_effect(task, entry.evolve(state=s.EffectState.CONFIRMED, read_back="ev"))
                held.append((start, time.monotonic()))
                await kernel.leases.release(account, task)
                await kernel.rates.acquire("r.example", s.IdentityMode.PERSON_SESSION)
                sent.append(time.time())
            print(json.dumps({"held": held, "sent": sent}))

    asyncio.run(main())
""")


@pytest.mark.asyncio
async def test_processes_never_hold_one_account_twice_or_exceed_one_bucket(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    async with SqliteStore(path):
        pass
    children = [subprocess.Popen([sys.executable, "-c", CHILD, str(path), str(i), str(ROUNDS)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(WORKERS)]
    time.sleep(0.3)
    Path(f"{path}.go").touch()
    reports = []
    for child in children:
        out, err = child.communicate(timeout=180)
        assert child.returncode == 0, err
        reports.append(json.loads(out.strip().splitlines()[-1]))

    held = sorted(tuple(pair) for report in reports for pair in report["held"])
    assert len(held) == WORKERS * ROUNDS
    assert all(end <= start for (_, end), (start, _) in zip(held, held[1:], strict=False)), "two writers at once"
    sent = sorted(stamp for report in reports for stamp in report["sent"])
    rate, burst, jitter = s.constants.PERSON_REQUESTS_PER_S, s.constants.PERSON_BURST, 0.5
    for first in range(len(sent)):
        for last in range(first, len(sent)):
            assert last - first + 1 <= burst + rate * (sent[last] - sent[first] + jitter)

    async with SqliteStore(path) as store:
        entries = [await store.effect_by_intent(f"w{w}.{r}") for w in range(WORKERS) for r in range(ROUNDS)]
        assert all(e is not None and e.state is s.EffectState.CONFIRMED for e in entries)
