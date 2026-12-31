"""The last line ``hydra run`` prints: counts read as English, and there are no empty brackets."""

from __future__ import annotations

from hydra_aci.cli.core_run import _human


def _last_line(requests: int, seconds: dict[str, float]) -> str:
    report = {"status": "verified", "answer": None, "causes": [], "pauses": [], "requests": requests,
              "seconds": seconds, "cost": {"model_calls": 1, "input_tokens": 10, "output_tokens": 2}}
    return _human(report).splitlines()[-1]


def test_a_run_with_no_timed_phases_has_no_empty_brackets() -> None:
    assert _last_line(1, {"total": 4.1}) == "1 model call, 10+2 tokens, 1 request, 4.1 s"


def test_timed_phases_are_listed() -> None:
    assert _last_line(3, {"total": 4.1, "plan": 1.5}) == "1 model call, 10+2 tokens, 3 requests, 4.1 s (plan 1.5)"
