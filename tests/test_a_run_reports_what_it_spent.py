"""OPS-38: "what did this run cost?" had a real answer that nothing returned.

`llm_policy._record_usage` is called by EVERY backend (gemini/openai/anthropic/
claude-code) with the provider's own reported `prompt_tokens`/`completion_tokens`
-- real numbers, not an estimate scraped from a log. `last_usage()` and
`cumulative_usage()` expose them. And a repo-wide grep for either name outside
`llm_policy.py` found only `benchmarks/`: nothing in the shipped package ever
read them, so `sdk.run()`'s result dict could not say what the run spent.

That is the difference between the board's driver-comparability rule being a
LABEL and being a NUMBER: a keyless claude-code board scored 14/29 where a
Gemini-key board scored 23/29 at the same HEAD, and `kimi_est_usd` is an
estimate. It also makes the driverless-diagnostic trap self-announcing -- a run
that reports `total_tokens: 0` did not think, whatever else it claims.

HONESTY REQUIREMENT. The accumulator is process-global. Two overlapping runs
would each be handed the other's tokens, so a window that overlapped another
run reports `attributable: false` and says why, rather than quietly returning a
plausible wrong number.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci import llm_policy


@pytest.fixture(autouse=True)
def _clean_accumulator():
    llm_policy.reset_usage_accumulator()
    yield
    llm_policy.reset_usage_accumulator()


def test_a_usage_window_reports_only_what_was_spent_inside_it() -> None:
    llm_policy._record_usage(100, 10)  # before the window -- someone else's spend
    with llm_policy.usage_window() as usage:
        llm_policy._record_usage(30, 7)
        llm_policy._record_usage(20, 3)
    llm_policy._record_usage(999, 999)  # after -- also not ours

    assert usage["prompt_tokens"] == 50
    assert usage["completion_tokens"] == 10
    assert usage["total_tokens"] == 60
    assert usage["llm_calls"] == 2
    assert usage["attributable"] is True


def test_a_window_counts_every_llm_call_even_one_that_reported_no_tokens() -> None:
    """Speed is mostly driver round-trips (about 85% of a run's wall time), so the
    NUMBER of calls is the quantity a speed change must move -- tokens alone
    cannot show it. A provider that returns no usage numbers still made a call."""
    with llm_policy.usage_window() as usage:
        llm_policy._record_usage(None, None)
        llm_policy._record_usage(12, 3)
        llm_policy._record_usage("not-a-number", 4)

    assert usage["llm_calls"] == 3
    assert llm_policy.cumulative_usage()["llm_calls"] == 3


def test_a_window_that_spent_nothing_says_zero_not_nothing() -> None:
    """A run that reports `total_tokens: 0` did not think. That is exactly the
    driverless-diagnostic degradation, and it must be visible."""
    with llm_policy.usage_window() as usage:
        pass

    assert usage == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "llm_calls": 0,
        "attributable": True,
    }


def test_overlapping_windows_refuse_to_claim_attribution() -> None:
    """Silent wrongness is the worst outcome available: a per-run token count
    that silently includes another run's tokens is exactly that."""
    with llm_policy.usage_window() as outer:
        llm_policy._record_usage(10, 1)
        with llm_policy.usage_window() as inner:
            llm_policy._record_usage(5, 1)

    assert inner["attributable"] is False
    assert outer["attributable"] is False
    assert "not_attributable_reason" in inner
    assert "not_attributable_reason" in outer


def test_a_reset_inside_the_window_is_reported_not_absorbed() -> None:
    """A benchmark harness resetting the process accumulator mid-run would make
    the delta negative. Clamping it to zero and saying nothing would report a
    confident, wrong, small number."""
    with llm_policy.usage_window() as usage:
        llm_policy._record_usage(100, 10)
        llm_policy.reset_usage_accumulator()
        llm_policy._record_usage(5, 1)

    assert usage["attributable"] is False
    assert usage["total_tokens"] >= 0


@pytest.mark.asyncio
async def test_sdk_run_surfaces_the_token_usage_on_its_result() -> None:
    """THE DEFECT: the numbers existed and `run()` returned a dict without
    them."""
    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK.__new__(HydraSDK)

    class FakeOrchestrator:
        async def run(self, *_a, **_kw):
            llm_policy._record_usage(1234, 56)
            return {"status": "success", "steps": 3}

    sdk.orchestrator = FakeOrchestrator()
    sdk._journal_run_result = lambda *_a, **_kw: None

    result = await HydraSDK.run(sdk, "what is the capital of France")

    assert result["token_usage"]["prompt_tokens"] == 1234
    assert result["token_usage"]["completion_tokens"] == 56
    assert result["token_usage"]["total_tokens"] == 1290
    assert result["token_usage"]["attributable"] is True


@pytest.mark.asyncio
async def test_two_concurrent_runs_do_not_claim_each_others_tokens() -> None:
    from hydra_aci.sdk import HydraSDK

    def _sdk(tokens: int, delay: float) -> "HydraSDK":
        sdk = HydraSDK.__new__(HydraSDK)

        class FakeOrchestrator:
            async def run(self, *_a, **_kw):
                await asyncio.sleep(delay)
                llm_policy._record_usage(tokens, 0)
                return {"status": "success"}

        sdk.orchestrator = FakeOrchestrator()
        sdk._journal_run_result = lambda *_a, **_kw: None
        return sdk

    a, b = await asyncio.gather(
        HydraSDK.run(_sdk(100, 0.02), "a"),
        HydraSDK.run(_sdk(200, 0.01), "b"),
    )

    assert a["token_usage"]["attributable"] is False
    assert b["token_usage"]["attributable"] is False
