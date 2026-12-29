"""A planning request never outgrows the model's context."""

from __future__ import annotations

import pytest

from hydra_aci.core.model.prompts import CHARS_PER_TOKEN, plan_prompt
from hydra_aci.core.ports import PlanRequest
from hydra_aci.core.schema import ConstraintLedger, OperationVerb

from plan_support import command


def test_the_prompt_keeps_the_best_ranked_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HYDRA_LLM_CTX", "8000")
    commands = tuple(command(f"shop.read_{i:03}", OperationVerb.GET, "product", [], {"type": "object"},
                             description="x " * 450) for i in range(120))
    prompt = plan_prompt(PlanRequest(goal="What is new?", capabilities=commands, inputs={}, page_summary="y" * 60_000,
                                     constraints=ConstraintLedger(), rejection=None, site="shop.example"))
    assert len(prompt.system) + len(prompt.variable) <= 5000 * CHARS_PER_TOKEN
    assert "read_000" in prompt.system and "read_119" not in prompt.system
