"""A fan-out's merge composes the sub-runs' ANSWERS -- it does not re-derive from scratch.

MEASURED 2026-09-02 (OB07, off-board suite, twice): a two-site goal -- Unicode's
character count from unicode.org, the TLD count from iana.org -- fanned out into
sub-runs that each reached a GROUNDED synthesized answer (four of them, 664-1211
chars, in the logged trail). The merge then ignored those answers, synthesized
over BOTH whole histories concatenated, got nothing, fell to
`_derive_multisource_answer`'s "From <url>: excerpt" juxtaposition, and the dump
guard refused that as an answer: 20-29 steps, 474-489 s, `no_answer_found` --
with both values sitting in the sub-runs' own answers.

Two grounded sentences ARE the composed answer to a two-part question. The merge
now composes over the sub-runs' answers first (synthesis over that short
evidence, else the sentences joined), and only a fan-out with no answered
sub-run re-derives from the merged histories as before.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")

GOAL = ("According to the Unicode Consortium's site, roughly how many characters does the current Unicode "
        "version define, and according to IANA how many top-level domains are in the root zone?")
UNI = "https://www.unicode.org/versions/latest/"
IANA = "https://www.iana.org/domains/root/db"


def _outcome(url: str, answer: str | None, *, status: str = "completed", content: str = "") -> dict:
    return {
        "status": status,
        "answer": answer,
        "results": [{"tool": "read_web_page", "success": True, "args": {"url": url}, "content": content or (answer or "")}],
        "trace": [{"tool": "read_web_page", "status": "completed", "args": {"url": url}}],
        "steps": 3,
        "browser_launched": False,
    }


def _orch(monkeypatch, synthesized):
    orch = orch_mod.RuntimeOrchestrator(HydraSDK())
    calls: list = []

    async def _synth(goal, history):
        calls.append([str(h.get("content") or "")[:60] for h in history])
        return synthesized

    monkeypatch.setattr(orch, "_synthesize_answer_from_evidence", _synth)
    return orch, calls


@pytest.mark.asyncio
async def test_two_answered_sub_runs_are_composed_from_their_answers(monkeypatch):
    orch, calls = _orch(monkeypatch, synthesized="Unicode 17.0 defines 159,801 characters, and IANA's root zone lists 1,595 top-level domains.")
    out = await orch._merge_sub_runs(GOAL, [UNI, IANA], [
        _outcome(UNI, "Unicode 17.0.0 defines a total of 159,801 characters (unicode.org)."),
        _outcome(IANA, "The IANA Root Zone Database lists 1,595 top-level domains (iana.org)."),
    ], None)
    assert "159,801" in out["answer"] and "1,595" in out["answer"]
    assert not out["answer"].startswith("From "), out["answer"]
    # synthesis saw the two ANSWERS as its evidence, not the two whole histories
    assert calls and all(len(h) == 2 for h in calls), calls


@pytest.mark.asyncio
async def test_when_synthesis_yields_nothing_the_answers_are_joined_not_excerpted(monkeypatch):
    orch, _ = _orch(monkeypatch, synthesized=None)
    a1 = "Unicode 17.0.0 defines a total of 159,801 characters (unicode.org)."
    a2 = "The IANA Root Zone Database lists 1,595 top-level domains (iana.org)."
    out = await orch._merge_sub_runs(GOAL, [UNI, IANA], [_outcome(UNI, a1), _outcome(IANA, a2)], None)
    assert out["answer"] == f"{a1} {a2}"
    assert "From " not in out["answer"]


@pytest.mark.asyncio
async def test_one_answered_sub_run_beside_a_failed_one_is_that_answer(monkeypatch):
    orch, _ = _orch(monkeypatch, synthesized=None)
    a2 = "The IANA Root Zone Database lists 1,595 top-level domains (iana.org)."
    out = await orch._merge_sub_runs(GOAL, [UNI, IANA], [
        _outcome(UNI, None, status="failed"), _outcome(IANA, a2),
    ], None)
    assert out["answer"] == a2
    assert out["route_plan"]["failed_destinations"][0]["url"] == UNI


@pytest.mark.asyncio
async def test_a_sub_runs_dump_shaped_answer_is_not_treated_as_an_answer(monkeypatch):
    orch, _ = _orch(monkeypatch, synthesized=None)
    dump = "From https://www.iana.org/domains/root/db: " + "| .aaa | generic | Row |\n" * 40
    out = await orch._merge_sub_runs(GOAL, [UNI, IANA], [
        _outcome(UNI, "Unicode 17.0.0 defines a total of 159,801 characters (unicode.org)."),
        _outcome(IANA, dump),
    ], None)
    assert out["answer"].startswith("Unicode 17.0.0 defines")
    assert "| .aaa |" not in out["answer"]


@pytest.mark.asyncio
async def test_no_answered_sub_run_still_re_derives_from_the_merged_evidence(monkeypatch):
    orch, calls = _orch(monkeypatch, synthesized="Composed from the merged evidence.")
    out = await orch._merge_sub_runs(GOAL, [UNI, IANA], [
        _outcome(UNI, None, content="Unicode 17.0.0 adds 4,803 characters for a total of 159,801 characters."),
        _outcome(IANA, "", content="The table has exactly 1595 rows."),
    ], None)
    assert out["answer"] == "Composed from the merged evidence."
    assert calls and len(calls[-1]) == 2  # the merged histories, as before
