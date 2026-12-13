"""No test reaches a live LLM on a developer's ambient credential.

MEASURED at `e68fac0`. `GEMINI_API_KEY` is a Windows USER environment variable,
so every process inherits it -- including pytest. `_gemini_key()` is a plain
``os.environ.get``, so `has_llm_key()` was True for the WHOLE SUITE, and any test
driving `sdk.execute()` took the real agent loop and made real model calls.

WHAT IT COST, measured the hard way: `test_sdk_mock_execute` and
`test_execute_passes_credentials_to_api_first_before_browser_launch` PASSED twice
in one session and then failed 3/3 at an unchanged HEAD. The failure is the agent
loop's progress guard --

    agent loop stopping: 'api_search_private_docs' was refused 2 times and the
    driver proposed it again -- restating the correction buys nothing

-- i.e. the live model chose to repeat a call, so the run ended without the
`api_first` key the test asserts. Nothing in the repository changed between the
passes and the failures. With the key blanked, both pass deterministically.

WHY THIS IS THE INSTRUMENT'S PROBLEM, NOT A TEST'S. This repo grades every claim
on the gate: a fix is believed when the gate is green and the delta equals the
tests added. A gate whose verdict depends on a third party's sampling cannot
support that, and a red it produces is indistinguishable from a regression --
which is exactly how time gets spent bisecting a model's mood. It also spends
real quota on every run.

THE PRINCIPLE IS ALREADY THE CONFTEST'S. `_hermetic_claude_code_driver` clears
`HYDRA_LLM_PROVIDER` so "a developer's ambient setting can't make
`has_llm_key()` True or spawn a real `claude` process mid-suite". That is this
rule, applied to one of the three channels. The API-key channel was never
covered, so the guarantee had a hole the size of every key-holding machine.

A test that WANTS a key still sets one -- monkeypatch inside the test wins, and
that is the same contract the claude-code fixture already documents.
"""

from __future__ import annotations

import os

from hydra_aci.llm_policy import has_llm_key


class TestTheSuiteIsHermetic:
    def test_no_ambient_key_reaches_a_test(self) -> None:
        assert has_llm_key() is False, (
            "a live LLM credential is visible to the test suite; every test "
            "driving the agent loop is making real model calls"
        )

    def test_the_key_env_vars_are_not_set(self) -> None:
        leaked = [
            name
            for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
            if os.environ.get(name)
        ]
        assert leaked == [], f"ambient LLM credentials visible to the suite: {leaked}"

    def test_an_endpoint_override_does_not_leak_either(self) -> None:
        # HYDRA_LLM_BASE_URL + HYDRA_LLM_API_KEY is a second way to configure a
        # driver (see _openai_key), so clearing only the vendor names would
        # leave a working route open.
        leaked = [
            name
            for name in ("HYDRA_LLM_BASE_URL", "HYDRA_LLM_API_KEY")
            if os.environ.get(name)
        ]
        assert leaked == [], f"ambient LLM endpoint visible to the suite: {leaked}"


class TestATestCanStillOptIn:
    """Hermetic must not mean unusable -- the opt-in path is the control."""

    def test_a_test_that_sets_a_key_sees_it(self, monkeypatch) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
        assert has_llm_key() is True

    def test_the_optin_does_not_persist_to_the_next_test(self) -> None:
        # Runs after the test above; monkeypatch must have undone it.
        assert has_llm_key() is False
