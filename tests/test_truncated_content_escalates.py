"""A reply truncated MID-JSON must escalate, not just fail to parse.

The escalation condition required `not content and finish_reason == "length"` -- empty
content. But a model that has already started emitting the decision when it hits the cap
returns PARTIAL content: non-empty, unparseable, and finish_reason == "length". That took
no escalation at all, so the retry re-ran at the SAME budget and truncated identically.

LIVE, Kimi C15 (DEBUG capture):
    WARNING could not parse LLM response (attempt 1/3):
      '{"tool": "input_wikitext_source_editor", "args": {"value": "{{Please leave this
        line alone (sandbox heading)}}<!-- * Welcome to the sandbox! * * Please leave ...
    parse failures: 1     budget escalations: 0
Kimi passes the ENTIRE textarea contents as the `value` argument, so the JSON is long
and the cap lands in the middle of a string literal. The turn is then spent on a retry
that cannot succeed for the same reason.

Escalating on "truncated AND no usable decision" covers both shapes with one condition.
A truncated reply that nonetheless contains a parseable decision must NOT escalate --
the model said what it needed to before the cap.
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


def _reply(content, finish, model="Kimi-K2.7-Code"):
    return {"model": model, "usage": {},
            "choices": [{"message": {"content": content}, "finish_reason": finish}]}


# A decision cut off mid-string, exactly the live shape.
TRUNCATED_MIDJSON = '{"tool": "input_wikitext_source_editor", "args": {"value": "{{Please leave this'
GOOD_DECISION = json.dumps({"tool": "read_page", "args": {}})


@pytest.fixture(autouse=True)
def _clean():
    llm_policy.reset_budget_memory()
    yield
    llm_policy.reset_budget_memory()


def _run(monkeypatch, first_reply):
    """Return the max_tokens of each call; first reply is scripted, then a good one."""
    seen: list = []

    def fake_post(url, json=None, headers=None, timeout=None):
        budget = (json or {}).get("max_tokens")
        seen.append(budget)
        if len(seen) == 1:
            return _Resp(first_reply)
        return _Resp(_reply(GOOD_DECISION, "stop"))

    import httpx

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("HYDRA_LLM_BASE_URL", "https://example.test/v1/chat/completions")
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS", "2048")
    monkeypatch.setenv("HYDRA_LLM_MAX_TOKENS_CEILING", "8192")
    llm_policy._call_openai("k", "prompt")
    return seen


def test_partial_unparseable_truncation_escalates(monkeypatch):
    seen = _run(monkeypatch, _reply(TRUNCATED_MIDJSON, "length"))
    assert seen == [2048, 8192], (
        f"a reply truncated mid-JSON did not escalate ({seen}) -- the retry re-runs at "
        "the same budget and truncates identically, burning the turn"
    )


def test_empty_truncation_still_escalates(monkeypatch):
    """The original case must keep working."""
    assert _run(monkeypatch, _reply("", "length")) == [2048, 8192]


def test_a_truncated_reply_that_still_carries_a_decision_does_not_escalate(monkeypatch):
    """The model said what it needed to before the cap -- spending another full send of
    the prompt would be pure waste."""
    assert _run(monkeypatch, _reply(GOOD_DECISION, "length")) == [2048]


def test_unparseable_but_not_truncated_does_not_escalate(monkeypatch):
    """finish_reason=stop means the model chose to say this. More budget will not help;
    the caller's own retry-with-nudge loop is the right mechanism."""
    assert _run(monkeypatch, _reply("I refuse to answer in JSON.", "stop")) == [2048]
