"""``hydra run "<goal>" [url]`` -- the goal is the first thing a user types.

The command used to be ``hydra run <url> --goal "<goal>"``: the URL first and
the goal behind a flag, which is backwards for the thing a person actually
has in mind (the goal) and optional (the URL -- a goal-only run discovers its
own destination). Both spellings are accepted; the flag form is unchanged so
every existing script and test keeps working byte-for-byte.
"""
from __future__ import annotations

import pytest

from hydra_aci.cli.parser import build_parser


def _parse(argv):
    args, _ = build_parser().parse_known_args(argv)
    return args


def test_goal_then_url_positional():
    args = _parse(["run", "what does this page say", "https://example.com"])
    assert args.goal == "what does this page say"
    assert args.target == "https://example.com"


def test_goal_only_positional():
    args = _parse(["run", "find a widget"])
    assert args.goal == "find a widget"
    assert args.target is None


def test_flag_form_is_unchanged_whatever_the_order():
    args = _parse(["run", "https://shop.example", "--goal", "list products"])
    assert args.goal == "list products"
    assert args.target == "https://shop.example"
    args = _parse(["run", "--goal", "list products", "https://shop.example"])
    assert args.goal == "list products"
    assert args.target == "https://shop.example"


def test_flag_form_goal_only_is_unchanged():
    args = _parse(["run", "--goal", "find a widget"])
    assert args.goal == "find a widget"
    assert args.target is None


def test_no_goal_at_all_is_a_usage_error_not_a_traceback(capsys):
    from hydra_aci.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["run"])
    assert exc.value.code == 2
    assert "goal" in capsys.readouterr().err.lower()


def test_three_positionals_is_a_usage_error(capsys):
    from hydra_aci.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["run", "a goal", "https://a.example", "https://b.example"])
    assert exc.value.code == 2
