"""Two or more processes on one store, and a process killed mid-run."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import textwrap
import time
from datetime import timedelta
from pathlib import Path

import pytest

from hydra_aci.core import schema as s
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import START, make_key

PRELUDE = """
import asyncio, json, os, sys, time
from pathlib import Path
from hydra_aci.core import schema as s
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import START, FakeClock, make_evidence, make_key
path, worker = sys.argv[1], sys.argv[2]
def wait_for_go():
    while not Path(path + ".go").exists():
        time.sleep(0.005)
def entry(intent="shared"):
    key = make_key(side_effect=s.SideEffect.FINANCIAL, verb=s.OperationVerb.CREATE, entity="Order")
    return s.EffectEntry(site="shop.example", intent_id=intent, operation=key, at=START, cannot_undo=True)
"""


def _spawn(path: Path, body: str, worker: int) -> subprocess.Popen[str]:
    code = PRELUDE + textwrap.dedent(body)
    return subprocess.Popen([sys.executable, "-c", code, str(path), str(worker)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def _go(path: Path, processes: list[subprocess.Popen[str]]) -> list[dict[str, object]]:
    time.sleep(0.2)
    Path(f"{path}.go").touch()
    reports = []
    for process in processes:
        out, err = process.communicate(timeout=120)
        assert process.returncode == 0, err
        reports.append(json.loads(out.strip().splitlines()[-1]))
    return reports


@pytest.mark.asyncio
async def test_processes_consume_one_pause_once_and_send_one_commit(store_path: Path) -> None:
    """SPN-93, EXE-126: across processes, one yes means one commit and one mapping."""

    async with SqliteStore(store_path) as store:
        card = s.PauseCard(reason=s.PauseReason.FINANCIAL, title="Buy", site="shop.example")
        now = store.clock.now()
        record = s.PauseRecord(id="p", task="t", card=card, created_at=now)
        await store.put_pause(record)
        answered = record.record(s.PauseAnswer(decision="approve", version_seen=1, device="d", at=now), now)
        assert await store.update_pause(answered, expected_version=1)

    body = """
    async def main():
        async with SqliteStore(path) as store:
            wait_for_go()
            consumed = await store.consume_pause("p")
            try:
                await store.put_effect("t", entry())
                sent = True
            except ValueError:
                sent = False
            name = await store.pin_name("shop.example", "From", f"w{worker}")
            for index in range(25):
                await store.append_evidence("t", make_evidence(f"ev_{worker}_{index}"))
        print(json.dumps({"consumed": consumed, "sent": sent, "name": name}))
    asyncio.run(main())
    """
    reports = _go(store_path, [_spawn(store_path, body, i) for i in range(4)])

    assert sum(bool(r["consumed"]) for r in reports) == 1
    assert sum(bool(r["sent"]) for r in reports) == 1
    assert len({r["name"] for r in reports}) == 1
    async with SqliteStore(store_path) as store:
        assert len(await store.evidence_for_task("t")) == 100
        assert len(await store.effect_history("shared")) == 1
    conn = sqlite3.connect(store_path)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()


@pytest.mark.asyncio
async def test_a_killed_process_loses_nothing_it_committed(store_path: Path) -> None:
    """Crash safety: what returned before SIGKILL is on disk; the dead instance is detected."""

    async with SqliteStore(store_path):
        pass
    body = """
    async def main():
        store = SqliteStore(path)
        await store.put_effect("t", entry("i-crash"))
        await store.append_evidence("t", make_evidence("ev_crash"))
        print(json.dumps({"instance": store.db.instance_id}), flush=True)
        time.sleep(60)
    asyncio.run(main())
    """
    child = _spawn(store_path, body, 0)
    assert child.stdout is not None
    instance = str(json.loads(child.stdout.readline())["instance"])
    async with SqliteStore(store_path) as store:
        assert await store.db.write(lambda _: store.db.alive(instance))
        child.kill()
        child.wait(timeout=30)
        assert not await store.db.write(lambda _: store.db.alive(instance))
        effect = await store.effect_by_intent("i-crash")
        assert effect is not None and effect.state is s.EffectState.ATTEMPTING
        assert await store.unreconciled_effects() == [("t", effect)]
        assert await store.get_evidence("ev_crash") is not None
        with pytest.raises(ValueError, match="read back"):
            await store.put_effect("t", effect)
        assert await store.effects_for_operation(
            make_key(side_effect=s.SideEffect.FINANCIAL, verb=s.OperationVerb.CREATE, entity="Order"),
            since=START - timedelta(days=1)) == [effect]
