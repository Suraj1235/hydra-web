"""The `hydra run` panel model: run state in, pane text and bar fractions out.

Pure functions, tested with synthetic events in the exact shape the agent loop
emits to `add_run_observer` and the exact result shape `sdk.run` returns. No
terminal, no rich, no browser, no LLM. The rendering shell is thin and untested
here on purpose: everything a person reads is decided in this model.

THE HONESTY RULE the panel is held to: it never shows a success the runtime did
not report. Until the result arrives the terminal pane says the run is still
going; when it arrives, `status`, `stop_reason` and `run_status` appear verbatim
-- including when they disagree with each other, which has happened live.
"""
from __future__ import annotations

from hydra_aci.cli.tui import (
    RunView,
    bar_fraction,
    format_bar,
    rung_of_entry,
)

GOAL = "what is the price of the blue widget"
URL = "https://shop.example/widgets/blue"


def _event(phase="turn", **over):
    base = {
        "event": "agent_loop_turn",
        "phase": phase,
        "session_id": "s1",
        "goal": GOAL,
        "steps": 0,
        "max_steps": 10,
        "corrective_turns": 0,
        "max_corrective_turns": 8,
        "wall_remaining_s": None,
        "browser_launched": False,
        "trace": [],
        "last_result": None,
    }
    base.update(over)
    return base


class _Clock:
    """A clock the test moves by hand, so call counts cannot skew it."""

    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


# --- bars -------------------------------------------------------------------

def test_bar_fraction_is_used_over_total_clamped_to_unit():
    assert bar_fraction(0, 10) == 0.0
    assert bar_fraction(5, 10) == 0.5
    assert bar_fraction(12, 10) == 1.0
    assert bar_fraction(3, 0) is None
    assert bar_fraction(3, None) is None


def test_format_bar_has_fixed_width_and_marks_unbounded():
    assert format_bar(0.5, width=10) == "[#####.....]"
    assert format_bar(1.0, width=4) == "[####]"
    assert format_bar(0.0, width=4) == "[....]"
    assert format_bar(None, width=4) == "[ -- ]"


# --- rung -------------------------------------------------------------------

def test_rung_is_read_from_the_ladders_provenance_wherever_it_sits():
    assert rung_of_entry({"provenance": {"method": "static"}}) == "static"
    assert rung_of_entry({"output": {"provenance": {"method": "cache"}}}) == "cache"
    assert rung_of_entry({"result": {"provenance": {"method": "reader_proxy"}}}) == "reader_proxy"
    assert rung_of_entry({"output": {"content": "no provenance here"}}) is None
    assert rung_of_entry(None) is None


# --- panes ------------------------------------------------------------------

def test_before_any_event_the_panel_is_honest_about_knowing_nothing():
    view = RunView(GOAL, URL, max_steps=10)
    panes = view.panes()
    assert GOAL in panes["goal"]
    assert URL in panes["goal"]
    assert "mounting" in panes["goal"]
    assert "not yet" in panes["rung"]
    assert "no step" in panes["step"]
    assert "running" in panes["answer"]
    for word in ("success", "verified", "completed"):
        assert word not in panes["answer"].lower()


def test_a_turn_event_fills_steps_budgets_and_rung():
    clock = _Clock(100.0)
    view = RunView(GOAL, URL, max_steps=10, clock=clock)
    clock.now = 107.5
    trace = [
        {"tool": "read_web_page", "status": "completed", "action": "web_read", "args": {"url": URL}},
    ]
    last = {"tool": "read_web_page", "status": "completed", "args": {"url": URL},
            "output": {"content": "Blue widget $49", "url": URL,
                       "provenance": {"method": "static", "source_url": URL}}}
    view.apply_event(_event(steps=1, corrective_turns=2, trace=trace, last_result=last))

    panes = view.panes()
    assert "turn" in panes["goal"]
    assert "static" in panes["rung"]
    assert "browser_launched: False" in panes["rung"]
    assert "read_web_page" in panes["step"]
    assert "completed" in panes["step"]
    assert URL in panes["step"]

    budgets = {b.label: b for b in view.budgets()}
    assert budgets["steps"].used == 1 and budgets["steps"].total == 10
    assert budgets["corrective turns"].used == 2 and budgets["corrective turns"].total == 8
    assert budgets["wall"].total is None          # no wall budget was set
    assert budgets["wall"].used == 7.5            # elapsed since the view began
    assert "1/10" in panes["budgets"]
    assert "2/8" in panes["budgets"]
    assert "unbounded" in panes["budgets"]


def test_a_wall_budget_is_derived_from_what_the_loop_reports():
    clock = _Clock(0.0)
    view = RunView(GOAL, URL, max_steps=10, clock=clock)
    clock.now = 10.0
    view.apply_event(_event(wall_remaining_s=50.0))   # at t=10: 50 left -> 60 total
    clock.now = 40.0
    wall = {b.label: b for b in view.budgets()}["wall"]
    assert wall.total == 60.0
    assert wall.used == 40.0
    assert bar_fraction(wall.used, wall.total) == 40.0 / 60.0


def test_the_step_pane_scrolls_the_last_n_steps():
    view = RunView(GOAL, URL, max_steps=10, recent=3)
    trace = [{"tool": f"tool_{i}", "status": "completed"} for i in range(6)]
    view.apply_event(_event(steps=6, trace=trace))
    step = view.panes()["step"]
    assert "tool_5" in step and "tool_3" in step
    assert "tool_2" not in step and "tool_0" not in step


def test_a_browser_mount_is_the_browser_rung_until_a_read_says_otherwise():
    view = RunView(GOAL, URL, max_steps=10)
    view.apply_event(_event(browser_launched=True))
    assert "browser" in view.panes()["rung"]
    assert "browser_launched: True" in view.panes()["rung"]


def test_the_terminal_is_the_results_own_words_verbatim():
    view = RunView(GOAL, URL, max_steps=10)
    view.apply_event(_event(steps=2))
    result = {
        "status": "completed",
        "stop_reason": "policy_reported_done_unverified",
        "run_status": "failed",
        "answer": "The blue widget is $49.",
        "steps": 2,
        "browser_launched": False,
        "trace": [{"tool": "read_web_page", "status": "completed", "args": {"url": URL}}],
        "results": [
            {"tool": "read_web_page", "status": "completed", "success": True,
             "args": {"url": URL},
             "output": {"content": "Blue widget ... $49 ... in stock", "url": URL,
                        "provenance": {"method": "static", "source_url": URL}}},
            {"tool": "done", "status": "completed", "answer": "The blue widget is $49."},
        ],
    }
    view.apply_result(result)
    answer = view.panes()["answer"]
    assert "The blue widget is $49." in answer
    # all three terminal fields, verbatim, even though they disagree
    assert "status: completed" in answer
    assert "stop_reason: policy_reported_done_unverified" in answer
    assert "run_status: failed" in answer
    assert "verified_success" not in answer
    # grounding: which retrieved page backs it
    assert "shop.example" in answer
    assert "ended" in view.panes()["goal"]


def test_an_answer_no_retrieved_page_backs_says_so():
    view = RunView(GOAL, URL, max_steps=10)
    view.apply_result({
        "status": "completed", "stop_reason": "verified_success", "run_status": "verified_success",
        "answer": "$199", "steps": 1, "trace": [], "results": [{"tool": "done", "answer": "$199"}],
    })
    answer = view.panes()["answer"]
    assert "$199" in answer
    assert "no retrieved page" in answer
    # the runtime DID report this one; the panel repeats it, it does not editorialise
    assert "stop_reason: verified_success" in answer


def test_an_empty_answer_is_shown_as_empty_not_invented():
    view = RunView(GOAL, URL, max_steps=10)
    view.apply_result({"status": "failed", "stop_reason": "no_route", "run_status": "failed",
                       "answer": None, "steps": 0, "trace": [], "results": [],
                       "error": {"type": "no_route", "message": "nothing served the page"}})
    answer = view.panes()["answer"]
    assert "(no answer)" in answer
    assert "nothing served the page" in answer
    assert "stop_reason: no_route" in answer


def test_the_end_event_carries_the_terminal_too():
    view = RunView(GOAL, URL, max_steps=10)
    view.apply_event(_event(phase="end", steps=3, status="max_steps_reached",
                            stop_reason="budget_exhausted", run_status="failed"))
    answer = view.panes()["answer"]
    assert "stop_reason: budget_exhausted" in answer
    assert "ended" in view.panes()["goal"]


def test_render_plain_carries_every_pane():
    view = RunView(GOAL, URL, max_steps=10)
    text = view.render_plain()
    for heading in ("GOAL", "SERVING", "STEP", "BUDGETS", "ANSWER"):
        assert heading in text


def test_every_pane_is_ascii_because_windows_consoles_are_cp1252():
    """MEASURED: rich's legacy Windows renderer raised UnicodeEncodeError on a
    right-arrow in the rung pane under cp1252 -- the first thing a Windows user
    would have seen was a traceback. The panel spends no non-ASCII character."""
    view = RunView(GOAL, URL, max_steps=10)
    last = {"tool": "read_web_page", "args": {"url": URL, "query": "x" * 200},
            "output": {"provenance": {"method": "static", "source_url": URL}}}
    view.apply_event(_event(steps=1, trace=[last], last_result=last, wall_remaining_s=12.0))
    view.apply_result({"status": "completed", "stop_reason": "verified_success",
                       "run_status": "verified_success", "answer": "x" * 2000, "steps": 1,
                       "trace": [last], "results": [dict(last, success=True, status="completed")]})
    for name, text in view.panes().items():
        assert text.isascii(), (name, [c for c in text if not c.isascii()])
    assert view.render_plain().isascii()
