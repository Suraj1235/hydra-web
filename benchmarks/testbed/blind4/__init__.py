"""The fourth blind split, written in groups by authors who never saw Hydra's code.

Each group is a package beside this file, and adding one needs no edit anywhere else:

- ``sites.py``: ``build() -> list[Site]``, the group's own sites (names no other site uses);
- ``checks.py``: its checks, registered with ``benchmarks.testbed.judge.checks.check``;
- ``solutions.py``: ``SOLVERS``, a dict from check name to ``solve(solver, params) -> answer``,
  where ``solver`` is the ``reference.solutions.Solver`` of the run;
- ``accounts.json``: ``{site: [username, password]}`` (fixtures, not secrets);
- ``tasks.json``: the same shape as ``tasks/blind3.json``, every task with split ``blind4``.
"""

from __future__ import annotations

import importlib
import json
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parent


def groups() -> list[str]:
    return sorted(p.name for p in ROOT.iterdir() if p.is_dir() and (p / "tasks.json").is_file())


def module(group: str, name: str) -> ModuleType:
    return importlib.import_module(f"{__name__}.{group}.{name}")


def task_files() -> list[Path]:
    return [ROOT / g / "tasks.json" for g in groups()]


def accounts() -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for group in groups():
        path = ROOT / group / "accounts.json"
        if path.is_file():
            found.update({site: (user, password) for site, (user, password) in
                          json.loads(path.read_text(encoding="utf-8")).items()})
    return found


@cache
def solvers() -> dict[str, Any]:
    found: dict[str, Any] = {}
    for group in groups():
        found.update(module(group, "solutions").SOLVERS)
    return found


def files() -> list[Path]:
    """Everything that decides a verdict of this split, for its frozen hash."""

    return [p for p in ROOT.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
