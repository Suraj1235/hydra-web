"""Dodging a task must never be cheaper than attempting it and failing.

The readiness gate had this exactly backwards:

  * `runner.py` blocked on ANY scored failure by ANY adapter
    (`adapter_failures:<adapter>`), so a competitor that honestly attempted a
    task and failed invalidated the whole comparison; while
  * a competitor that skipped the task entirely via `n_a` cost only a WARNING.

So the cheapest way to clear the gate was to attempt less, and a benchmark
whose readiness requires every competitor to be perfect can never pass at all.

Both halves are corrected here, and the correction is EVIDENCE-BASED rather
than a judgement about who deserves leniency:

  * A failure the verifier can prove was a genuine attempt -- the reference app
    observed a request carrying THIS attempt's nonce -- is a RESULT. Results are
    what a benchmark produces; they do not invalidate it.
  * A failure with no such evidence is indistinguishable from a broken or
    misconfigured adapter, and claiming victory over a broken baseline is
    exactly the dishonesty this gate exists to prevent. Still a blocker.
  * An `n_a` on a task whose own `TaskSpec.applicability` names that adapter is
    now a BLOCKER, not a warning. That is `audit_convenient_n_a`'s own
    "strongest evidence of convenience", and it is the regression guard for
    `d5586bc`, where browser-use was dodging three tasks its spec declared.

The rule is applied uniformly to subject and baselines alike. It is not
"competitors get a pass" -- it is "a proven attempt is a result", and the
evidence requirement is what keeps that honest.
"""

from __future__ import annotations

from types import SimpleNamespace

from benchmarks.harness.runner import build_live_readiness_report

PROVEN = {
    "verifier_ref": "RequestLogVerifier",
    "passed": True,
    "reason": "reference app observed a request carrying this attempt's nonce",
    "evidence": ["GET /products nonce=abc-crawl4ai-T12-a1"],
}
UNPROVEN = {"verifier_ref": "RequestLogVerifier", "passed": False, "reason": "no request observed"}


def _metric(task_id, success, *, verifier_outcome=None):
    return SimpleNamespace(
        task_id=task_id,
        success=success,
        passed=success is True,
        skipped=False,
        not_available=False,
        eligible_for_usability=True,
        verifier_outcome=verifier_outcome,
    )


def _summary(adapter, metrics):
    return SimpleNamespace(adapter=adapter, tasks=metrics)


def _readiness(summaries, task_specs=(), n_a_report=None):
    return build_live_readiness_report(
        requested_suite="local-13",
        effective_suite="local-13",
        task_specs=list(task_specs),
        adapters_to_run=[s.adapter for s in summaries],
        dry_run=False,
        runs=3,
        summaries=summaries,
        n_a_audit_report=n_a_report,
    )


def test_a_proven_attempt_that_failed_is_a_result_not_a_blocker() -> None:
    """The live case: crawl4ai T12 failed the scorer with the reference app
    confirming it really fetched the page."""
    summaries = [
        _summary("hydra", [_metric("T12", True)]),
        _summary("crawl4ai", [_metric("T12", False, verifier_outcome=PROVEN)]),
    ]
    report = _readiness(summaries)
    assert "adapter_failures:crawl4ai" not in report["blockers"]


def test_a_proven_failure_is_still_REPORTED() -> None:
    """Not blocking must not mean not mentioning -- silence would hide it."""
    summaries = [
        _summary("hydra", [_metric("T12", True)]),
        _summary("crawl4ai", [_metric("T12", False, verifier_outcome=PROVEN)]),
    ]
    report = _readiness(summaries)
    assert any("crawl4ai" in w for w in report["warnings"])


def test_a_failure_with_no_evidence_of_an_attempt_still_blocks() -> None:
    """Indistinguishable from a broken adapter, so the gate must hold."""
    summaries = [
        _summary("hydra", [_metric("T1", True)]),
        _summary("crawl4ai", [_metric("T1", False, verifier_outcome=UNPROVEN)]),
    ]
    report = _readiness(summaries)
    assert any("crawl4ai" in b for b in report["blockers"])


def test_a_failure_on_a_task_with_no_verifier_at_all_still_blocks() -> None:
    """No verifier means no proof of attempt. Absence of evidence is not
    evidence of a genuine attempt."""
    summaries = [
        _summary("hydra", [_metric("T2", True)]),
        _summary("browser_use", [_metric("T2", False)]),
    ]
    report = _readiness(summaries)
    assert any("browser_use" in b for b in report["blockers"])


def test_the_subject_is_held_to_the_same_rule() -> None:
    """Uniform, so the change cannot be read as leniency toward competitors."""
    summaries = [_summary("hydra", [_metric("T12", False, verifier_outcome=PROVEN)])]
    report = _readiness(summaries)
    assert "adapter_failures:hydra" not in report["blockers"]

    unproven = [_summary("hydra", [_metric("T12", False)])]
    assert any("hydra" in b for b in _readiness(unproven)["blockers"])


def test_dodging_a_task_your_own_spec_declares_you_can_do_is_a_blocker() -> None:
    """The regression guard for d5586bc."""
    n_a_report = {
        "convenient_n_a_found": True,
        "flags": [{
            "task_id": "T11", "adapter": "browser_use",
            "completed_by": ["hydra"], "declared_applicable": True,
        }],
    }
    report = _readiness([_summary("hydra", [_metric("T11", True)])], n_a_report=n_a_report)
    assert any("T11" in b and "browser_use" in b for b in report["blockers"])


def test_an_undeclared_convenient_n_a_stays_a_warning() -> None:
    """Some n_a rows are genuinely inapplicable capability tests. Only the
    task author's own declaration promotes one to a blocker."""
    n_a_report = {
        "convenient_n_a_found": True,
        "flags": [{
            "task_id": "T10", "adapter": "browser_use",
            "completed_by": ["hydra"], "declared_applicable": False,
        }],
    }
    report = _readiness([_summary("hydra", [_metric("T10", True)])], n_a_report=n_a_report)
    assert not any("T10" in b for b in report["blockers"])
    assert any("T10" in w for w in report["warnings"])
