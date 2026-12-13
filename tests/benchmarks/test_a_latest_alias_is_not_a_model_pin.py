"""A `-latest` alias is not a model pin.

Measured on the local-13 run at `dade743`: the suite pinned
`BENCH_LLM_MODEL=gemini-flash-latest`, and all 36 of Hydra's LLM requests went
to `models/gemini-2.5-flash`. Hydra reported the RESOLVED name, the pin held
the ALIAS, and `audit_model_pin`'s strict string equality called that a
`model_mismatch` -- penalising the adapter that reported more honestly, while
browser-use reported the alias it was handed and passed.

The deeper problem is not the mismatch, it is the alias itself. A `-latest`
pin can be repointed by the provider between two runs, so an A/B across time
silently compares two different models. This repo has already been burned by
time-confounded comparisons; a pin whose meaning can change is not a pin, and
a competitive claim resting on one is not reproducible.

So the gate gets STRICTER here, not looser: a non-reproducible pin is a
violation in its own right. The false `model_mismatch` is then fixed the
honest way -- by pinning the concrete model the alias was resolving to
anyway -- rather than by teaching the auditor to accept mismatches.

ONE violation is emitted for the pin itself, not one per attempt: the defect
is a property of the run's configuration, and flooding the blocker list with
an identical row per attempt would bury the other findings.
"""

from __future__ import annotations

from benchmarks.harness.runner import audit_model_pin

LIVE = {"mode": "live", "adapter": "hydra", "task_id": "T4", "llm_driven": True}


def _attempts(model: str, n: int = 3):
    return [{**LIVE, "attempt": i + 1, "model_used": model} for i in range(n)]


def test_a_latest_alias_pin_is_a_violation_even_when_every_attempt_agrees() -> None:
    """The attempts all match the pin exactly -- the PIN is the defect."""
    report = audit_model_pin(_attempts("gemini-flash-latest"), "gemini-flash-latest")
    assert report["model_pin_passed"] is False
    reasons = [v.get("reason") for v in report["violations"]]
    assert "non_reproducible_pinned_model" in reasons


def test_the_non_reproducible_violation_is_emitted_once_not_per_attempt() -> None:
    report = audit_model_pin(_attempts("gemini-flash-latest", n=9), "gemini-flash-latest")
    non_repro = [v for v in report["violations"] if v.get("reason") == "non_reproducible_pinned_model"]
    assert len(non_repro) == 1


def test_a_concrete_pin_passes() -> None:
    """The fix for the live run: pin what the alias was resolving to anyway."""
    report = audit_model_pin(_attempts("gemini-2.5-flash"), "gemini-2.5-flash")
    assert report["model_pin_passed"] is True
    assert report["violations"] == []


def test_a_real_model_mismatch_is_still_caught() -> None:
    """The existing guard must survive: this is the case the auditor exists for."""
    report = audit_model_pin(_attempts("gemini-2.5-pro"), "gemini-2.5-flash")
    assert report["model_pin_passed"] is False
    assert "model_mismatch" in [v.get("reason") for v in report["violations"]]


def test_a_concrete_pin_with_latest_inside_the_name_is_not_flagged() -> None:
    """TARGETING: only a `-latest` SUFFIX is an alias. A model that merely
    contains the substring is a real, concrete name."""
    report = audit_model_pin(_attempts("latest-gen-model-v2"), "latest-gen-model-v2")
    assert report["model_pin_passed"] is True


def test_an_empty_pin_still_reports_missing_pinned_model() -> None:
    """Pre-existing behaviour must not be swallowed by the new check."""
    report = audit_model_pin(_attempts("gemini-2.5-flash"), "")
    assert "missing_pinned_model" in [v.get("reason") for v in report["violations"]]


def test_a_dry_run_is_not_audited() -> None:
    records = [{**LIVE, "mode": "dry_run", "attempt": 1, "model_used": "gemini-flash-latest"}]
    report = audit_model_pin(records, "gemini-flash-latest")
    # The pin itself is still non-reproducible, but no ATTEMPT is judged.
    assert [v for v in report["violations"] if v.get("reason") == "model_mismatch"] == []


def test_the_blocker_names_the_defect_rather_than_rendering_empty() -> None:
    """The readiness blocker is formatted `model_pin_violation:{adapter}:{task}`.

    A non-reproducible PIN belongs to no adapter and no task, so that template
    renders `model_pin_violation::` -- a blocker a reader cannot act on. It
    must name the offending pin instead.
    """
    from benchmarks.harness.runner import build_live_readiness_report

    report = build_live_readiness_report(
        adapters_to_run=["hydra"],
        summaries=[],
        dry_run=True,
        runs=3,
        requested_suite="local-13",
        effective_suite="local-13",
        task_specs=[],
        model_pin_report=audit_model_pin(_attempts("gemini-flash-latest"), "gemini-flash-latest"),
    )
    pin_blockers = [b for b in report["blockers"] if "pin" in b]
    assert pin_blockers, "the non-reproducible pin must reach the blocker list"
    assert "model_pin_violation::" not in pin_blockers
    assert any("gemini-flash-latest" in b for b in pin_blockers)
