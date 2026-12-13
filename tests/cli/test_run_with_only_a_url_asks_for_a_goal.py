"""`hydra run <url>` with no goal is a usage error, not a run whose goal is a URL.

The goal-first form made the first positional the goal. A user who types the
older shape without --goal -- `hydra run https://example.com` -- therefore got a
run whose GOAL was "https://example.com" and whose target was None (found by the
branch's adversarial verifier: main exited 2 with "required: --goal"; the branch
ran). A URL is where to go, not what to do. When the only positional is a URL and
no --goal was given, it is the target, the goal is missing, and `require_run_goal`
says so with the usage line -- exit 2, as on main.
"""
from __future__ import annotations

import pytest

from hydra_aci.cli.parser import build_parser, require_run_goal


def _parse(argv: list[str]):
    parser = build_parser()
    ns = parser.parse_args(argv)
    require_run_goal(parser, ns)
    return ns


def test_a_lone_url_is_the_target_and_the_goal_is_required():
    with pytest.raises(SystemExit) as exc:
        _parse(["run", "https://example.com"])
    assert exc.value.code == 2


def test_a_lone_url_with_goal_flag_still_works():
    ns = _parse(["run", "https://example.com", "--goal", "what does this page sell?"])
    assert ns.goal == "what does this page sell?"
    assert ns.target == "https://example.com"


def test_goal_first_then_url_is_unchanged():
    ns = _parse(["run", "cheapest laptop", "https://shop.example"])
    assert ns.goal == "cheapest laptop"
    assert ns.target == "https://shop.example"


def test_a_goal_that_merely_mentions_a_url_is_still_a_goal():
    ns = _parse(["run", "summarize https://example.com in one line"])
    assert ns.goal == "summarize https://example.com in one line"
    assert ns.target is None


def test_a_bare_host_without_scheme_is_still_a_goal():
    # "example.com" could be a goal word; only an explicit scheme marks a URL.
    ns = _parse(["run", "example.com"])
    assert ns.goal == "example.com"
