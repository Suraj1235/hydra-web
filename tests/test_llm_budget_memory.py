"""Remember that a model needs the big budget, instead of re-discovering it every turn.

After f514141 a heavy Kimi turn costs TWO round trips instead of three: the configured
budget, then the ceiling. The first of those is still wasted on every heavy turn -- the
model's reasoning does not fit 2048 and never will, yet each turn pays a full send of a
12KB prompt to find that out again.

The initial budget cannot simply be raised: the code records that doing so regressed
C21 (Wolfram) live -- pass @2048, fail @4096 -- because the model over-produces with
more room. So the budget is LEARNED per model, within the process, and only after
REPEATED truncation:

  * the first call of a fresh process is always the configured budget (C21 unaffected);
  * a model that truncates ONCE changes nothing -- one truncation is a hard turn, not a
    property of the model, and this is exactly the C21 shape;
  * after the truncation threshold is crossed, that model starts at the ceiling, so
    every later heavy turn costs ONE round trip instead of two;
  * the memory is keyed per model, so one model's behaviour never changes another's.

Measured baseline for the win this targets: 12,579-char prompt, 86.7s at three round
trips, 41.5s at two.
"""
from __future__ import annotations

import json

import pytest

from hydra_aci import llm_policy


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._p


def _truncated(model="Kimi-K2.7-Code"):
    return {"model": model, "usage": {},
            "choices": [{"message": {"content": ""}, "finish_reason": "length"}]}


def _answered(model="Kimi-K2.7-Code"):
    return {"model": model, "usage": {},
            "choices": [{"message": {"content": json.dumps({"tool": "read_page", "args": {}})},
                         "finish_reason": "stop"}]}


@pytest.fixture(autouse=True)
def _clean_memory():
    llm_policy.reset_budget_memory()
    yield
    llm_policy.reset_budget_memory()


def _run(monkeypatch, model="Kimi-K2.7-Code", truncate_until_ceiling=True):
    """One _call_openai, returning the max_tokens of each HTTP call it made."""
    seen: list = []

    def fake_post(url, json=None, headers=None, timeout=None):
        budget = (json or {}).get("max_tokens")
        seen.append(budget)
        if truncate_until_ceiling and budget < 8192:
            return _Resp(_truncated(model))
        return _Resp(_answered(model))

    import httpx

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("HYDRA_LLM_BASE_URL", "https://example.test/v1/chat/completions")
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS", "2048")
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS_CEILING", "8192")
    monkeypatch.setenv("HYDRA_OPENAI_MODEL", model)
    llm_policy._call_openai("k", "prompt")
    return seen


def test_first_call_of_a_fresh_process_uses_the_configured_budget(monkeypatch):
    assert _run(monkeypatch)[0] == 2048


def test_one_truncation_does_not_change_the_next_turn(monkeypatch):
    """The C21 protection. A single hard turn must not permanently raise the budget."""
    first = _run(monkeypatch)
    assert first == [2048, 8192]              # exactly one truncation observed so far
    assert _run(monkeypatch)[0] == 2048, (
        "one truncation raised the initial budget -- that is the exact change that "
        "regressed C21 live (pass @2048, fail @4096)"
    )


def test_after_repeated_truncation_the_model_starts_at_the_ceiling(monkeypatch):
    """Two heavy turns are enough to establish it: the wasted first send stops."""
    _run(monkeypatch)   # truncation 1
    _run(monkeypatch)   # truncation 2 -> memory established
    third = _run(monkeypatch)
    assert third == [8192], f"still paying the wasted first send: {third}"


def test_memory_is_per_model(monkeypatch):
    _run(monkeypatch, model="Kimi-K2.7-Code")
    _run(monkeypatch, model="Kimi-K2.7-Code")
    other = _run(monkeypatch, model="some-other-model")
    assert other[0] == 2048, "one model's memory leaked into another's budget"


def test_a_terse_model_never_escalates_or_learns(monkeypatch):
    seen = _run(monkeypatch, truncate_until_ceiling=False)
    assert seen == [2048], f"a turn that answered first time made extra calls: {seen}"
    again = _run(monkeypatch, truncate_until_ceiling=False)
    assert again == [2048], "a non-truncating model had its budget raised"
