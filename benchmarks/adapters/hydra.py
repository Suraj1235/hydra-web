"""The Hydra harness as a testbed system: ``--system benchmarks.adapters.hydra:factory``.

Hydra runs in its own process (``hydra_aci.core.surfaces.job``), which never
imports the testbed; this factory only starts it. Set ``HYDRA_SCRIPTED_PLANS`` to
a file or folder of hand-written plans to check the wiring without a model.
"""

from __future__ import annotations

import os

from benchmarks.testbed.runner.adapter import SubprocessAdapter, python_command


def factory() -> SubprocessAdapter:
    adapter = SubprocessAdapter("hydra", python_command("hydra_aci.core.surfaces.job"), env={
        "HYDRA_ALLOW_PRIVATE": "127.0.0.0/8",  # the testbed's loopback sites
        "HYDRA_TEST_APPROVER": "1"})  # the testbed's simulated person answers its approvals
    # Hydra launches its own browser; asking for the harness's makes the runner apply a drift task's
    # earlier screen size to its learning visit (the job's viewport is all Hydra reads of it).
    adapter.needs_browser = True
    adapter.uses_model = not os.environ.get("HYDRA_SCRIPTED_PLANS")
    return adapter
