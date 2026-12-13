"""browser-use's NATIVE client must honour BENCH_LLM_MODEL, so "equal driver"
does not require crippling it.

MEASURED at `23c0daf` in the isolated O3 venv, one call each:

    Hydra              model_used = 'gemini-2.5-flash'
    browser_use native model      = 'gemini-flash-latest'

Two different model ids, so the harness's own `audit_model_pin` was RIGHT to
report `model_pin_violation` -- the two systems were never on an equal driver,
even on the native path. An O3 claim drawn from that run would have compared
different models.

WHY THE ONLY PINNABLE PATH BROKE THE COMPETITOR. `_select_llm` honours
BENCH_LLM_MODEL exclusively on the ChatOpenAI branch, which needs
HYDRA_LLM_BASE_URL + OPENAI_API_KEY. Driving browser-use that way through
Gemini's OpenAI-compatible endpoint MEASURED:

    browser_use via ChatGoogle                        T1-T4  4/4
    browser_use via ChatOpenAI(pinned:gemini-flash-latest)  T1-T4  0/4
                                                      (7 steps each, all scorers failed)

The compat endpoint does not serve its tool-calling. So the harness offered a
choice between an UNPINNED comparison and a BROKEN competitor, and reported
`Competitive evidence: No` either way -- correctly, and permanently.

THE FIX IS ONE LINE OF INTENT: the ChatGoogle branch takes the pinned model
when one is set, exactly as the ChatOpenAI branch already does. browser-use
keeps its own working client AND runs the same model as Hydra.

NOT A WEAKENED AUDIT. `audit_model_pin` is untouched; this makes the pin
SATISFIABLE on a path where the competitor actually works, instead of only on
one where it does not.
"""

from __future__ import annotations

import inspect

from benchmarks.harness import adapters


def _select_llm_source() -> str:
    return inspect.getsource(adapters)


def _google_branch() -> str:
    """The ChatGoogle branch, sliced to the NEXT provider branch.

    A fixed character window is the wrong instrument here: a comment explaining
    the fix pushes the code out of it, so the test fails for a reason that has
    nothing to do with the behaviour under test.
    """
    src = _select_llm_source()
    start = src.index("from browser_use.llm import ChatGoogle")
    rest = src[start:]
    end = rest.index('if os.environ.get("OPENAI_API_KEY")')
    return rest[:end]


class TestTheNativeGoogleClientIsPinnable:
    def test_the_google_branch_reads_the_pin(self) -> None:
        branch = _google_branch()
        assert "gemini-flash-latest" in branch, "the fallback model disappeared"
        assert (
            "_bench_model" in branch or "BENCH_LLM_MODEL" in branch
        ), "the native ChatGoogle branch hardcodes its model and cannot be pinned"

    def test_it_still_falls_back_when_nothing_is_pinned(self) -> None:
        # An unpinned run must keep working exactly as before.
        branch = _google_branch()
        assert 'or "gemini-flash-latest"' in branch, (
            "there is no fallback path when BENCH_LLM_MODEL is unset"
        )

    def test_the_label_states_which_model_ran(self) -> None:
        # The label feeds `last_model_used`, which the audit compares. A label
        # that lies about the model would defeat the whole pin.
        branch = _google_branch()
        assert "browser_use.ChatGoogle" in branch
        # The identifier parser reads `pinned:<model>` out of the label, so the
        # label must carry the model actually used.
        assert "pinned:" in branch


class TestTheOpenAIPinIsUnchanged:
    """The path that already honoured the pin must keep doing so."""

    def test_the_openai_branch_still_reads_the_pin(self) -> None:
        src = _select_llm_source()
        assert 'BENCH_LLM_MODEL' in src
        assert 'browser_use.ChatOpenAI(pinned:' in src


class TestTheAuditItselfIsUntouched:
    """This unit makes the pin satisfiable; it must not relax the check."""

    def test_a_model_mismatch_is_still_a_violation(self) -> None:
        from benchmarks.harness.runner import audit_model_pin

        report = audit_model_pin(
            [{"mode": "live", "adapter": "browser_use", "task_id": "T1",
              "attempt": 1, "model_used": "gemini-flash-latest"}],
            "gemini-2.5-flash",
        )
        assert report["model_pin_passed"] is False
        assert report["violations"][0]["reason"] == "model_mismatch"

    def test_matching_models_pass(self) -> None:
        from benchmarks.harness.runner import audit_model_pin

        report = audit_model_pin(
            [{"mode": "live", "adapter": "browser_use", "task_id": "T1",
              "attempt": 1, "model_used": "gemini-2.5-flash"}],
            "gemini-2.5-flash",
        )
        assert report["model_pin_passed"] is True
