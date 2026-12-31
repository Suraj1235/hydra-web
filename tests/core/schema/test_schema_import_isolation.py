"""Importing the new core loads none of the old parts it replaces (BUILD rules)."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap

FORBIDDEN = ("hydra_aci.heads.head5_camouflage", "hydra_aci.challenges", "hydra_aci.runtime.orchestrator")


def _run(code: str) -> dict:
    out = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True,
                         timeout=120, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_importing_every_core_module_loads_no_head5_challenges_or_orchestrator() -> None:
    """Every module under hydra_aci.core, in a clean interpreter."""

    report = _run(f"""
        import importlib, json, pkgutil, sys
        import hydra_aci.core
        lazy = "hydra_aci.core.schema" not in sys.modules
        failed = {{}}
        for info in pkgutil.walk_packages(hydra_aci.core.__path__, "hydra_aci.core."):
            try:
                importlib.import_module(info.name)
            except Exception as error:  # another area may be mid-edit; its tests report it
                failed[info.name] = repr(error)
        bad = [m for m in sys.modules if m.startswith({FORBIDDEN!r})]
        print(json.dumps({{"lazy": lazy, "bad": bad, "failed": failed}}))
    """)
    assert report["lazy"], "import hydra_aci.core must not load the schema eagerly"
    assert report["bad"] == []
    mine = ("hydra_aci.core.schema", "hydra_aci.core.ports", "hydra_aci.core.testing")
    assert not [name for name in report["failed"] if name.startswith(mine)], report["failed"]


def test_the_core_loads_only_itself_from_hydra() -> None:
    report = _run("""
        import json, sys
        import hydra_aci.core.ports, hydra_aci.core.testing
        rest = sorted(m for m in sys.modules if m.startswith("hydra_aci") and not m.startswith("hydra_aci.core"))
        print(json.dumps({"rest": rest}))
    """)
    assert report["rest"] == ["hydra_aci", "hydra_aci._version"]


def test_the_public_exports_resolve_lazily() -> None:
    """``from hydra_aci import Hydra`` works, and importing the package alone loads no core module."""

    report = _run("""
        import json, sys
        import hydra_aci
        early = sorted(m for m in sys.modules if m.startswith("hydra_aci.core"))
        missing = [n for n in hydra_aci.__all__ if not hasattr(hydra_aci, n)]
        from hydra_aci import Hydra, RunResult, RunStatus
        from hydra_aci.core import api
        print(json.dumps({"early": early, "missing": missing, "same": Hydra is api.Hydra,
                          "absent": hasattr(hydra_aci, "no_such_thing")}))
    """)
    assert report == {"early": [], "missing": [], "same": True, "absent": False}


def test_the_public_api_and_the_mcp_server_import_without_playwright() -> None:
    """A plain install has no Playwright (the ``browser`` extra): Hydra and hydra-mcp must still import."""

    report = _run("""
        import json, sys
        sys.modules["playwright"] = sys.modules["playwright.async_api"] = None  # any import of it now fails
        from hydra_aci import Hydra
        import hydra_aci.core.surfaces.compat, hydra_aci.core.surfaces.gateway, hydra_aci.core.surfaces.mcp_server
        from hydra_aci.core.api import _browser_host
        from hydra_aci.core.net.addresses import AllowList
        print(json.dumps({"browser": _browser_host(AllowList()) is not None}))
    """)
    assert report == {"browser": False}
