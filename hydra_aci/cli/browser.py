"""``hydra install-browser``: Playwright and its Chromium, for pages and site exploring."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from typing import Any, Callable, Dict, List, Optional

__all__ = ["install_browser"]


def install_browser(
    *,
    browsers: tuple[str, ...] = ("chromium",),
    run: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Provision Playwright and the browser binary Hydra's default backend needs.

    The lightweight core distribution intentionally omits Playwright, while any
    target without a discoverable structured surface needs the browser-as-probe
    path. An explicit ``hydra install-browser`` therefore bootstraps the bounded
    Playwright dependency when necessary and then installs Chromium. The command
    never invokes a shell and never needs a third-party API credential.

    Never raises -- returns a ``{"ok": bool, "detail": str, ...}`` report so the
    CLI can print clean JSON even on failure. ``run`` is an injectable
    subprocess runner for tests.
    """
    runner = run if run is not None else subprocess.run
    dependency_command: Optional[List[str]] = None
    if importlib.util.find_spec("playwright") is None:
        dependency_command = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "playwright>=1.64,<2",
        ]
        try:
            runner(dependency_command, check=True)
        except Exception as exc:  # noqa: BLE001 - report, never raise
            return {
                "ok": False,
                "stage": "dependency",
                "detail": f"playwright dependency install failed: {exc}",
                "command": dependency_command,
            }
    cmd = [sys.executable, "-m", "playwright", "install", *browsers]
    try:
        runner(cmd, check=True)
        return {
            "ok": True,
            "stage": "complete",
            "detail": f"installed: {', '.join(browsers)}",
            "command": cmd,
            "dependency_command": dependency_command,
        }
    except Exception as exc:  # noqa: BLE001 - report, never raise
        return {
            "ok": False,
            "stage": "browser",
            "detail": f"playwright browser install failed: {exc}",
            "command": cmd,
            "dependency_command": dependency_command,
        }
