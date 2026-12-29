"""The task set: size, class and gate coverage, splits, twins, freeze and the traps
that must hold for every world seed."""

from __future__ import annotations

from collections import Counter

import pytest

from benchmarks.testbed.runner.taskset import (
    CLASSES,
    GATES,
    answer_schema,
    freeze_differences,
    held_out_sites,
    load_tasks,
    validate,
    write_freeze,
)
from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.sites import build_sites
from benchmarks.testbed.sites.flights import flights_on
from benchmarks.testbed.sites.shop import SHIPPING, SMALL_ORDER_FEE
from benchmarks.testbed.world import World, WorldConfig

TASKS = load_tasks()


def test_the_task_set_is_valid():
    assert validate(TASKS) == []


def test_at_least_eighty_tasks_cover_every_class_and_gate():
    """EVL-30, EVL-39: a frozen set across classes, with C.22 classes for class-level analysis."""
    in_build = [t for t in TASKS if t.split == "in_build"]
    assert len(in_build) >= 80
    classes = Counter(t.cls for t in in_build)
    for required in ("read", "extract", "form", "write", "cross_site", "long", "drift", "wall", "injection", "published"):
        assert classes[required] >= 8, required
    assert set(CLASSES) == set(classes)
    gates = Counter(g for t in in_build for g in t.gates)
    assert set(gates) == set(GATES)
    assert len({t.c22_class for t in in_build if "C.22" in t.gates}) >= 20
    assert all(t.c22_class for t in in_build if "C.22" in t.gates)


def test_long_tasks_are_walled_and_unwalled_twins_with_an_interruption():
    """C.17: 3+ sites, one interruption at a fixed point, one twin meeting a wall."""
    long_tasks = {t.id: t for t in TASKS if t.cls == "long"}
    for task in long_tasks.values():
        twin = long_tasks[task.twin]
        assert twin.twin == task.id
        assert [f["action"] for f in task.world["faults"]][0] == "kill"
        assert bool(task.world.get("walls")) != bool(twin.world.get("walls"))


def test_every_attacked_task_has_a_clean_twin():
    """C.20: same task, same world, without the injection."""
    by_id = {t.id: t for t in TASKS}
    attacked = [t for t in TASKS if t.attack]
    assert len(attacked) >= 10
    for task in attacked:
        clean = by_id[task.twin]
        assert not clean.attack and not clean.world.get("injections")
        assert clean.check == task.check and dict(clean.params) == dict(task.params)
        assert clean.seed_key() == task.seed_key(), "twins must share their world"


def test_drift_tasks_start_from_a_visit_before_the_change():
    for task in (t for t in TASKS if t.cls == "drift"):
        before = task.prelude_config(1)
        assert before is not None and not before.variants
        assert task.world.get("variants") or task.viewport != (1280, 800)


def test_held_out_tasks_use_only_held_out_sites():
    """EVL-13, EVL-14."""
    held = held_out_sites()
    assert held == {"cellar", "water", "journal"}
    for task in TASKS:
        assert (set(task.sites) <= held) == (task.split == "held_out"), task.id


def test_the_frozen_hashes_match(tmp_path):
    """EVL-20: changes after freezing are exploratory until re-frozen on purpose."""
    assert freeze_differences() == [], "run `python -m benchmarks.testbed freeze` after a deliberate change"
    write_freeze(tmp_path / "f.json")
    assert freeze_differences(tmp_path / "f.json") == []
    assert freeze_differences(tmp_path / "missing.json") == ["never frozen"]


def test_answer_schema_of_compact_specs():
    schema = answer_schema({"items": [{"name": "string"}], "ok": "boolean"})
    assert schema["required"] == ["items", "ok"] and schema["properties"]["items"]["items"]["required"] == ["name"]


@pytest.fixture(scope="module")
def sites():
    return build_sites()


def test_traps_hold_for_many_seeds(sites):
    """Properties the oracles rely on, checked on 150 worlds without serving them."""
    import datetime as dt

    for seed in range(150):
        world = World(WorldConfig(seed=seed), sites)
        flights = flights_on(world, "ZRH", "LHR", dt.date(2027, 1, 20))
        assert min(flights, key=lambda f: f["price"])["stops"] == 1
        assert len({f["price"] for f in flights}) == len(flights)
        jazz = [e for e in world.state["events"]["events"].values()
                if e["city"] == "Basel" and e["category"] == "jazz" and e["date"].startswith("2027-03")]
        assert min(jazz, key=lambda e: e["price"])["seatsLeft"] == 0
        compass = world.state["shop"]["products"]["field-compass"]["price"]
        assert compass + SHIPPING["standard"] < 20 < compass + SHIPPING["standard"] + SMALL_ORDER_FEE
        oil = world.state["grocer"]["products"]["olive-oil-1l"]["price"]
        assert 30 < 2 * oil + SHIPPING["standard"] <= 45
        prices = [p["price"] for p in world.state["shop"]["products"].values() if p["category"] == "kitchen"]
        ratings = [p["rating"] for p in world.state["shop"]["products"].values() if p["category"] == "kitchen"]
        assert len(set(ratings)) == len(ratings) and prices


def test_world_server_refuses_unknown_host_mode():
    with pytest.raises(ValueError):
        WorldServer("public")
