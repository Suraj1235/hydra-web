"""Two documented traps were prose rules with nothing enforcing them in the artifact.

  * A driver mismatch alone once fabricated ~11 phantom regressions (keyless
    claude-code 14/29 vs a Gemini-key 23/29 at the same HEAD). The rule was
    "check `kimi_est_usd`" -- a human inference from a cost field.
  * Archive warmth flipped C2 and made a new guard axis PASS on provably unfixed
    code. The rule was "pin HYDRA_ARCHIVE_DB always" -- and nothing in a
    results row said whether the run that produced it was cold.

Both are now STAMPED into every results.jsonl row (`driver`, `archive`) and
summarised as comparability stamps (`driver`, `archive_state`) that
`compare_summaries` refuses across, exactly as it already refuses a raw-web vs
curated comparison.

A missing `driver` on an old summary is unknowable and refused, like `raw_web`.
A missing `archive_state` is knowably `cold`: the board has created a fresh
per-class temp archive since it landed in the repo (fb80fe4, 2026-07-25), so no
recorded board was ever warm. Refusing on it would break every historical
comparison for no truth gained -- the same reasoning `runs` already uses.
"""
from __future__ import annotations

import argparse

import pytest

import benchmarks.realsite_board as board
from benchmarks.realsite_board import (
    _COMPARABILITY_STAMPS,
    IncomparableBoards,
    TaskSpec,
    archive_stamp,
    build_summary,
    compare_summaries,
    driver_stamp,
    mk_result,
)

_ENV = ("HYDRA_LLM_PROVIDER", "HYDRA_CLAUDE_MODEL", "HYDRA_GEMINI_MODEL", "HYDRA_LLM_BASE_URL",
        "HYDRA_OPENAI_MODEL", "HYDRA_LLM_MODEL", "GEMINI_API_KEY", "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY")


@pytest.fixture
def clean_env(monkeypatch):
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(board.llm_policy, "_LAST_MODEL_USED", None, raising=False)
    return monkeypatch


def _args(**over):
    ns = argparse.Namespace(curated=False, max_wall=0.0, runs=1)
    for k, v in over.items():
        setattr(ns, k, v)
    return ns


def _spec(n="C1"):
    return TaskSpec(n, "api", "https://example.com", "goal", max_steps=1, verifier=None, timeout_s=1)


# ---------------------------------------------------------------------------
# the driver stamp
# ---------------------------------------------------------------------------


def test_the_driver_stamp_names_the_provider_and_the_configured_model(clean_env) -> None:
    clean_env.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    clean_env.setenv("HYDRA_CLAUDE_MODEL", "claude-fable-5-1")
    assert driver_stamp() == {"provider": "claude-code", "model": "claude-fable-5-1"}


def test_the_driver_stamp_reports_the_model_that_actually_ran_when_none_is_pinned(clean_env) -> None:
    """A run stamps the model the last LLM call reported, not a copied default."""
    clean_env.setenv("GEMINI_API_KEY", "k")
    clean_env.setattr(board.llm_policy, "_LAST_MODEL_USED", "gemini-2.5-flash")
    assert driver_stamp() == {"provider": "gemini", "model": "gemini-2.5-flash"}


def test_the_driver_stamp_before_any_call_says_so_rather_than_guessing(clean_env) -> None:
    clean_env.setenv("GEMINI_API_KEY", "k")
    assert driver_stamp() == {"provider": "gemini", "model": "default"}


def test_no_driver_is_stamped_as_none_not_invented(clean_env) -> None:
    assert driver_stamp() == {"provider": None, "model": None}


# ---------------------------------------------------------------------------
# the archive stamp
# ---------------------------------------------------------------------------


def test_the_archive_stamp_records_the_path_and_whether_it_pre_existed(tmp_path) -> None:
    cold = tmp_path / "fresh" / "archive.db"
    assert archive_stamp(cold) == {"path": str(cold), "pre_existed": False}
    warm = tmp_path / "archive.db"
    warm.write_bytes(b"x")
    assert archive_stamp(warm) == {"path": str(warm), "pre_existed": True}


# ---------------------------------------------------------------------------
# every row carries both
# ---------------------------------------------------------------------------


def test_every_result_row_carries_the_driver_stamp(clean_env) -> None:
    clean_env.setenv("HYDRA_LLM_PROVIDER", "claude-code")
    clean_env.setenv("HYDRA_CLAUDE_MODEL", "m")
    row = mk_result(_spec(), verified="blocked", correct=False, evidence="x")
    assert row["driver"] == {"provider": "claude-code", "model": "m"}
    # a row that never opened an archive says so; run_one/run_c22/run_c26 fill it
    assert "archive" in row and row["archive"] is None


# ---------------------------------------------------------------------------
# the summary stamps, and the refusal
# ---------------------------------------------------------------------------


def _row(n, driver, pre_existed):
    return {"n": n, "pass_kind": "answered", "correct": True,
            "driver": driver, "archive": {"path": f"/tmp/{n}/archive.db", "pre_existed": pre_existed},
            "prompt_tokens": 1, "completion_tokens": 1}


CC = {"provider": "claude-code", "model": "claude-fable-5-1"}
GM = {"provider": "gemini", "model": "gemini-2.5-flash"}


def test_the_summary_stamps_the_one_driver_the_board_ran_with() -> None:
    s = build_summary([_row("C1", CC, False), _row("C2", CC, False)], _args())
    assert s["driver"] == "claude-code:claude-fable-5-1"
    assert s["archive_state"] == "cold"


def test_a_board_that_changed_driver_midway_is_stamped_mixed() -> None:
    s = build_summary([_row("C1", CC, False), _row("C2", GM, False)], _args())
    assert s["driver"].startswith("mixed:")
    assert "claude-code:claude-fable-5-1" in s["driver"] and "gemini:gemini-2.5-flash" in s["driver"]


def test_a_row_stamped_before_any_llm_call_does_not_make_the_board_mixed() -> None:
    """A blocked class is stamped `model: default` because no call has run yet;
    that is not a second driver."""
    rows = [_row("C1", {"provider": "gemini", "model": "default"}, False), _row("C2", GM, False)]
    assert build_summary(rows, _args())["driver"] == "gemini:gemini-2.5-flash"


def test_archive_state_is_warm_only_when_every_run_reused_an_archive() -> None:
    assert build_summary([_row("C1", CC, True), _row("C2", CC, True)], _args())["archive_state"] == "warm"
    assert build_summary([_row("C1", CC, True), _row("C2", CC, False)], _args())["archive_state"] == "mixed"


def test_both_are_comparability_stamps() -> None:
    assert "driver" in _COMPARABILITY_STAMPS
    assert "archive_state" in _COMPARABILITY_STAMPS


def _summary(**over):
    base = {"raw_web": True, "max_wall_applied": 0, "runs": 1,
            "driver": "claude-code:claude-fable-5-1", "archive_state": "cold", "genuine_pass": 22}
    base.update(over)
    return base


def test_compare_refuses_across_drivers() -> None:
    with pytest.raises(IncomparableBoards) as exc:
        compare_summaries(_summary(), _summary(driver="gemini:gemini-2.5-flash"))
    assert "driver" in str(exc.value)


def test_compare_refuses_across_archive_warmth() -> None:
    with pytest.raises(IncomparableBoards) as exc:
        compare_summaries(_summary(), _summary(archive_state="warm"))
    assert "archive_state" in str(exc.value)


def test_a_summary_with_no_driver_stamp_is_refused() -> None:
    """Unknowable, like a pre-inversion `raw_web`: the ~11 phantom regressions
    came from exactly this -- two files nobody could tell apart by driver."""
    old = _summary()
    del old["driver"]
    with pytest.raises(IncomparableBoards):
        compare_summaries(old, _summary())


def test_a_summary_with_no_archive_state_means_cold() -> None:
    """Knowable: the board has used a fresh per-class temp archive since fb80fe4."""
    old = _summary()
    del old["archive_state"]
    assert compare_summaries(old, _summary()) is not None
    with pytest.raises(IncomparableBoards):
        compare_summaries(old, _summary(archive_state="warm"))


def test_two_boards_with_matching_stamps_still_compare() -> None:
    delta = compare_summaries(_summary(genuine_pass=19), _summary(genuine_pass=22))
    assert delta["genuine_pass"] == (19, 22, 3)
