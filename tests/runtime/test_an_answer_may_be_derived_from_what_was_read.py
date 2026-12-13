"""Some answers have to be computed. They were forbidden twice over.

LIVE (2026-08-03), capability axis R08:

    goal   "My airline allows 23 kg of checked baggage and my suitcase weighs
            41.6 pounds. Look up the exact pound-to-kilogram conversion and tell
            me what it weighs in kilograms and whether I'm under the limit."
    result status="budget_exhausted", steps=4, answer = a raw page dump

The run FOUND the conversion factor. The answer -- 41.6 x 0.45359237 = 18.87 kg,
under the 23 kg limit -- is not printed on any page, and two mechanisms
independently forbade producing it:

1. The synthesis prompt says "Quote values verbatim from it. If the content does
   not answer the question, reply with exactly: UNKNOWN". A page carrying the
   FACTOR but not this suitcase's weight "does not answer the question", so
   UNKNOWN is the correct reply under that instruction -- and the deterministic
   fallback then returns the page verbatim.

2. `_answer_grounded_in_evidence` requires EVERY multi-digit number in the answer
   to appear in the retrieved evidence. So even a correct 18.87 would be
   rejected as a fabrication and downgraded.

This is not one scenario. It is every question whose answer must be computed from
retrieved values: unit conversion, totals, differences, percentages, "how much
cheaper", "how many days between", "what is the per-unit price".

The anti-fabrication guarantee must survive, and it does: a derived number is
accepted ONLY when the answer states inputs that are themselves in the evidence
AND the arithmetic actually checks out. A number invented from model knowledge
still fails, because nothing in the answer derives it.
"""
from __future__ import annotations

import importlib

import pytest

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


def _history(text: str) -> list[dict]:
    return [{"tool": "read_web_page", "success": True, "output": {"data": text}}]


EVIDENCE = (
    "Pounds to Kilograms conversion. 1 pound is equal to 0.45359237 kilograms. "
    "To convert, multiply the pound value by 0.45359237."
)


GOAL = (
    "My airline allows 23 kg of checked baggage and my suitcase weighs 41.6 "
    "pounds. Look up the pound-to-kilogram conversion and tell me what it "
    "weighs in kilograms and whether I am under the limit."
)


def test_a_value_computed_from_read_inputs_is_grounded():
    answer = (
        "41.6 lb x 0.45359237 = 18.87 kg, which is under the 23 kg limit."
    )
    assert orch._answer_grounded_in_evidence(answer, _history(EVIDENCE), GOAL) is True, (
        "a correctly derived value was rejected as a fabrication, so the run "
        "falls back to dumping the page it read"
    )


def test_an_invented_number_is_still_rejected():
    """The anti-fabrication guarantee must survive the relaxation."""
    answer = "Your suitcase weighs 31.4 kg."
    assert orch._answer_grounded_in_evidence(answer, _history(EVIDENCE), GOAL) is False


def test_a_wrong_derivation_is_rejected():
    """Stating inputs is not enough -- the arithmetic has to be right."""
    answer = "41.6 lb x 0.45359237 = 25.9 kg."
    assert orch._answer_grounded_in_evidence(answer, _history(EVIDENCE), GOAL) is False


def test_a_verbatim_answer_is_unaffected():
    assert orch._answer_grounded_in_evidence(
        "1 pound is 0.45359237 kilograms.", _history(EVIDENCE)
    ) is True


@pytest.mark.parametrize(
    "answer,evidence",
    [
        # a total
        ("12.50 + 7.25 = 19.75 total", "Item A costs 12.50 and item B costs 7.25"),
        # a difference
        ("899 - 749 = 150 cheaper on the second site", "Site A 899. Site B 749."),
        # a quotient
        ("240 / 12 = 20 per unit", "A box of 12 costs 240"),
    ],
)
def test_the_capability_is_not_specific_to_unit_conversion(answer, evidence):
    assert orch._answer_grounded_in_evidence(answer, _history(evidence)) is True


def _built_prompt(goal, monkeypatch):
    """The prompt the REAL synthesis path builds, captured at the model call.

    These two assertions used to read `inspect.getsource` of the synthesizer and
    grep the source text. That genre proves a string is PRESENT IN THE FILE, not
    that it reaches the model -- the same weakness let an unreachable dump guard
    look tested elsewhere in this suite. Executing the path and capturing the
    prompt costs one monkeypatch and proves the thing the docstrings claim.
    """
    import asyncio

    seen: list[str] = []

    async def _spy(prompt, **_kwargs):
        seen.append(prompt)
        return "captured"

    from hydra_aci import llm_policy

    monkeypatch.setattr(llm_policy, "async_call_llm", _spy)
    o = orch.RuntimeOrchestrator.__new__(orch.RuntimeOrchestrator)
    o.sdk = None
    asyncio.run(
        o._synthesize_answer_from_evidence(
            goal,
            [
                {
                    "ok": True,
                    "tool": "read_web_page",
                    "args": {"url": "https://example.org/x"},
                    "result": {"content": "A box of 12 costs 240 and weighs 41.6 pounds"},
                }
            ],
        )
    )
    assert seen, "synthesis never reached the model, so no prompt was built"
    return seen[0].lower()


def test_the_synthesis_prompt_permits_deriving_a_value(monkeypatch):
    """The prompt must not tell the model that computing is out of bounds."""
    lowered = _built_prompt("what is the price per unit?", monkeypatch)
    assert "derive" in lowered or "comput" in lowered or "calculat" in lowered, (
        "the synthesis prompt still says only 'quote values verbatim ... else "
        "UNKNOWN', so a question needing arithmetic can never be answered"
    )


def test_the_prompt_asks_for_a_partial_answer_rather_than_none(monkeypatch):
    """LIVE R01: a goal naming three projects fetched all three and answered
    NONE of them, because one part was not covered by what was read. A question
    with several parts must be answered as far as the evidence goes -- discarding
    two answerable parts because a third is missing is a worse outcome than an
    honest partial."""
    lowered = _built_prompt("what is the price per unit?", monkeypatch)
    assert "partial" in lowered or "every part" in lowered, (
        "the synthesis prompt still treats a multi-part question as all-or-nothing"
    )
    assert "no part" in lowered, (
        "UNKNOWN must be reserved for answering NO part, not any part"
    )
