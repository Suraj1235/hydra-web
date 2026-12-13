"""Proves the reward-hacking defect Track C exists to close, and pins down
the required fix once it lands.

benchmarks/harness/tasks.py:score_list_products (T1) string-matches
``_flatten_to_text(result)`` against ``PRODUCT_NAMES`` imported straight
from benchmarks/refapp/server.py. An adapter that never makes a single HTTP
call and simply returns the five known product names as a literal string
passes this scorer having done nothing.

``test_literal_product_names_string_passes_the_scorer_alone_today`` is NOT
skipped: it pins down that the exploit is real right now, so this file
regresses loudly if a future change quietly "fixes" the scorer in a way
nobody records here (if that happens, update this test, don't delete it).

``test_cheating_stub_scores_zero_end_to_end`` is the anti-gaming acceptance
test: Track C Wave 2 wires ``benchmarks.harness.adapters.CheatingStubAdapter``
against ``benchmarks.harness.runner.run_single_task_with_verification`` (the
same function benchmarks/harness/runner.py's live loop calls per attempt) and
asserts the exact scorer-passing literal from the test above scores 0 once
T1's ``verifier_ref="RequestLogVerifier"`` is applied — proving reward
hacking no longer works end to end, not just in the combining-logic truth
table (see tests/benchmarks/test_two_part_success.py).
"""
from __future__ import annotations

import asyncio
import socket

from benchmarks.harness.tasks import PRODUCT_NAMES, T1, score_list_products


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_literal_product_names_string_passes_the_scorer_alone_today():
    cheating_result = " ".join(PRODUCT_NAMES)  # zero HTTP calls, zero work

    assert score_list_products(cheating_result) is True


def test_cheating_stub_scores_zero_end_to_end():
    """The cheating stub never talks to the reference app, so its per-attempt
    request log is empty for every verifier-gated task -- RequestLogVerifier
    fails it regardless of what the scorer alone says (proved above to be
    True). base_url points at a real (but otherwise idle) reference app so
    this is a genuine "no request was observed" failure, not an artifact of
    an unreachable server."""
    from benchmarks.harness import runner
    from benchmarks.harness.adapters import CheatingStubAdapter
    from benchmarks.refapp.server import ReferenceApp

    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    try:
        result = asyncio.run(
            runner.run_single_task_with_verification(CheatingStubAdapter(), T1, base_url)
        )
    finally:
        app.stop()

    # The scorer alone says True (it's the literal ground-truth string) --
    # two-part success must still fail the attempt because no request was
    # ever observed under this attempt's nonce.
    assert result.scorer_passed is True
    assert result.success is not True
    assert result.success is False
    assert result.verifier_outcome["passed"] is False


def test_genuine_fetch_scores_a_hard_pass_while_cheating_stub_scores_zero():
    """Same task, same verifier, same reference app: a genuine adapter that
    actually performs the GET this attempt passes; the cheating stub does
    not. This is the side-by-side proof that two-part success discriminates
    real work from a memorized/hardcoded answer."""
    import json
    import urllib.request

    from benchmarks.harness import runner
    from benchmarks.harness.adapters import CheatingStubAdapter
    from benchmarks.harness.metrics import TaskMetrics
    from benchmarks.refapp.server import ReferenceApp

    class GenuineAdapter:
        name = "genuine_probe"

        async def run_task(self, spec, base_url):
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
        genuine_result = asyncio.run(
            runner.run_single_task_with_verification(GenuineAdapter(), T1, base_url)
        )
        cheating_result = asyncio.run(
            runner.run_single_task_with_verification(CheatingStubAdapter(), T1, base_url)
        )
    finally:
        app.stop()

    assert genuine_result.success is True
    assert cheating_result.success is False
