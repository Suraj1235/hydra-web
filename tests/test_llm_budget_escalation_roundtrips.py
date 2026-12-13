"""The API driver pathway must not spend three round trips on one decision.

PATHWAY ASYMMETRY, measured live. On a realistic 12,579-char board prompt the
OpenAI-compatible path (Kimi-K2.7-Code via Azure Foundry) walked the doubling ladder
2048 -> 4096 -> 8192, because a reasoning model exhausts each budget on internal
thinking before emitting the JSON action:

    Kimi returned empty content truncated at max_tokens=2048 -- retrying with 4096
    Kimi returned empty content truncated at max_tokens=4096 -- retrying with 8192
    one decision = THREE full sends of a 12KB prompt = 86.7s

The keyless claude-code path answers the same turn in ~8s. That ~10x per-decision cost
is the pathway explanation for every Kimi symptom -- 1-step runs, premature stops, wall
budgets hit, steps recorded as failures -- rather than a per-class defect.

The first call is left EXACTLY as it was, deliberately: the code records that raising
the initial budget regressed C21 (Wolfram) live, `pass @2048 -> fail @4096`, because
the model over-produces with more room. So the initial budget is untouched and only
the ESCALATION changes -- on truncation, jump straight to the ceiling instead of
doubling. Same first call, one retry instead of two.
"""
from __future__ import annotations

import json

import pytest

from hydra_aci import llm_policy


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _truncated():
    return {
        "model": "Kimi-K2.7-Code",
        "usage": {"prompt_tokens": 3000, "completion_tokens": 10},
        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
    }


def _answered():
    return {
        "model": "Kimi-K2.7-Code",
        "usage": {"prompt_tokens": 3000, "completion_tokens": 20},
        "choices": [
            {
                "message": {"content": json.dumps({"tool": "read_page", "args": {}})},
                "finish_reason": "stop",
            }
        ],
    }


@pytest.fixture
def budgets(monkeypatch):
    """Capture the max_tokens of every HTTP call the backend makes."""
    seen: list = []

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.append((json or {}).get("max_tokens"))
        # truncate until the budget reaches the ceiling, then answer
        if (json or {}).get("max_tokens", 0) >= 8192:
            return _FakeResponse(_answered())
        return _FakeResponse(_truncated())

    import httpx

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("HYDRA_LLM_BASE_URL", "https://example.test/v1/chat/completions")
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS", "2048")
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS_CEILING", "8192")
    return seen


def test_first_call_keeps_the_configured_budget(budgets):
    """C21 regressed when the FIRST call got a bigger budget. That must not change."""
    llm_policy._call_openai("k", "prompt")
    assert budgets[0] == 2048, (
        f"the initial budget changed to {budgets[0]} -- C21 passes @2048 and failed "
        "@4096 live, so this must stay exactly as configured"
    )


def test_truncation_escalates_straight_to_the_ceiling(budgets):
    """One retry, not two: doubling cost a third full send of a 12KB prompt."""
    llm_policy._call_openai("k", "prompt")
    assert budgets == [2048, 8192], (
        f"expected one escalation to the ceiling, got the ladder {budgets}"
    )


def test_a_terse_turn_never_escalates(monkeypatch):
    """max_tokens is a ceiling, not a target: a turn that answers first time must
    still cost exactly ONE round trip."""
    seen: list = []

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.append((json or {}).get("max_tokens"))
        return _FakeResponse(_answered())

    import httpx

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("HYDRA_LLM_BASE_URL", "https://example.test/v1/chat/completions")
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS", "2048")

    out = llm_policy._call_openai("k", "prompt")
    assert len(seen) == 1, f"a terse turn made {len(seen)} calls"
    assert "read_page" in out
