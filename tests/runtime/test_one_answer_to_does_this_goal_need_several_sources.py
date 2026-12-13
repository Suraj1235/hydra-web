"""Three predicates answered "does this goal need several sources?" differently.

LIVE (2026-08-03), capability axis R01:

    goal   "what are the latest stable versions of Python, Node.js and Go right
            now? Get each one from that project's own website and tell me which
            site you read each from."
    result status="budget_exhausted", steps=2 -- ONE source read, two UNKNOWNs

Measured on that exact goal:

    parse_goal(goal).wants_multi_destination   True     <- the resolver knows
    _goal_is_multisource(goal)                 False    <- the sweep asks this
    _COMPARE_GOAL_RE.search(goal)              False    <- ...and this

The resolver had already worked out that the goal needs several destinations,
and the pre-loop multi-source sweep -- which exists precisely to read them --
consulted two different vocabularies, neither of which agreed. So the sweep never
fired, one source was read, and two of the three facts came back UNKNOWN.

This is the fragmentation the generality audit flagged: `_MULTI_DEST_TERMS`,
`_MULTISOURCE_MARKERS` and `_COMPARE_GOAL_RE` are three keyword lists for one
question, and widening any one of them leaves the other consumers blind to the
phrasings it just learned.

The general capability: a goal that names several things to look up, or several
places to look, needs several sources -- and every part of the loop that acts on
that fact must agree about it. `wants_multi_destination` is already computed for
every run, so it becomes the shared answer rather than a fourth opinion.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.runtime.target_resolver import parse_goal

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


MULTI_GOALS = [
    # the live R01 goal
    "what are the latest stable versions of Python, Node.js and Go right now? "
    "Get each one from that project's own website and tell me which site you "
    "read each from.",
    # phrasings the audit showed each list misses
    "check at least three different sites and tell me which has it in stock",
    "research the leading rust web frameworks across several sites",
    "find sources for this claim and tell me where each one came from",
]

SINGLE_GOALS = [
    "what is the current time in Tokyo",
    "read the pricing page and tell me the monthly cost",
    "what does HTTP status 418 mean",
]


@pytest.mark.parametrize("goal", MULTI_GOALS)
def test_every_consumer_agrees_a_multi_source_goal_needs_several_sources(goal):
    assert parse_goal(goal).wants_multi_destination is True, "anchor"
    assert orch._goal_is_multisource(goal) is True, (
        "the resolver resolved several destinations for this goal, but the "
        "pre-loop sweep's own predicate says it is single-source -- so the "
        "sources are resolved and never read"
    )


@pytest.mark.parametrize("goal", SINGLE_GOALS)
def test_a_single_source_goal_is_not_dragged_in(goal):
    """The consolidation must not spend a single-source goal's budget."""
    assert orch._goal_is_multisource(goal) is False


def test_the_established_markers_still_work_on_their_own():
    """Consolidating must not drop what the original vocabulary caught."""
    for goal in (
        "cross-reference the two sources and report both facts",
        "compare the fares and tell me the lowest",
        "cite where each fact came from",
    ):
        assert orch._goal_is_multisource(goal) is True, goal


def test_it_does_not_import_target_resolver_at_module_scope():
    """orchestrator imports target_resolver lazily -- a cycle would break both."""
    import ast
    import pathlib

    src = pathlib.Path(orch.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in tree.body:  # module-scope statements only
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            name = getattr(node, "module", "") or ""
            names = " ".join(a.name for a in node.names)
            assert "target_resolver" not in f"{name} {names}", (
                "target_resolver must stay a lazy import inside functions"
            )
