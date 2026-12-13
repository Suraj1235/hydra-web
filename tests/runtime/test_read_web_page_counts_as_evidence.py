"""A read_web_page result must count as evidence, or answers become page dumps.

Live, ordinary value questions returned RAW PAGE DUMPS with the answer sitting in
the text: "latest version of requests" returned raw GitHub releases JSON, "current
temperature in Hyderabad" returned the whole BBC weather page, and a
compare-across-platforms flight goal returned a flightconnections schedule page.

Cause: three evidence walkers in runtime/orchestrator.py resolve a history entry's
payload, and only ONE of them is complete. `_derive_answer_from_evidence` falls back
to `payload = entry` for "a result whose evidence sits at the ENTRY's top level
(e.g. the read_web_page dispatch returns {content, url, ...} directly, not wrapped
under 'result')". `_answer_grounded_in_evidence` and
`_synthesize_answer_from_evidence` stop at output/result.

A read_web_page entry carries neither key, so for those two the evidence is EMPTY:
synthesis finds nothing to compose from and returns None, and the terminal rung
emits the whole retrieved page instead. Every external source a run reads is
invisible to grounding and synthesis.
"""
from __future__ import annotations

import importlib

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


def _read_entry(content: str) -> dict:
    """Exactly the shape action_executor's read_web_page dispatch produces."""
    return {
        "tool": "read_web_page",
        "executed": True,
        "step": 1,
        "args": {"url": "https://example.test/x"},
        "success": True,
        "details": "read 1 page",
        "content": content,
        "url": "https://example.test/x",
    }


def test_synthesis_can_see_a_read_web_page_result():
    parts = orch._collect_synthesis_evidence([_read_entry("The latest version is 2.32.3.")])
    joined = " ".join(text for _, text in parts)
    assert "2.32.3" in joined, (
        "read_web_page content was invisible to synthesis, so a value goal "
        f"falls back to dumping the whole page: {parts!r}"
    )


def test_grounding_accepts_a_value_read_from_a_read_web_page_result():
    history = [_read_entry("Current temperature in Hyderabad is 39 degrees.")]
    assert orch._answer_grounded_in_evidence("It is 39 degrees.", history) is True


def test_a_wrapped_result_entry_still_works():
    """The existing output/result shapes must keep working."""
    wrapped = {"tool": "x", "success": True, "result": {"content": "value 2.32.3 here"}}
    assert "2.32.3" in " ".join(t for _, t in orch._collect_synthesis_evidence([wrapped]))
    outputs = {"tool": "x", "success": True, "output": {"content": "value 2.32.3 here"}}
    assert "2.32.3" in " ".join(t for _, t in orch._collect_synthesis_evidence([outputs]))


def test_a_failed_read_is_still_ignored():
    bad = _read_entry("nonsense")
    bad["success"] = False
    assert orch._collect_synthesis_evidence([bad]) == []


def test_an_ungrounded_answer_is_still_rejected():
    """The fix must not turn grounding into a rubber stamp."""
    history = [_read_entry("Current temperature in Hyderabad is 39 degrees.")]
    assert orch._answer_grounded_in_evidence("It is 71 degrees.", history) is False
