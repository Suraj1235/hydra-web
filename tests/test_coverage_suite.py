"""The coverage suite's checkers are only worth their verdicts if each one
accepts the answer confirmed live (2026-10-22) and rejects the plausible wrong
one -- a neighbouring row, the unsorted first product, the subtotal instead of
the total, a version that merely STARTS with the right digits. Offline: the
live-truth lookups are stubbed."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks" / "live"))

import coverage_scenarios as cs  # noqa: E402
from coverage_suite import build_summary  # noqa: E402
from plain_browser_agent import parse_decision  # noqa: E402

CASES = {
    "CV01": ("The price is £51.77.", "£51.00"),
    "CV02": ("Total due: $251.00", "$100.00"),
    "CV03": ("uv 0.13.5", "uv 0.13.50"),
    "CV04": ("Pablo Neruda", "Albert Einstein"),
    "CV05": ("Douglas Adams", "Marilyn Monroe"),
    "CV06": ("Jane Austen", "Albert Einstein"),
    "CV07": ("Hello World!", "Loading..."),
    "CV09": ("You logged into a secure area!", "Your username is invalid!"),
    "CV10": ("Sauce Labs Onesie", "Sauce Labs Backpack"),
    "CV11": ("Total: $43.18", "Item total: $39.98"),
    "CV12": ("MIDDLE", "LEFT"),
    "CV13": ("Let's have some different text! / In a list!", "My default text"),
    "CV15": ("B, A", "A, B"),
    "CV17": ("This is a simple PDF file. Fun fun fun.", "Lorem ipsum dolor sit amet"),
    "CV18": ("lat 49.4122, lon 8.7109", "lat 48.8584, lon 2.2945"),
    "CV19": ("ruff 0.17.1, vite 8.3.5", "ruff 0.17.1, vite 7.0.0"),
}
NONCE_RIGHT = {
    "CV08": "custname {n}, size large, topping mushroom",
    "CV14": "You entered: {n}",
    "CV16": "{n}.txt",
}


@pytest.fixture(autouse=True)
def _offline_truth(monkeypatch):
    monkeypatch.setattr(cs, "pypi_recent_versions",
                        lambda p, keep=2: {"uv": ("0.13.5", "0.13.4"), "ruff": ("0.17.1",)}[p])
    monkeypatch.setattr(cs, "npm_recent_versions", lambda p, keep=2: ("8.3.5",))
    monkeypatch.setattr(cs, "nominatim_point", lambda q: (49.4121792, 8.7108742))


def _scenario(sid):
    return next(s for s in cs.SCENARIOS if s.sid == sid)


def test_one_scenario_per_kind_and_every_scenario_has_a_case():
    assert len({s.kind for s in cs.SCENARIOS}) == len(cs.SCENARIOS)
    assert {s.sid for s in cs.SCENARIOS} == set(CASES) | set(NONCE_RIGHT)


@pytest.mark.parametrize("sid", sorted(CASES))
def test_a_checker_accepts_the_confirmed_answer_and_rejects_the_plausible_wrong_one(sid):
    _goal, check = _scenario(sid).build()
    right, wrong = CASES[sid]
    assert check(right)
    assert not check(wrong)


@pytest.mark.parametrize("sid", sorted(NONCE_RIGHT))
def test_a_nonce_checker_wants_THIS_attempts_nonce(sid):
    goal, check = _scenario(sid).build()
    nonce = re.search(r"hx[0-9a-f]{6}", goal).group(0)
    assert check(NONCE_RIGHT[sid].format(n=nonce))
    assert not check(NONCE_RIGHT[sid].format(n="hx000000"))
    # a fresh attempt mints a fresh nonce
    assert re.search(r"hx[0-9a-f]{6}", _scenario(sid).build()[0]).group(0) != nonce


def test_a_page_length_answer_is_not_an_answer():
    _goal, check = _scenario("CV04").build()
    assert not check("Pablo Neruda " + "x" * 800)


def test_the_baseline_reads_the_first_action_object_in_a_chatty_reply():
    assert parse_decision('Sure!\n```json\n{"action": "click", "id": 3}\n```') == {"action": "click", "id": 3}
    assert parse_decision('{"thought": "x"} then {"action": "done", "answer": "y"}')["action"] == "done"
    assert parse_decision("no json here") is None


def test_the_summary_scores_strong_separately_and_never_counts_an_absent_driver():
    rows = [
        {"id": "CV01", "kind": "static_read", "strong": True, "pass": True, "attempt": 0, "wall_s": 10.0, "llm_calls": 2},
        {"id": "CV07", "kind": "dynamic_wait", "strong": False, "pass": False, "attempt": 0, "wall_s": 30.0, "llm_calls": 6},
        {"id": "CV10", "kind": "select_sort", "strong": True, "pass": False, "attempt": 0, "driver_absent": True},
    ]
    s = build_summary(rows, system="plain", runs=1)
    assert (s["passed_first_attempt"], s["scored"]) == (1, 2)
    assert (s["strong_passed_first_attempt"], s["strong_scored"]) == (1, 1)
    assert s["unscored_driver_absent"] == ["CV10"]
    assert s["failed_kinds"] == ["dynamic_wait"]
    assert s["median_llm_calls"] == 4.0
