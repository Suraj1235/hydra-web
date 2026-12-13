"""The word the loop writes for success must be the word the verifier reads.

THE DEFECT, measured on a live run against a real URL. The agent loop stamps
its trace entries at `orchestrator.py:4790`, `:5033`, `:5381`:

    "status": "completed" if succeeded else "failed"

A real 7-step run against `https://example.com/` produced:

    ENTRY status='success'    action='extract_content'  tool='extract_page_content'
    ENTRY status='completed'  action=None               tool='read_web_page'
    ENTRY status='completed'  action=None               tool='read_web_page'
    ... (5 of 7 entries carried 'completed')

Every one of those `completed` entries is a SUCCESSFUL read. But three consumers
ask `status != "success"` and therefore call all five FAILURES:

    sdk.py:840   `_trace_succeeded`      -> replay_safe = False
    verifier.py:221 `TraceVerifier.verify` -> passed=False "trace entry 0 failed"

Every OTHER consumer in the codebase -- six of them, e.g. `orchestrator.py:1983`,
`:2171`, `:2351`, `:2513`, `:2625`, `llm_policy.py:3418` -- asks the opposite
question, `status == "failed"`, and gets it right. The three above are the only
allow-list sites in the repo, and their allow-list omits the word the producer
actually writes.

CONSEQUENCES, both measured:
  * `replay_safe` is False for essentially every agent-loop run, so H8 stores a
    trace it will never offer back. Live: a 7-step run with ZERO real failures
    was archived `replay_safe=False`.
  * `TraceVerifier.verify` returns `passed=False, "trace entry 0 failed"` on
    those same traces -- and `benchmarks/harness/verifiers.py:289`
    (`TraceVerifierAdapter`) scores run outcomes with it.

⚠ THIS ALSO CORRECTS A MEASUREMENT I RELIED ON. A council seat reported "143 of
283 stored traces contain a non-success entry alongside successes, and the board
judged 109 of them CORRECT", and I built a whole pruning unit on it. Those were
not recovered runs -- they were `completed` entries counted as failures by this
very bug. The premise was the artifact. That unit was reverted.

THE FIX widens the success vocabulary to what the producer writes, rather than
flipping to the deny-list the other six use: this is a replay-SAFETY gate, and
an unknown future status must keep failing closed rather than being waved
through. One owner, `verifier.TRACE_SUCCESS_STATUSES`, imported by both.
"""

from __future__ import annotations

from hydra_aci.sdk import HydraSDK
from hydra_aci.verifier import TRACE_SUCCESS_STATUSES, TraceVerifier


def _entry(status: str, ok: bool = True) -> dict:
    return {
        "action": "extract_content",
        "tool": "read_web_page",
        "status": status,
        "result": {"success": ok, "content": "PEP 738 - Adding Android"},
    }


def test_the_verifier_accepts_the_word_the_loop_writes() -> None:
    """THE DEFECT: `completed` is what the loop stamps on a successful step."""
    result = TraceVerifier().verify([_entry("completed")])

    assert result.passed is not False, result.reason
    assert "failed" not in (result.reason or "")


def test_a_completed_step_is_replay_safe() -> None:
    """The same word, at the archive's gate."""
    assert HydraSDK._trace_succeeded([_entry("completed")]) is True


def test_success_still_means_success() -> None:
    """The existing vocabulary is not replaced -- 48 test files build entries
    with `success`, and every one of them must keep passing."""
    assert HydraSDK._trace_succeeded([_entry("success")]) is True
    assert TraceVerifier().verify([_entry("success")]).passed is not False


def test_a_genuinely_failed_step_still_disqualifies() -> None:
    """THE BOUND. `failed` is the other half of the producer's ternary."""
    assert HydraSDK._trace_succeeded([_entry("failed", ok=False)]) is False
    verdict = TraceVerifier().verify([_entry("failed", ok=False)])
    assert verdict.passed is False
    assert "failed" in verdict.reason


def test_a_result_that_says_it_failed_still_disqualifies() -> None:
    """A success-shaped status must not override the result's own verdict."""
    assert HydraSDK._trace_succeeded([_entry("completed", ok=False)]) is False


def test_an_unknown_status_still_fails_closed() -> None:
    """⚠ WHY THIS WIDENS THE ALLOW-LIST INSTEAD OF BECOMING A DENY-LIST.

    The six other consumers ask `status == "failed"`, which waves through any
    status they have never seen. That is right for a steering heuristic and
    wrong for a REPLAY-SAFETY gate: a stored sequence is replayed against a live
    site, so an unrecognised terminal must not silently become eligible."""
    for unknown in ("blocked", "pending_human", "a_status_from_the_future"):
        assert HydraSDK._trace_succeeded([_entry(unknown)]) is False, unknown
        assert TraceVerifier().verify([_entry(unknown)]).passed is False, unknown


def test_the_vocabulary_has_one_owner() -> None:
    """Three sites had drifted from the producer; they must not drift apart
    again independently."""
    assert TRACE_SUCCESS_STATUSES == frozenset({"success", "completed"})
