"""After a crash (§13.8.5): suspend what was running, keep only leases with a commit in flight."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from core_kernel_support import account, effect
from hydra_aci.core import schema as s
from hydra_aci.core.kernel import RecoveryReport, SqliteKernel
from hydra_aci.core.store import SqliteStore

CRASHING = textwrap.dedent("""
    import asyncio, json, sys, time
    from hydra_aci.core import schema as s
    from hydra_aci.core.kernel import SqliteKernel
    from hydra_aci.core.store import SqliteStore

    async def main():
        store = SqliteStore(sys.argv[1])
        kernel = SqliteKernel(store, contexts=4)
        for task, site in (("buying", "shop.example"), ("drafting", "mail.example")):
            await kernel.apply_task(task, "plan")
            await kernel.apply_task(task, "start")
            await kernel.apply_node(task, task + ".n", "ready")
            await kernel.apply_node(task, task + ".n", "run")
            account = s.AccountRef(site=site, identity="person_session", account_id="me")
            await kernel.leases.try_acquire(account, task, attended=True)
        key = s.OperationKey(site="shop.example", side_effect="financial", verb="create", entity="Order")
        await store.put_effect("buying", s.EffectEntry(site="shop.example", intent_id="i1", operation=key,
                                                        at=store.clock.now(), cannot_undo=True))
        context = await kernel.contexts.lease("drafting", "drafting.n", identity=s.IdentityMode.AGENT,
                                              site="mail.example")
        await kernel.contexts.opened(context.id)
        async with kernel.slots.model_call("api.example", "drafting.n"):
            print(json.dumps({"ready": True}), flush=True)
            time.sleep(60)

    asyncio.run(main())
""")


@pytest.mark.asyncio
async def test_a_restart_suspends_the_dead_runs_tasks_and_frees_what_they_cannot_need(tmp_path: Path) -> None:
    """SPN-122, SPN-123."""

    path = tmp_path / "s.db"
    child = subprocess.Popen([sys.executable, "-c", CRASHING, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout is not None
        assert json.loads(child.stdout.readline())["ready"]
        async with SqliteStore(path) as store:
            kernel = SqliteKernel(store, contexts=4)
            assert await kernel.recover() == RecoveryReport()  # the other process is alive: untouched
            mine = account("bank.example")
            await kernel.leases.try_acquire(mine, "local", attended=True)

            child.kill()
            child.wait(timeout=30)
            report = await kernel.recover()

            assert sorted(report.suspended) == ["buying", "drafting"]
            assert report.leases_kept == (account("shop.example"),) and report.leases_released == 1
            assert await kernel.state_of(s.KernelUnit.TASK, "buying") == "suspended"
            assert await kernel.state_of(s.KernelUnit.NODE, "buying.n") == "paused"
            assert await kernel.leases.holder(account("mail.example")) is None
            held = await kernel.leases.holder(account("shop.example"))
            assert held is not None and held.state is s.LeaseState.EXPIRING
            assert (await kernel.leases.holder(mine)).task == "local"
            counts = await store.db.read(lambda c: [c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                                                    for t in ("contexts", "slots", "slot_waiters")])
            assert counts == [0, 0, 0]

            # Reconciliation reads the commit back; only then may anyone else write.
            [(task, entry)] = await store.unreconciled_effects()
            assert task == "buying" and entry.state is s.EffectState.ATTEMPTING
            await store.put_effect(task, effect("i1", state=s.EffectState.CONFIRMED))
            assert await kernel.leases.holder(account("shop.example")) is None
    finally:
        child.kill()
        child.wait()
