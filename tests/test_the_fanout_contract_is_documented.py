"""A capability nobody is told about is not delivered.

Fan-out changes what a run RETURNS: `answer` composed across hosts,
`destinations` plural, `steps` totalled, and a `route_plan.failed_destinations`
list that can be non-empty on a run reported as `completed`. A driver or host
that does not know this does one of two harmful things, both observed before the
contract existed:

  * chases the other sources itself, duplicating a sibling sub-run's work at its
    own budget; or
  * replies UNKNOWN because one part of a multi-part goal is absent from its
    page -- discarding the part it DID answer.

Three surfaces have to carry it, because three different readers exist: the
in-loop driver (doctrine, spliced into every decision), a host harness driving
MCP (SKILL.md), and a client reading the tool schema (the hydra_run
description). This pins all three so the contract cannot rot out of one of them.
"""
from __future__ import annotations

import pathlib

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _doctrine() -> str:
    from hydra_aci.config import load_doctrine_text

    return load_doctrine_text().lower()


def _skill() -> str:
    return (
        _ROOT / "claude-plugin" / "skills" / "hydra-operator" / "SKILL.md"
    ).read_text(encoding="utf-8").lower()


def _hydra_run_tool() -> dict:
    """`static_tools` is an instance method, so the engine must be built."""
    from hydra_aci.mcp_engine import RealtimeMCPEngine
    from hydra_aci.sdk import HydraSDK

    for tool in RealtimeMCPEngine(sdk=HydraSDK()).static_tools():
        if tool.get("name") == "hydra_run":
            return tool
    raise AssertionError("hydra_run is not in the MCP tool list")


def _run_tool_description() -> str:
    for tool in [_hydra_run_tool()]:
        if tool.get("name") == "hydra_run":
            return str(tool.get("description") or "").lower()
    raise AssertionError("hydra_run is not in the MCP tool list")


def test_the_driver_is_told_a_sub_run_is_scoped_to_one_source():
    """Without this the sub-run chases sources a sibling already owns."""
    text = _doctrine()
    assert "sub-run" in text
    assert "this site alone" in text or "one site" in text


def test_the_driver_is_told_a_partial_answer_is_correct():
    """The failure this prevents: UNKNOWN because one part is missing."""
    text = _doctrine()
    assert "correct" in text and "unknown" in text


@pytest.mark.parametrize(
    "phrase",
    [
        "fan",                    # the mechanism is named
        "failed_destinations",    # the key a host must check
        "destinations",           # plural result
        "max_steps",              # per sub-run
        "wall_budget_seconds",    # shared, not per sub-run
        "partial",                # a partial answer is a real answer
    ],
)
def test_the_host_skill_documents_the_merged_result(phrase):
    assert phrase in _skill(), (
        f"SKILL.md never mentions {phrase!r}; a host harness reading only this "
        "file cannot interpret a fan-out result"
    )


@pytest.mark.parametrize(
    "phrase", ["fan", "destinations", "failed_destinations", "partial"]
)
def test_the_mcp_tool_schema_documents_it_too(phrase):
    """A client that reads only the tool list still has to know."""
    assert phrase in _run_tool_description()


def test_naming_a_target_is_documented_as_opting_out():
    """An explicit destination always runs alone -- callers must be able to
    rely on that to get single-destination behaviour deliberately."""
    tool = _hydra_run_tool()
    target_doc = str(
        ((tool.get("inputSchema") or {}).get("properties") or {})
        .get("target", {})
        .get("description", "")
    ).lower()
    assert "fan" in target_doc or "on its own" in target_doc
