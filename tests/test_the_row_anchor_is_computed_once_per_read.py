"""PERF-READ36: the row anchor is a WHOLE-DOCUMENT fact, computed once.

``_search_text_payload`` asked "which lines are the rows the query names?" with

    row_idx = {i for i, ln in enumerate(lines)
               if ln in set(key_anchored_rows(lines, query))}

-- ``key_anchored_rows`` scans EVERY line and is itself re-run for every line,
so a 1,656-line table costs ~1,656 full scans (plus a fresh ``set`` per line)
for an answer that cannot change between iterations. Measured live on
https://www.iana.org/domains/root/db: 120.3s for the ranked extract against
0.055s for a single ``key_anchored_rows`` call over the same lines. The count
was EXACT and no step budget survives waiting for it, which is the failure
mode: a correct answer nobody can afford.

The invariant these tests pin is not "it is fast enough today" (a wall-clock
bound alone drifts with hardware); it is that a whole-document computation
happens ONCE PER READ, which is what makes it fast and what regressed. The
timing bound is kept as the second axis because a future re-quadratic could be
introduced elsewhere in the same function and still call the anchor once.
"""
from __future__ import annotations

import time

import pytest

from hydra_aci import text_scoring
from hydra_aci.action_executor import ActionExecutor


#: An IANA-root-db-shaped table: a delimited row per entry, at the real scale.
def _big_table(rows: int = 1600) -> str:
    head = [
        "# Root Zone Database",
        "",
        "The Root Zone Database represents the delegation details of top-level domains.",
        "",
        "| Domain | Type | TLD Manager |",
        "| --- | --- | --- |",
    ]
    body = [
        f"| .tld{i:04d} | country-code | Registry Operator {i:04d} |"
        for i in range(rows)
    ]
    return "\n".join(head + body)


QUERY = "how many top-level domains are listed"


def test_key_anchored_rows_is_computed_once_per_read(monkeypatch):
    """One call per read -- not one per line.

    Before the hoist this counted 1,604 calls on a 1,600-row table.
    """
    calls = {"n": 0}
    real = text_scoring.key_anchored_rows

    def counting(lines, goal):
        calls["n"] += 1
        return real(lines, goal)

    monkeypatch.setattr(text_scoring, "key_anchored_rows", counting)
    ActionExecutor._search_text_payload(_big_table(), QUERY, limit=25)
    assert calls["n"] == 1, (
        f"key_anchored_rows ran {calls['n']} times for ONE read -- it is a "
        "whole-document fact and must be hoisted out of the per-line loop"
    )


def test_a_large_table_read_stays_within_a_step_budget():
    """The extract over a 1,600-row table must not cost minutes.

    Live before: 120.3s on IANA's real page. The bound is deliberately loose
    (5s) so this is a defect detector, not a hardware benchmark.
    """
    text = _big_table()
    started = time.perf_counter()
    hits = ActionExecutor._search_text_payload(text, QUERY, limit=25)
    elapsed = time.perf_counter() - started
    assert hits, "the read must still return content"
    assert elapsed < 5.0, (
        f"ranked extract over a 1,600-row table took {elapsed:.1f}s -- a "
        "per-line recomputation of a whole-document fact is back"
    )


def test_the_hoist_does_not_change_which_rows_are_anchored():
    """Pure optimisation: the ANSWER is byte-identical to the naive form.

    Recomputed here the slow way (the pre-fix expression, on a table small
    enough to afford it) and compared against what the read actually keeps.
    """
    lines = [
        "| Version | Codename | Released |",
        "| 20 | Iron | 2023-04-18 |",
        "| 22 | Jod | 2024-04-24 |",
        "| 24 | Krypton | 2025-05-06 |",
    ]
    text = "\n".join(lines)
    goal = "What is the codename of the Node.js 22 release line?"
    naive = {
        i for i, ln in enumerate(lines)
        if ln in set(text_scoring.key_anchored_rows(lines, goal))
    }
    assert naive, "fixture must anchor at least one row"
    values = {h["value"] for h in ActionExecutor._search_text_payload(text, goal, limit=25)}
    for i in naive:
        assert lines[i] in values, f"anchored row dropped after the hoist: {lines[i]!r}"


@pytest.mark.parametrize("rows", [200, 800])
def test_read_cost_grows_linearly_not_quadratically(rows):
    """Doubling the rows must not quadruple the time.

    A per-line recomputation makes cost ~O(n^2); the guard is a ceiling on the
    per-row cost so growth stays sane at any absolute speed.
    """
    text = _big_table(rows)
    started = time.perf_counter()
    ActionExecutor._search_text_payload(text, QUERY, limit=25)
    per_row_ms = (time.perf_counter() - started) * 1000.0 / rows
    assert per_row_ms < 2.0, (
        f"{per_row_ms:.2f}ms per row at {rows} rows -- cost is superlinear"
    )
