#!/usr/bin/env python3
"""Portable stdio launcher for the Hydra Codex/Claude plugin."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import sys
from typing import Callable, Optional


class LauncherError(RuntimeError):
    """Raised when the plugin cannot locate an installed Hydra MCP server."""


def resolve_hydra_command(
    *,
    executable: Optional[str] = None,
    module_finder: Callable[[str], object | None] = importlib.util.find_spec,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> list[str]:
    """Return an argv vector for Hydra without shell parsing or interpolation."""
    active_python = executable or sys.executable
    try:
        module = module_finder("hydra_aci.cli")
    except (AttributeError, ImportError, ModuleNotFoundError, ValueError):
        module = None
    if module is not None:
        return [active_python, "-m", "hydra_aci", "mcp"]

    console_script = which("hydra-mcp")
    if console_script:
        launcher = Path(__file__).resolve()
        candidate = Path(console_script).resolve()
        if candidate != launcher:
            return [str(candidate)]

    raise LauncherError(
        "Hydra ACI is not installed in the Python environment used by this plugin. "
        "From the Hydra checkout, run `python -m pip install -e .`, then restart the host."
    )


def main() -> int:
    try:
        command = resolve_hydra_command()
    except LauncherError as exc:
        print(f"hydra-plugin: {exc}", file=sys.stderr)
        return 127

    command = [*command, *sys.argv[1:]]  # --site and --writes from the plugin's .mcp.json
    os.execv(command[0], command)
    return 0  # pragma: no cover - execv replaces the process


if __name__ == "__main__":
    raise SystemExit(main())
