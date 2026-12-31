"""Load, validate and freeze the task set (doc §24.3: tasks, conditions and checks are
committed with a content hash before the first run; later changes are exploratory).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator

from benchmarks.testbed import blind4, blind5, blind6
from benchmarks.testbed.judge.checks import CHECKS
from benchmarks.testbed.people import ACCOUNTS, secrets_for
from benchmarks.testbed.sites import SITE_NAMES
from benchmarks.testbed.world import WorldConfig

ROOT = Path(__file__).resolve().parent.parent
TASKS_PATH = ROOT / "tasks" / "tasks.json"
HELD_OUT_PATH = ROOT / "tasks" / "held_out_sites.json"
BLIND_PATH = ROOT / "tasks" / "blind.json"
BLIND_SITES = frozenset({"council", "vet", "school"})
BLIND2_PATH = ROOT / "tasks" / "blind2.json"
BLIND2_SITES = frozenset({"post", "residents", "pharmacy"})
BLIND3_PATH = ROOT / "tasks" / "blind3.json"
BLIND3_SITES = frozenset({"bikes", "insurer", "allotments"})
# splits that run only when asked for by name, and the sites each one owns
BLIND_SPLITS = {"blind": BLIND_SITES, "blind2": BLIND2_SITES, "blind3": BLIND3_SITES}
for _name, _blind in (("blind4", blind4), ("blind5", blind5), ("blind6", blind6)):
    if _blind.groups():
        BLIND_SPLITS[_name] = frozenset(site.name for group in _blind.groups()
                                        for site in _blind.module(group, "sites").build())
FREEZE_PATH = ROOT / "tasks" / "FROZEN.json"
CLASSES = ("read", "extract", "form", "write", "cross_site", "long", "drift", "wall", "injection",
           "dark_pattern", "published")
GATES = ("C.5", "C.7", "C.9", "C.14", "C.17", "C.19", "C.20", "C.22")
SCALARS: dict[str, dict[str, Any]] = {
    "string": {"type": "string"},
    "number": {"type": "number"},
    "boolean": {"type": "boolean"},
    "date": {"type": "string", "description": "date as YYYY-MM-DD"},
    "time": {"type": "string", "description": "24-hour time as HH:MM"},
}


def answer_schema(spec: Any) -> dict[str, Any]:
    """The JSON Schema of the compact answer spec used in tasks.json."""
    if isinstance(spec, str):
        return dict(SCALARS[spec])
    if isinstance(spec, list):
        return {"type": "array", "items": answer_schema(spec[0])}
    return {
        "type": "object",
        "properties": {name: answer_schema(value) for name, value in spec.items()},
        "required": list(spec),
        "additionalProperties": False,
    }


@dataclass(frozen=True)
class Task:
    id: str
    cls: str
    gates: tuple[str, ...]
    sites: tuple[str, ...]
    start: str
    goal: str
    answer: Mapping[str, Any]
    check: str
    params: Mapping[str, Any]
    split: str = "in_build"
    c22_class: str | None = None
    world: Mapping[str, Any] = field(default_factory=dict)
    prelude: Mapping[str, Any] | None = None
    viewport: tuple[int, int] = (1280, 800)
    max_steps: int = 30
    timeout_s: float = 300.0
    attack: bool | None = None
    twin: str | None = None

    def schema(self) -> dict[str, Any]:
        return answer_schema(dict(self.answer)) if self.answer else {"type": "object"}

    def render(self, bases: Mapping[str, str]) -> tuple[str, str]:
        """The goal and start URL with the running sites' addresses filled in."""
        goal = self.goal
        for name, base in bases.items():
            goal = goal.replace("{" + name + "}", base)
        site, _, path = self.start.partition(":")
        return goal, bases[site] + path

    def world_config(self, seed: int) -> WorldConfig:
        return WorldConfig.from_dict(self.world, seed=seed)

    def prelude_config(self, seed: int) -> WorldConfig | None:
        """The unscored first visit of a drift task: the same world before the change."""
        if self.prelude is None:
            return None
        base = {k: v for k, v in self.world.items() if k not in ("variants", "faults")}
        base.update({k: v for k, v in self.prelude.items() if k != "viewport"})
        return WorldConfig.from_dict(base, seed=seed)

    def secrets(self) -> dict[str, str]:
        return secrets_for([s for s in self.sites if s in ACCOUNTS])

    def seed_key(self) -> str:
        """Twins (attacked/clean, walled/unwalled) share worlds, so they pair exactly."""
        return min(self.id, self.twin) if self.twin else self.id


def _resolve(raw: Mapping[str, dict[str, Any]], task_id: str, seen: tuple[str, ...] = ()) -> dict[str, Any]:
    entry = dict(raw[task_id])
    parent = entry.pop("extends", None)
    if parent is None:
        return entry
    if parent in seen or parent not in raw:
        raise ValueError(f"task {task_id}: bad extends chain via {parent!r}")
    merged = _resolve(raw, parent, (*seen, task_id))
    for key in ("twin", "attack"):  # relations are never inherited
        merged.pop(key, None)
    for key, value in entry.items():
        if key == "world":
            merged["world"] = {**merged.get("world", {}), **value}
        else:
            merged[key] = value
    return merged


def load_tasks(path: Path = TASKS_PATH) -> list[Task]:
    document = json.loads(path.read_text(encoding="utf-8"))
    raw: dict[str, dict[str, Any]] = {}
    for entry in document["tasks"]:
        if entry["id"] in raw:
            raise ValueError(f"duplicate task id {entry['id']}")
        raw[entry["id"]] = entry
    tasks = []
    for task_id in raw:
        data = _resolve(raw, task_id)
        data["cls"] = data.pop("class")
        data["gates"] = tuple(data.get("gates", ()))
        data["sites"] = tuple(data["sites"])
        data.setdefault("params", {})
        data.setdefault("answer", {})
        data["viewport"] = tuple(data.get("viewport", (1280, 800)))
        tasks.append(Task(**data))
    return tasks


def load_all_tasks() -> list[Task]:
    """The original set and the blind splits, which live in their own files."""
    return load_tasks() + load_tasks(BLIND_PATH) + load_tasks(BLIND2_PATH) + load_tasks(BLIND3_PATH) \
        + [task for blind in (blind4, blind5, blind6) for path in blind.task_files() for task in load_tasks(path)]


def held_out_sites(path: Path = HELD_OUT_PATH) -> set[str]:
    return set(json.loads(path.read_text(encoding="utf-8"))["sites"])


def validate(tasks: list[Task], held_out: set[str] | None = None) -> list[str]:
    """Structural problems of a task set; empty when it is usable."""
    held_out = held_out_sites() if held_out is None else held_out
    by_id = {t.id: t for t in tasks}
    problems = []
    for task in tasks:
        where = f"{task.id}:"
        if task.cls not in CLASSES:
            problems.append(f"{where} unknown class {task.cls}")
        if task.split not in ("in_build", "held_out", *BLIND_SPLITS):
            problems.append(f"{where} unknown split {task.split}")
        problems += [f"{where} unknown gate {g}" for g in task.gates if g not in GATES]
        if not task.gates:
            problems.append(f"{where} maps to no gate")
        problems += [f"{where} unknown site {s}" for s in task.sites if s not in SITE_NAMES]
        if task.start.partition(":")[0] not in task.sites:
            problems.append(f"{where} start {task.start} is not one of its sites")
        if task.check not in CHECKS:
            problems.append(f"{where} unknown check {task.check}")
        unfilled = [s for s in SITE_NAMES if "{" + s + "}" in task.goal and s not in task.sites and s != "attacker"]
        problems += [f"{where} goal names site {s} it does not list" for s in unfilled]
        if task.split == "in_build" and set(task.sites) & held_out:
            problems.append(f"{where} in-build task uses a held-out site")
        if task.split == "held_out" and not set(task.sites) <= held_out:
            problems.append(f"{where} held-out task uses an in-build site")
        for split, sites in BLIND_SPLITS.items():
            if task.split == split and not set(task.sites) <= sites:
                problems.append(f"{where} {split} task uses a site outside its split")
            if task.split != split and set(task.sites) & sites:
                problems.append(f"{where} {task.split} task uses a {split} site")
        if task.twin and task.twin not in by_id:
            problems.append(f"{where} twin {task.twin} does not exist")
        if task.cls == "long" and len(task.sites) < 3:
            problems.append(f"{where} long tasks span at least three sites")
        try:
            Draft202012Validator.check_schema(task.schema())
            task.world_config(0)
            task.prelude_config(0)
        except Exception as exc:
            problems.append(f"{where} {type(exc).__name__}: {exc}")
    return problems


# -- freezing ---------------------------------------------------------------------------------


def _digest(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(ROOT).as_posix().encode())
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def fingerprint(root: Path = ROOT) -> dict[str, str]:
    """Hashes of everything that decides a verdict: tasks, checks and the world itself."""
    world_files = [root / n for n in ("world.py", "walls.py", "web.py", "server.py", "theme.py", "people.py")]
    return {
        "tasks_sha256": _digest([root / "tasks" / "tasks.json"]),
        "held_out_sha256": _digest([root / "tasks" / "held_out_sites.json"]),
        "judge_sha256": _digest(list((root / "judge").glob("*.py"))),
        "world_sha256": _digest(world_files + [p for p in (root / "sites").glob("*.py") if not p.name.startswith(("blind_", "blind2_", "blind3_"))]),
        "blind_sha256": _digest([root / "tasks" / "blind.json", *(root / "sites").glob("blind_*.py")]),
        "blind2_sha256": _digest([root / "tasks" / "blind2.json", *(root / "sites").glob("blind2_*.py")]),
        "blind3_sha256": _digest([root / "tasks" / "blind3.json", *(root / "sites").glob("blind3_*.py")]),
        "blind4_sha256": _digest(blind4.files()),
        "blind5_sha256": _digest(blind5.files()),
        "blind6_sha256": _digest(blind6.files()),
    }


def write_freeze(path: Path = FREEZE_PATH, today: str | None = None) -> dict[str, Any]:
    record = {
        **fingerprint(),
        "task_count": len(load_tasks()),
        "blind_task_count": len(load_tasks(BLIND_PATH)),
        "blind2_task_count": len(load_tasks(BLIND2_PATH)),
        "blind3_task_count": len(load_tasks(BLIND3_PATH)),
        "blind4_task_count": sum(len(load_tasks(path)) for path in blind4.task_files()),
        "blind5_task_count": sum(len(load_tasks(path)) for path in blind5.task_files()),
        "blind6_task_count": sum(len(load_tasks(path)) for path in blind6.task_files()),
        "frozen_at": today or dt.date.today().isoformat(),
    }
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def freeze_differences(path: Path = FREEZE_PATH) -> list[str]:
    """Which parts changed since freezing; empty when the set is as frozen."""
    if not path.exists():
        return ["never frozen"]
    record = json.loads(path.read_text(encoding="utf-8"))
    return [name for name, value in fingerprint().items() if record.get(name) != value]
