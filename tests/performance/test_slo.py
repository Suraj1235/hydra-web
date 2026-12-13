"""Task 17 SLO / perf-budget tests: no-heavy-deps-on-the-fast-path + startup budget.

Both tests below drive the actual production import graph in a FRESH,
subprocess-isolated interpreter rather than in-process. That isolation is
required for a true signal on two counts:

1. Other tests in the FULL suite (browser/enclave tests, H8 vector-search
   tests, etc.) legitimately import playwright/numpy at process scope. If we
   asserted ``"playwright" not in sys.modules`` in the SAME pytest worker
   process, the result would depend on test execution order, not on what the
   structured-discovery code path itself imports -- exactly the false-signal
   trap the Task 17 brief calls out. A fresh ``python -c ...`` subprocess has
   an empty ``sys.modules`` for everything except the stdlib, so whatever
   shows up after the structured mount was imported BY this run, and only
   by this run.
2. It also proves the claim end-to-end against the REAL package import graph
   (``hydra_aci.sdk`` -> ``hydra_aci.runtime.orchestrator`` -> Heads 1-8),
   not a hand-picked subset of modules -- a transitive eager import several
   frames deep would still be caught.

The structured-discovery fixture below mirrors
``tests/test_fsm_challenge_applied.py::_structured_discovery``: it mocks
``HydraSDK._scout`` to return an already-discovered OpenAPI/api-first tool
(the shape H1's ProtocolScout produces for a structured/api-first target),
so the mount exercises the STRUCTURED path without touching a real network
or browser.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
import time


_STRUCTURED_MOUNT_PROBE = textwrap.dedent(
    """
    import asyncio
    import sys
    from unittest.mock import AsyncMock

    from hydra_aci.sdk import HydraSDK
    from hydra_aci.runtime import orchestrator as orchestrator_module


    def structured_discovery():
        tool = {
            "name": "list_products",
            "description": "List products from the public catalog",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": "https://shop.example/api/products",
                "source_type": "openapi",
            },
        }
        return {"api_found": True, "fallback_tools": [tool]}


    async def main():
        sdk = HydraSDK()
        orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
        sdk._scout = AsyncMock(return_value=(structured_discovery(), None))
        try:
            mounted = await orchestrator.mount(
                "https://shop.example", goal="list products", probe="off"
            )
            assert mounted["session_id"]
        finally:
            for session_id in tuple(sdk.kernel.sessions):
                await sdk.kernel.delete_session(session_id)
            await sdk.stop()


    asyncio.run(main())
    for module_name in ("playwright", "numpy"):
        print(f"{module_name}_imported={module_name in sys.modules}")
    """
)


def _run_structured_mount_probe(tmp_path, env_overrides=None):
    """Run the structured-mount probe in a fresh subprocess; return its stdout."""
    import os

    env = dict(os.environ)
    # Hermetic: don't let this probe touch the developer's real archive DB
    # or require prior authorization -- same pinning tests/conftest.py's
    # autouse fixtures apply in-process, applied here explicitly because a
    # subprocess does not inherit pytest fixtures.
    env["HYDRA_ARCHIVE_DB"] = str(tmp_path / "slo_probe_archive.db")
    env["HYDRA_AUTH_FILE"] = str(tmp_path / "slo_probe_no_auth.json")
    env.pop("HYDRA_AUTHORIZED_USE", None)
    if env_overrides:
        env.update(env_overrides)

    result = subprocess.run(
        [sys.executable, "-c", _STRUCTURED_MOUNT_PROBE],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"structured-mount probe subprocess failed:\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    return result.stdout


def _probe_flag(stdout: str, module_name: str) -> bool:
    marker = f"{module_name}_imported="
    for line in stdout.splitlines():
        if line.startswith(marker):
            return line[len(marker):].strip() == "True"
    raise AssertionError(f"probe did not report {marker!r}; stdout={stdout!r}")


class TestNoHeavyDepsOnStructuredPath:
    """SLO: a structured/api-first mount must not pull heavy optional deps."""

    def test_structured_discovery_does_not_import_playwright(self, tmp_path):
        stdout = _run_structured_mount_probe(tmp_path)
        assert _probe_flag(stdout, "playwright") is False, (
            "A structured (api-first) mount imported playwright -- the browser "
            "engine must stay off the fast path for targets that never need it."
        )

    def test_structured_discovery_does_not_import_numpy(self, tmp_path):
        # Fixed in Task 17 follow-up: head8_archive now detects vector support via
        # importlib.util.find_spec and imports numpy/sentence_transformers lazily
        # (module-level `np` is a lazy proxy; the SentenceTransformer model loads
        # only on first semantic search via VectorStore._ensure_model). So a plain
        # structured/api-first mount no longer pulls numpy onto the fast path.
        stdout = _run_structured_mount_probe(tmp_path)
        assert _probe_flag(stdout, "numpy") is False, (
            "A structured (api-first) mount imported numpy -- vector-search "
            "deps must stay off the fast path for a plain api-first mount."
        )


class TestStructuredStartupBudget:
    """A structured mount's cold subprocess wall-clock time stays bounded.

    The budget is deliberately generous: an UNLOADED box completes this in
    ~1.5-2.5s (interpreter startup + the full hydra_aci import graph), but a
    dev box or CI runner under heavy concurrent load (e.g. several -n auto
    workers, or several agents/builds running in parallel worktrees) was
    observed locally taking upwards of 10-13s for the exact same probe with
    zero code changes -- pure scheduling contention, not a regression. The
    budget below is set well above that observed noise floor so it never
    flakes under load; it exists to catch a GROSS regression (e.g. an
    accidental network call, model download, or O(minutes) blocking
    operation added to the structured mount path), not to enforce a tight
    perf target.
    """

    STARTUP_BUDGET_SECONDS = 90.0

    def test_structured_mount_subprocess_completes_within_budget(self, tmp_path):
        start = time.monotonic()
        _run_structured_mount_probe(tmp_path)
        elapsed = time.monotonic() - start
        assert elapsed < self.STARTUP_BUDGET_SECONDS, (
            f"Structured mount took {elapsed:.2f}s (budget "
            f"{self.STARTUP_BUDGET_SECONDS}s) -- cold-start regression on the "
            f"fast path."
        )
