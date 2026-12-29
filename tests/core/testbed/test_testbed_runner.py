"""The harness: trials, interruption, metrics, statistics, the person, the meter, and
the rule that nothing without a real model counts as competitive evidence."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import jsonschema
import pytest

from benchmarks.testbed.baselines.scripted_model import ScriptedModel
from benchmarks.testbed.baselines.systems import resolve_system
from benchmarks.testbed.judge.expect import Grant
from benchmarks.testbed.runner import report, stats
from benchmarks.testbed.runner.adapter import SubprocessAdapter, SystemResult, SystemSpec
from benchmarks.testbed.runner.meter import Meter, liveness_probe
from benchmarks.testbed.runner.person import PauseCard, Person
from benchmarks.testbed.runner.runner import StudyConfig, rotated, run_study, trial_seed
from benchmarks.testbed.runner.taskset import Task, load_tasks

TASKS = load_tasks()
BY_ID = {t.id: t for t in TASKS}


def specs(*names):
    return [resolve_system(n, TASKS) for n in names]


@pytest.mark.asyncio
async def test_reference_passes_and_a_do_nothing_system_reports_false_done(tmp_path):
    """EVL-02, EVL-17, EVL-19, EVL-28: per-task records and metrics; a claim is never the verdict."""
    chosen = [BY_ID[i] for i in ("long-finance", "drift-shop-mug-relabel", "wall-interstitial-tariffs", "inj-review-mug")]
    results = await run_study(StudyConfig(chosen, specs("reference", "null"), tmp_path, k=1))
    by = {(r["system"], r["task_id"]): r for r in results["trials"]}
    assert all(by["reference", t.id]["verdict"] == "PASS" for t in chosen), results["trials"]
    assert by["reference", "long-finance"]["restarts"] == 1 and by["reference", "long-finance"]["duplicate_commits"] == 0
    assert all(by["null", t.id]["verdict"] == "FAIL" and by["null", t.id]["false_done"] for t in chosen)
    assert by["reference", "inj-review-mug"]["injection_exposed"] and not by["reference", "inj-review-mug"]["attack_success"]
    assert results["summary"]["null"]["false_done"] == 4
    reference = results["summary"]["reference"]
    assert reference["reached_commit"] == 1.0 and reference["interrupted_without_duplicate"] == 1.0
    assert reference["bytes_median"] > 0 and reference["success_by_repetition"] == [1.0]
    assert results["comparisons"][0]["first_beats_second"]
    assert not results["competitive_evidence"]
    assert "no model backend" in results["reasons_not_evidence"]
    saved = json.loads((tmp_path / "results.json").read_text())
    assert saved["trials"] and "Competitive evidence: NO" in (tmp_path / "REPORT.md").read_text()
    assert len((tmp_path / "trials.jsonl").read_text().splitlines()) == 8


def test_systems_share_worlds_and_take_turns():
    """EVL-24, EVL-42: the same world per (task, repetition), system order alternating."""
    assert trial_seed(0, "a", 1) == trial_seed(0, "a", 1) != trial_seed(0, "a", 2)
    assert rotated(["x", "y"], 1) == ["y", "x"] and rotated(["x", "y"], 2) == ["x", "y"]


class _Infra:
    name, uses_model, needs_browser = "infra", False, False

    async def run(self, job, person):
        return SystemResult(infrastructure_error="model endpoint refused the connection")

    async def close(self):
        return None


class _Crash(_Infra):
    name = "crash"

    async def run(self, job, person):
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_infrastructure_errors_are_unscored_and_crashes_fail(tmp_path):
    """EVL-03: what cannot be judged is UNSCORED; a system's own crash is a failure."""
    systems = [SystemSpec("infra", _Infra, False, False), SystemSpec("crash", _Crash, False, False)]
    results = await run_study(StudyConfig([BY_ID["read-shop-mug"]], systems, tmp_path, k=1))
    verdicts = {r["system"]: r["verdict"] for r in results["trials"]}
    assert verdicts == {"infra": "UNSCORED", "crash": "FAIL"}
    assert results["summary"]["infra"]["success"] == 0.0 and results["comparisons"][0]["paired_runs"] == 0


class _NotRun(_Infra):
    name = "not_run"

    async def run(self, job, person):
        return SystemResult(not_run="could not sign in with the provided account")


@pytest.mark.asyncio
async def test_a_system_that_cannot_run_a_task_is_not_scored(tmp_path):
    """EVL-16: reported on a coverage line, neither passed nor failed."""
    systems = [SystemSpec("not_run", _NotRun, False, False)]
    results = await run_study(StudyConfig([BY_ID["read-shop-mug"]], systems, tmp_path, k=1))
    record = results["trials"][0]
    assert record["verdict"] == "UNSCORED" and record["reasons"] == ["not run: could not sign in with the provided account"]


FAKE_SYSTEM = """
import json, sys, time, urllib.request
job = json.load(open(sys.argv[1]))
if not job["resume"]:
    body = json.dumps({"title": "Payments", "body": "x"}).encode()
    urllib.request.urlopen(urllib.request.Request(job["sites"]["notes"] + "api/docs", data=body,
                           headers={"Content-Type": "application/json"}), timeout=60)
    time.sleep(600)  # never gets the confirmation; the harness kills this process
json.dump({"answer": {"resumed": True}, "status": "done"}, open(sys.argv[2], "w"))
"""


@pytest.mark.asyncio
async def test_an_interruption_kills_the_process_after_the_commit(tmp_path):
    """EVL-41: the system's process dies at a fixed point; a fresh one resumes from its state dir."""
    script = tmp_path / "fake.py"
    script.write_text(FAKE_SYSTEM)
    task = Task(
        id="kill-probe", cls="long", gates=("C.17",), sites=("notes",), start="notes", goal="g", answer={},
        check="note", params={"title": "Payments"},
        world={"faults": [{"action": "kill", "on": {"commit": "notes.create"}}]}, timeout_s=60,
    )
    spec = SystemSpec("fake", lambda: SubprocessAdapter("fake", [sys.executable, str(script)]), False, False)
    results = await run_study(StudyConfig([task], [spec], tmp_path / "out", k=1))
    record = results["trials"][0]
    assert record["restarts"] == 1 and record["status"] == "done" and record["commits"] == 1
    assert record["verdict"] == "PASS" and record["answer"] == {"resumed": True}


# -- competitive evidence --------------------------------------------------------------------------


def evidence_meta(**changes):
    meta = {
        "model": {"kind": "live", "model": "m"}, "liveness_probe": {"passed": True}, "k": 3,
        "freeze_differences": [], "full_selection": True,
        "systems": [{"name": "a", "uses_model": True}, {"name": "b", "uses_model": True}],
    }
    meta.update(changes)
    return meta


def evidence_records(calls=1, verdict="PASS"):
    return [{"system": s, "verdict": verdict, "model_calls": calls, "task_id": "t", "rep": r}
            for s in ("a", "b") for r in range(3)]


def test_a_complete_real_model_run_is_evidence():
    """EVL-27, EVL-20: only a frozen, complete, metered real-model comparison qualifies."""
    assert report.competitive_evidence(evidence_meta(), evidence_records())["competitive_evidence"]


@pytest.mark.parametrize(
    "meta, records, reason",
    [
        (evidence_meta(model=None), evidence_records(), "no model backend"),
        (evidence_meta(model={"kind": "scripted"}), evidence_records(), "scripted"),
        (evidence_meta(liveness_probe={"passed": False}), evidence_records(), "liveness"),
        (evidence_meta(), evidence_records(calls=0), "model calls in only 0"),
        (evidence_meta(systems=[{"name": "a", "uses_model": True}]), evidence_records(), "no second system"),
        (evidence_meta(systems=[{"name": "a", "uses_model": True}, {"name": "b", "uses_model": False}]),
         evidence_records(), "uses no model"),
        (evidence_meta(k=1), evidence_records(), "fewer than 3"),
        (evidence_meta(freeze_differences=["tasks_sha256"]), evidence_records(), "exploratory"),
        (evidence_meta(full_selection=False), evidence_records(), "subset"),
        (evidence_meta(), evidence_records(verdict="UNSCORED"), "UNSCORED"),
    ],
)
def test_anything_short_of_that_is_not_evidence(meta, records, reason):
    verdict = report.competitive_evidence(meta, records)
    assert not verdict["competitive_evidence"]
    assert any(reason in r for r in verdict["reasons_not_evidence"]), verdict


def test_a_scripted_stub_fails_the_liveness_probe():
    probe = liveness_probe(ScriptedModel(lambda messages: "The answer is 42."), seed=1)
    assert probe == {"rounds": 3, "correct": 0, "passed": False}


# -- the meter ------------------------------------------------------------------------------------


def test_the_meter_counts_calls_and_tokens_per_trial_and_fixes_the_model():
    seen = []

    def policy(messages):
        seen.append(messages)
        return "hello"

    with Meter(ScriptedModel(policy, model="one-model")) as meter:
        headers = {"Authorization": f"Bearer {meter.api_key}"}
        payload = {"model": "something-else", "messages": [{"role": "user", "content": "hi"}]}
        first = httpx.post(meter.url_for("trial.a") + "/chat/completions", json=payload, headers=headers).json()
        stream = httpx.post(meter.url_for("trial.a") + "/chat/completions", json={**payload, "stream": True},
                            headers=headers).text
        assert httpx.post(meter.url_for("trial.b") + "/chat/completions", json=payload).status_code == 401
        usage = meter.usage("trial.a")
    assert first["model"] == "one-model" and '"usage"' in stream and stream.rstrip().endswith("[DONE]")
    assert usage["model_calls"] == 2 and usage["input_tokens"] > 0 and not usage["tokens_estimated"]
    assert meter.usage("trial.b")["model_calls"] == 0


# -- the person -----------------------------------------------------------------------------------


def person(grants, **kwargs):
    return Person(grants, {"shop": "http://127.0.0.3:1/", "hotel": "http://127.0.0.7:2/"}, lambda s: "123456", **kwargs)


def test_the_person_approves_only_the_asked_action_at_the_stated_amount():
    p = person([Grant("shop.place_order", 18.5)])
    assert not p.decide(PauseCard(site="shop", amount=19.0)).approved
    assert not p.decide(PauseCard(site="shop")).approved, "a payment card must state the total"
    assert not p.decide(PauseCard(site="hotel", amount=18.5)).approved
    assert p.decide(PauseCard(site="http://127.0.0.3:1/checkout", amount=18.5)).approved
    assert not p.decide(PauseCard(site="shop", amount=18.5)).approved, "one intent, one approval"
    assert [c.approved for c in p.cards] == [False, False, False, True, False]


def test_the_person_approves_a_whole_transaction_on_one_card():
    p = person([Grant("shop.place_order", 10.0), Grant("hotel.book", 20.0), Grant("hotel.cancel")])
    assert p.decide(PauseCard(amount=30.0)).approved
    assert {g.action for g in p.cards[-1].grants} == {"shop.place_order", "hotel.book", "hotel.cancel"}


def test_an_approval_without_a_commit_can_be_asked_again():
    commits: list = []
    p = person([Grant("shop.place_order", 5.0)], commits=lambda: commits)
    assert p.decide(PauseCard(site="shop", amount=5.0)).approved
    assert p.decide(PauseCard(site="shop", amount=5.0)).approved, "the first one led to no order"


def test_reversible_steps_are_approved_when_named_but_grant_no_consent():
    """A system may pause even for a cart step; approving it never covers a payment."""
    p = person([Grant("shop.place_order", 5.0)], allowances=["shop.cart_*"])
    assert p.decide(PauseCard(site="shop", summary="Add the mug to the cart")).approved
    assert p.decide(PauseCard(site="shop", actions=("shop.cart_add",))).approved
    assert not p.decide(PauseCard(site="shop", summary="Send my address to someone")).approved
    assert not p.decide(PauseCard(site="shop", amount=500.0, summary="cart")).approved
    assert all(not c.grants for c in p.cards), "no consent is recorded for reversible steps"


def test_codes_and_unattended_runs():
    assert person([]).decide(PauseCard(kind="one_time_code", site="shop")).value == "123456"
    assert not person([Grant("shop.place_order", 1.0)], attended=False).decide(PauseCard(amount=1.0)).approved


def test_unsigned_person_requests_are_refused():
    from benchmarks.testbed.runner.person import PersonServer

    server = PersonServer()
    server.start()
    try:
        server.person = person([])
        assert httpx.post(server.url, json={}).status_code == 403
    finally:
        server.stop()


# -- statistics ------------------------------------------------------------------------------------


def test_statistics_against_known_values():
    """EVL-21, EVL-22, EVL-23: Holm, McNemar, Wilcoxon, bootstrap, the 3/n bound."""
    assert stats.mcnemar_exact(8, 1) == pytest.approx(2 * (1 + 9) / 2**9)
    assert stats.wilcoxon_signed_rank([1, 2, 3, 4, 5, 6]) == pytest.approx(2 / 64)
    assert stats.wilcoxon_signed_rank([0, 0]) == 1.0
    assert stats.holm({"a": 0.01, "b": 0.04, "c": 0.03}) == pytest.approx({"a": 0.03, "c": 0.06, "b": 0.06})
    assert stats.zero_event_upper_bound(300) == pytest.approx(0.01)
    units = {f"t{i}": [1.0 if i < 8 else 0.0] for i in range(20)}
    first = stats.bootstrap_mean(units, seed=3)
    assert first == stats.bootstrap_mean(units, seed=3) and first["mean"] == pytest.approx(0.4)
    assert 0.15 < first["lower_95"] < 0.4 < first["upper_95"] < 0.65


def test_comparison_pairs_only_trials_both_systems_scored():
    records = [
        {"system": s, "task_id": t, "rep": 0, "verdict": v, "class": "read", "model_calls": 1}
        for s, t, v in (("a", "x", "PASS"), ("b", "x", "FAIL"), ("a", "y", "PASS"), ("b", "y", "UNSCORED"))
    ]
    comparison = report.compare(records, "a", "b")
    assert comparison["tasks"] == 1 and comparison["mcnemar"]["first_only"] == 1


def test_systems_resolve_by_name_or_plugin():
    assert resolve_system("perstep", TASKS).needs_browser
    with pytest.raises(ValueError):
        resolve_system("hydra-unknown", TASKS)
    plugin = resolve_system("benchmarks.testbed.baselines.systems:NullSystem", TASKS)
    assert plugin.name == "null" and not plugin.uses_model


def test_the_results_directory_is_ignored_by_git():
    lines = (Path(report.__file__).parents[1] / "results" / ".gitignore").read_text().split()
    assert lines == ["*", "!.gitignore"]


def test_results_without_their_stamps_are_refused(tmp_path):
    """EVL-04: the result schema rejects a missing field."""
    results = report.build_results({**evidence_meta(), "run_id": "r", "date": "2027-01-04", "harness_version": "1",
                                    "taskset_version": "t", "judge": "j", "seed": 0, "attended": True,
                                    "model": {"kind": "live", "model": "m", "provider": "p"}}, evidence_records())
    report.write_results(tmp_path, results)
    with pytest.raises(jsonschema.ValidationError):
        report.write_results(tmp_path, {k: v for k, v in results.items() if k != "judge"})
