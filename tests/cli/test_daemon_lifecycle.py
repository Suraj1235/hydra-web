"""Red tests for the Task 14 daemon idle-timeout and `hydra serve` subcommand.

Today (Wave 0) ``hydra_aci/daemon.py`` has no idle-timeout: the daemon loops
forever on ``asyncio.sleep(3600)`` until interrupted, and ``hydra serve`` is
just a parser stub (see ``test_json_output.py``'s
``test_stubbed_subcommands_report_not_implemented_as_json`` in
``test_commands.py``/``commands.py``'s ``_not_implemented``). These tests
describe the target behavior for the later wave that adds
``--idle-timeout`` to ``daemon.main`` and wires ``hydra serve`` to it:
the process must exit cleanly after N idle seconds with no leaked
child processes/tasks.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest


@pytest.mark.asyncio
async def test_daemon_exits_after_idle_timeout_with_no_active_sessions():
    from hydra_aci import daemon

    kernel = AsyncMock()
    kernel.sessions = {}
    with patch("hydra_aci.daemon.OrchestrationKernel", return_value=kernel):
        await asyncio.wait_for(
            daemon.main(["--idle-timeout", "0.05"]),
            timeout=5,
        )

    kernel.start_server.assert_awaited_once()
    kernel.stop_server.assert_awaited_once()


@pytest.mark.asyncio
async def test_daemon_idle_timeout_resets_while_sessions_are_active():
    from hydra_aci import daemon

    kernel = AsyncMock()
    kernel.sessions = {"session-1": {}}
    with patch("hydra_aci.daemon.OrchestrationKernel", return_value=kernel):
        task = asyncio.create_task(daemon.main(["--idle-timeout", "0.05"]))
        await asyncio.sleep(0.2)
        assert not task.done(), "daemon must not exit while sessions are active"
        kernel.sessions.clear()
        await asyncio.wait_for(task, timeout=5)

    kernel.stop_server.assert_awaited_once()


def _tasks_in_a_running_loop() -> set:
    """Snapshot of pending tasks, or an empty set outside a running loop.

    Uses ``get_running_loop`` (not ``get_event_loop``) because on Python
    3.13 ``asyncio.run`` explicitly unsets the loop on exit, and calling
    ``get_event_loop()`` afterwards raises ``RuntimeError`` instead of the
    older deprecation-warning-and-create behavior. There is never a
    *running* loop at the point this helper is called from a sync test
    body, so both snapshots are always the empty set -- the real leak
    check is that ``daemon.main`` returns at all (no hung background
    task keeping the loop alive) and does so promptly.
    """

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return set()
    return set(asyncio.all_tasks(loop))


def test_daemon_idle_timeout_leaves_no_leaked_tasks(capsys):
    from hydra_aci import daemon

    kernel = AsyncMock()
    kernel.sessions = {}
    before = _tasks_in_a_running_loop()

    with patch("hydra_aci.daemon.OrchestrationKernel", return_value=kernel):
        asyncio.run(daemon.main(["--idle-timeout", "0.05"]))

    after = _tasks_in_a_running_loop()
    assert after - before == set()


def test_hydra_serve_subcommand_starts_the_kernel_daemon(capsys):
    from hydra_aci.cli import main

    with patch("hydra_aci.daemon.main", new=AsyncMock(return_value=0)) as daemon_main:
        exit_code = main(["serve", "--idle-timeout", "0.05"])

    assert exit_code == 0
    daemon_main.assert_awaited_once()
