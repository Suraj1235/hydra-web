"""A fan-out sub-run reads ITS destination, not the ones given to its siblings.

MEASURED live on the three-project version goal, instrumenting each sub-run of
the fan-out separately:

    === SUB-RUN https://nodejs.org/en/blog/release
        tools:  ['direct_fetch_data', 'direct_fetch_data', 'read_web_page', ...]
        answer: "The latest stable version of Python is Python 3.14.6, from
                 www.python.org.
                 The latest stable version of Node.js is Node.js 24.19.0 (LTS),
                 from nodejs.org."

The sub-run mounted at nodejs.org answered about PYTHON, because it went and
read python.org itself. So did the others. Three sub-runs, each re-reading the
other two's destinations: the work is done up to three times, the step budget
that was meant to buy depth on ONE source is spent going wide again, and the
isolation the fan-out exists to provide is not there at all.

The cause is the pre-loop sweep -- the SEQUENTIAL multi-source read that fanning
out was built to replace. It fires whenever the goal is multi-source, and every
sub-run of a fan-out shares the goal string, so every sub-run also sweeps. It
was handed `extra_sources=alternate_urls`, which on the fan-out path are exactly
the sibling destinations.

Two mechanisms for one job, which is the failure this codebase has paid for
repeatedly: each was individually reasonable and together they fought.

The sweep is NARROWED, not deleted -- and the first attempt at this deleted it,
which two tests in test_goal_loop.py correctly stopped. It did two jobs, not one:

  * reading the RESOLVED destinations -- the fan-out's job, and the defect above;
  * reading a source the GOAL NAMES IN ITS OWN WORDS ("Wikipedia's Python
    (programming language) article"), which resolves to a canonical url that
    discovery need never have surfaced, for a driver that reads source #1 and
    never says done so the reactive gate never fires. That is the C6
    non-determinism, and the fan-out does not cover it.

So the pre-loop read survives on goal-named urls only. A url the user typed
cannot belong to a sibling: the goal names it for whoever is running.
"""
from __future__ import annotations

import inspect

from hydra_aci.runtime import orchestrator as orch


def test_the_pre_loop_read_takes_only_goal_named_sources():
    """`_next_unread_source` is the pre-loop read's ONLY source of urls, and it
    now returns exactly what the goal names -- nothing from the resolver."""
    assert orch._next_unread_source("compare fares across booking platforms", []) is None
    named = orch._next_unread_source("read https://named.example/p and summarise", [])
    assert named == "https://named.example/p"


def test_a_goal_named_source_is_still_read_up_front():
    """The C6 capability the first attempt at this change deleted: a source named
    in PROSE resolves to its canonical url and is read before the loop."""
    goal = "Cross-reference python.org's version and Wikipedia's Alan Turing article"
    assert orch._first_unread_goal_url(goal, []) == (
        "https://en.wikipedia.org/wiki/Alan_Turing"
    )


def test_a_fan_out_sub_run_is_given_no_alternates_at_all():
    """CORRECTED. This first asserted `_agent_loop` no longer ACCEPTS
    `extra_sources` -- removing it entirely. Measured afterwards, that was the
    wrong cut: the fan-out already passes `alternate_urls=[]` to every sub-run,
    so the parameter was never the route by which a sub-run reached a sibling.
    Removing it only stripped the SINGLE-destination path of the recovery runway
    the resolver's other destinations provide, since the fan-out fires solely for
    a multi-source goal.

    So isolation is pinned where it actually lives: at the call, by construction.
    A sub-run is handed no alternates, and therefore cannot sweep one."""
    src = inspect.getsource(orch.HydraOrchestrator._fan_out)
    assert "alternate_urls=[]" in src, (
        "a fan-out sub-run is being handed alternates -- it can reach a sibling"
    )


def test_the_reactive_done_boundary_helpers_survive():
    """Removing the sweep must not take the gate that catches a driver finishing
    with a goal-NAMED source unread -- a different mechanism for a different
    moment."""
    assert callable(orch._first_unread_goal_url)
    assert callable(orch._next_unread_source)


def test_the_reactive_gate_still_calls_them():
    src = inspect.getsource(orch.HydraOrchestrator._agent_loop)
    assert "_next_unread_source(" in src or "_first_unread_goal_url(" in src, (
        "the done-boundary gate lost its unread-source check along with the sweep"
    )


def test_the_pre_loop_read_is_gated_on_the_goal_not_on_having_alternates():
    """The OTHER half of the A4 correction, and the one that actually cost a
    live axis. My rewrite dropped the goal condition and made the pre-loop read
    fire on every run, so a single-source goal spent its budget sweeping before
    the driver got a turn. Whether to read several sources up front is a property
    of the GOAL, never of how many alternates the resolver happens to hold."""
    src = inspect.getsource(orch.HydraOrchestrator._agent_loop)
    gate = src.split("while executed_tool_steps < max_steps", 1)[0]
    assert "_goal_is_multisource(goal)" in gate, (
        "the pre-loop read fires regardless of the goal, spending every run's budget"
    )


def test_the_sweep_cap_helper_is_gone_too():
    """`_multisource_read_cap` chose between a 3-source and a 6-source sweep of
    the RESOLVED destinations. With those gone there is one quantity left -- how
    many goal-named urls to read -- and one constant says it. Leaving the chooser
    behind is how a retired mechanism grows a second life."""
    assert not hasattr(orch, "_multisource_read_cap"), (
        "the sweep's budget helper outlived the sweep"
    )
    assert orch._NAMED_SOURCE_READ_CAP >= 1
