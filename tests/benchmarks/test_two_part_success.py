"""Red tests describing the additive two-part success contract (Track C).

A task's scorer (benchmarks/harness/tasks.py score_*) checks only the value
an adapter *returned*. An independent verifier (benchmarks/harness/
verifiers.py TaskVerifier) checks evidence the adapter could not have
fabricated by returning a literal string. TWO-PART SUCCESS means a task only
becomes a hard pass when BOTH agree once it declares a ``verifier_ref``:

    hard_pass = scorer_passed AND verifier_outcome.passed is True

A scorer pass is necessary but never sufficient by itself for such a task.
A verifier that has no evidence to check (``VerifierOutcome(passed=None,
...)``) must NOT silently upgrade to a hard pass either — "unverified" is
not "verified".

Track C Wave 2 lands the combining logic as
``benchmarks.harness.runner.combine_scorer_and_verifier`` and wires it into
``benchmarks.harness.runner.run_single_task_with_verification``, which T1
opts into via ``TaskSpec.verifier_ref="RequestLogVerifier"``. Imports remain
deferred inside each test body (matching this file's original style) rather
than hoisted to module level.
"""
from __future__ import annotations


def test_tasks_without_an_explicit_verifier_ref_remain_scorer_only_by_default():
    """Backward compatibility: TaskSpec.verifier_ref defaults to None.

    Track C Wave 2 opts T1 into two-part success (RequestLogVerifier) as the
    harness's proof that reward hacking is closed; Task 13 Wave 3 additively
    opts T11/T12/T13 (the data-plane silver tasks) in the same way once their
    adapters exercise a real fetch per attempt. Every other T1-T13 task
    remains scorer-only (verifier_ref=None) until a later wave opts it in
    too — this test pins down that opt-in is per-task and explicit, never
    implicit or accidental."""
    from benchmarks.harness.tasks import LOCAL_13_TASK_SUITE, TaskSpec

    spec = TaskSpec(task_id="T99", title="legacy", description="no verifier wired")
    assert spec.verifier_ref is None

    opted_in = {
        task.task_id: task.verifier_ref
        for task in LOCAL_13_TASK_SUITE
        if task.verifier_ref is not None
    }
    assert opted_in == {
        "T1": "RequestLogVerifier",
        "T11": "RequestLogVerifier",
        "T12": "RequestLogVerifier",
        "T13": "RequestLogVerifier",
    }
    assert all(
        task.verifier_ref is None
        for task in LOCAL_13_TASK_SUITE
        if task.task_id not in opted_in
    )


def test_scorer_pass_alone_is_not_a_hard_pass_when_a_verifier_is_required():
    from benchmarks.harness.runner import combine_scorer_and_verifier
    from benchmarks.harness.verifiers import VerifierOutcome

    verifier_outcome = VerifierOutcome(passed=False, reason="no matching request in the log")

    assert combine_scorer_and_verifier(True, verifier_outcome) is False


def test_scorer_and_verifier_both_passing_is_a_hard_pass():
    from benchmarks.harness.runner import combine_scorer_and_verifier
    from benchmarks.harness.verifiers import VerifierOutcome

    verifier_outcome = VerifierOutcome(passed=True, reason="request logged with matching nonce")

    assert combine_scorer_and_verifier(True, verifier_outcome) is True


def test_scorer_failure_is_a_hard_fail_regardless_of_verifier_outcome():
    from benchmarks.harness.runner import combine_scorer_and_verifier
    from benchmarks.harness.verifiers import VerifierOutcome

    verifier_outcome = VerifierOutcome(passed=True, reason="request logged")

    assert combine_scorer_and_verifier(False, verifier_outcome) is False


def test_missing_verifier_evidence_does_not_silently_upgrade_to_a_hard_pass():
    from benchmarks.harness.runner import combine_scorer_and_verifier
    from benchmarks.harness.verifiers import VerifierOutcome

    verifier_outcome = VerifierOutcome(passed=None, reason="no request log available yet")

    assert combine_scorer_and_verifier(True, verifier_outcome) is not True


def test_run_single_task_with_verification_applies_two_part_success_end_to_end():
    """End-to-end (real reference app, real HTTP): T1's RequestLogVerifier
    only passes an attempt whose request was actually observed under this
    attempt's nonce -- proving the wiring in benchmarks/harness/runner.py,
    not just the pure combine_scorer_and_verifier truth table above."""
    import asyncio
    import socket

    from benchmarks.harness import runner
    from benchmarks.harness.tasks import T1
    from benchmarks.refapp.server import ReferenceApp

    def _free_port() -> int:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return port

    class GenuineAdapter:
        name = "genuine_probe"

        async def run_task(self, spec, base_url):
            import json
            import urllib.request

            from benchmarks.harness.metrics import TaskMetrics
            from benchmarks.harness.tasks import score_list_products

            with urllib.request.urlopen(base_url + "/api/products", timeout=5) as resp:
                body = json.loads(resp.read())
            return TaskMetrics(
                task_id=spec.task_id, task_title=spec.title, adapter=self.name,
                success=score_list_products(body), notes="genuine GET /api/products",
                _raw=body,
            )

        async def close(self):
            return None

    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    try:
        result = asyncio.run(
            runner.run_single_task_with_verification(GenuineAdapter(), T1, base_url)
        )
    finally:
        app.stop()

    assert result.success is True
    assert result.scorer_passed is True
    assert result.verifier_outcome["passed"] is True
