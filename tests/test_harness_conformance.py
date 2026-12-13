"""Tier-1 harness conformance + compatibility-matrix rendering contracts.

Task 15 gaps closed here (see the task grounding for the full gap list):

* gap 4 — Tier-1 conformance tied to the release artifact: every tier-1
  harness (``scripts.render_compatibility_matrix.harness_tiers``) must
  complete ``hydra_aci.harness.verify_harness``'s real MCP smoke — install,
  execute, realtime progress, session, resources, dynamic tools — against a
  fake-but-protocol-faithful stdio MCP server. This reuses the exact fixture
  writers ``tests/test_harness_broker.py`` already exercises
  ``verify_harness`` against (``_write_fake_mcp_server`` /
  ``_write_fake_realtime_mcp_server``); no network, no external client, no
  hand-typed "it works" assertion.
* gap 2 (renderer half) — the resulting ``verify_harness`` report dicts feed
  straight into ``build_compatibility_matrix`` so the compatibility matrix
  is always evidence-derived, never fabricated.

TDD contract for the renderer (``scripts/render_compatibility_matrix.py``):
with no evidence every cell renders UNKNOWN; with real evidence (either a
synthetic dict or the real Tier-1 conformance run below) it renders a real
status, and it is *impossible* for a harness absent from the evidence dict to
render anything other than UNKNOWN.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from hydra_aci.harness import SUPPORTED_HARNESSES, verify_harness
from scripts.render_compatibility_matrix import (
    CAPABILITIES,
    PASS,
    UNKNOWN,
    DEFAULT_HARNESS_TIERS,
    build_compatibility_matrix,
    harness_tiers,
    render_json,
    render_markdown,
)
from tests.test_harness_broker import (
    _write_fake_mcp_server,
    _write_fake_realtime_mcp_server,
)

TIER_1_HARNESSES = sorted(name for name, tier in harness_tiers().items() if tier == "tier-1")

_SMOKE_TARGET = "http://127.0.0.1/hydra-conformance"


def _write_harness_config(harness: str, directory: Path, command: str, args: List[str]) -> Path:
    """Write a minimal, format-correct config declaring the ``hydra`` MCP
    server for ``harness``, pointing at a local fixture script — mirrors the
    config shapes ``tests/test_harness_broker.py`` already builds and
    ``hydra_aci.harness._configured_server`` already parses for each format.
    """
    directory.mkdir(parents=True, exist_ok=True)
    if harness == "codex":
        config = directory / "config.toml"
        config.write_text(
            "[mcp_servers.hydra]\n"
            f"command = {json.dumps(command)}\n"
            f"args = {json.dumps(args)}\n",
            encoding="utf-8",
        )
        return config
    config = directory / ".mcp.json"
    config.write_text(
        json.dumps({"mcpServers": {"hydra": {"command": command, "args": args}}}),
        encoding="utf-8",
    )
    return config


def _tier1_reports(harness: str, root: Path) -> Dict[str, Any]:
    """Run verify_harness's real smoke for ``harness`` against hermetic fake
    stdio MCP servers, hitting every Tier-1 capability:
    mcp-install/execute-smoke/realtime-progress (one report) and
    session/resources/dynamic-tools (a second report, since the fixture
    scripts split those code paths exactly as test_harness_broker.py does).
    """
    root.mkdir(parents=True, exist_ok=True)
    execute_script = root / "execute_fixture.py"
    _write_fake_mcp_server(execute_script, realtime=True, phase_progress=True)
    execute_config = _write_harness_config(
        harness, root / "execute", sys.executable, [str(execute_script)]
    )

    session_script = root / "session_fixture.py"
    _write_fake_realtime_mcp_server(session_script)
    session_config = _write_harness_config(
        harness, root / "session", sys.executable, [str(session_script)]
    )

    execute_report = verify_harness(
        harness,
        config_path=execute_config,
        execute_smoke=True,
        realtime_smoke=True,
        smoke_target=_SMOKE_TARGET,
        smoke_goal="hydra conformance smoke",
    )
    session_report = verify_harness(
        harness,
        config_path=session_config,
        session_smoke=True,
        smoke_target=_SMOKE_TARGET,
    )
    return {"execute_report": execute_report, "session_report": session_report}


@pytest.fixture(scope="module")
def tier1_evidence(tmp_path_factory) -> Dict[str, Any]:
    root = tmp_path_factory.mktemp("hydra-tier1-conformance")
    return {
        "harnesses": {
            harness: _tier1_reports(harness, root / harness)
            for harness in TIER_1_HARNESSES
        }
    }


def test_tier1_classification_is_a_subset_of_supported_harnesses():
    assert TIER_1_HARNESSES, "no harness is classified tier-1"
    assert set(TIER_1_HARNESSES) <= SUPPORTED_HARNESSES
    # hydra_aci.harness now carries the authoritative tier metadata
    # (HARNESS_TIERS, Dict[str, int]); harness_tiers() must be reading and
    # translating it (never silently falling back to the renderer's
    # provisional DEFAULT_HARNESS_TIERS now that the real mapping exists).
    from hydra_aci.harness import HARNESS_TIERS

    assert harness_tiers() == {
        name: f"tier-{tier}" for name, tier in HARNESS_TIERS.items()
    }
    assert harness_tiers() != DEFAULT_HARNESS_TIERS


def test_codex_install_repairs_stale_module_and_preserves_unrelated_toml(tmp_path):
    from hydra_aci.harness import install_harness

    config = tmp_path / "config.toml"
    unrelated = (
        '[mcp_servers.other]\ncommand = "node"\nargs = ["server.js"]\n\n'
        '[features]\nplugins = true\n\n'
        '[projects."D:/work"]\ntrust_level = "trusted"\n'
    )
    config.write_text(
        unrelated
        + '\n[mcp_servers.hydra]\ncommand = "python"\n'
        + 'args = ["-m", "hydra.mcp_server"]\n',
        encoding="utf-8",
    )

    result = install_harness("codex", config_path=config)
    repaired = config.read_text(encoding="utf-8")

    assert result.changed is True
    assert "hydra.mcp_server" not in repaired
    assert "hydra_aci.mcp_server" in repaired
    for line in unrelated.splitlines():
        if line:
            assert line in repaired


@pytest.mark.parametrize("harness", TIER_1_HARNESSES)
def test_tier1_harness_completes_execute_and_realtime_smoke(harness, tmp_path):
    script = tmp_path / "fixture.py"
    _write_fake_mcp_server(script, realtime=True, phase_progress=True)
    config = _write_harness_config(harness, tmp_path, sys.executable, [str(script)])

    report = verify_harness(
        harness,
        config_path=config,
        execute_smoke=True,
        realtime_smoke=True,
        smoke_target=_SMOKE_TARGET,
        smoke_goal="hydra conformance smoke",
    )

    assert report["ok"] is True, report["checks"]
    assert report["checks"]["hydra_execute_smoke"]["ok"] is True
    assert report["checks"]["mcp_realtime_smoke"]["ok"] is True
    assert report["realtime_smoke"]["phase_progress_received"] is True


@pytest.mark.parametrize("harness", TIER_1_HARNESSES)
def test_tier1_harness_completes_session_smoke_with_resources_and_dynamic_tools(harness, tmp_path):
    script = tmp_path / "fixture.py"
    _write_fake_realtime_mcp_server(script)
    config = _write_harness_config(harness, tmp_path, sys.executable, [str(script)])

    report = verify_harness(
        harness,
        config_path=config,
        session_smoke=True,
        smoke_target=_SMOKE_TARGET,
    )

    assert report["ok"] is True, report["checks"]
    assert report["checks"]["mcp_session_smoke"]["ok"] is True
    session_smoke = report["session_smoke"]
    assert session_smoke["resource_read"]["ok"] is True
    assert session_smoke["capability_read"]["ok"] is True
    assert session_smoke["resource_subscribe"]["ok"] is True
    assert session_smoke["dynamic_tool_count"] > 0
    assert session_smoke["dynamic_tool_call"]["ok"] is True


def test_compatibility_matrix_is_unknown_with_no_evidence():
    matrix = build_compatibility_matrix(evidence={}, harnesses=["cursor", "codex"])

    assert matrix == {
        "cursor": {capability: UNKNOWN for capability in CAPABILITIES},
        "codex": {capability: UNKNOWN for capability in CAPABILITIES},
    }


def test_compatibility_matrix_only_reports_pass_for_harnesses_with_evidence():
    """A harness present in the requested set but absent from the evidence
    dict must never inherit another harness's status."""
    synthetic_report = {
        "checks": {
            "config_exists": {"ok": True},
            "hydra_configured": {"ok": True},
            "command_present": {"ok": True},
            "process_started": {"ok": True},
            "process_exit": {"ok": True},
            "initialize": {"ok": True},
            "tools_list": {"ok": True},
            "required_tools": {"ok": True},
            "hydra_execute_smoke": {"ok": True},
        },
        "realtime_smoke": None,
    }
    evidence = {"harnesses": {"cursor": {"execute_report": synthetic_report}}}

    matrix = build_compatibility_matrix(evidence=evidence, harnesses=["cursor", "codex"])

    assert matrix["cursor"]["mcp-install"] == PASS
    assert matrix["cursor"]["execute-smoke"] == PASS
    assert matrix["cursor"]["session"] == UNKNOWN
    assert matrix["codex"] == {capability: UNKNOWN for capability in CAPABILITIES}


def test_compatibility_matrix_reflects_real_tier1_conformance_evidence(tier1_evidence):
    matrix = build_compatibility_matrix(evidence=tier1_evidence, harnesses=TIER_1_HARNESSES)

    for harness in TIER_1_HARNESSES:
        for capability in CAPABILITIES:
            assert matrix[harness][capability] == PASS, (
                f"{harness}/{capability} did not render PASS from real "
                f"verify_harness evidence: {matrix[harness]}"
            )


def test_render_markdown_never_fabricates_a_status_without_evidence():
    matrix = build_compatibility_matrix(evidence={}, harnesses=sorted(SUPPORTED_HARNESSES))

    rendered = render_markdown(matrix)
    table_rows = [line for line in rendered.splitlines() if line.startswith("| ")][1:]

    assert not any("PASS" in row or "PARTIAL" in row for row in table_rows)
    for harness in SUPPORTED_HARNESSES:
        assert harness in rendered
    assert sum(row.count(UNKNOWN) for row in table_rows) == len(SUPPORTED_HARNESSES) * len(CAPABILITIES)


def test_render_markdown_reports_real_pass_status_from_tier1_evidence(tier1_evidence):
    matrix = build_compatibility_matrix(evidence=tier1_evidence, harnesses=TIER_1_HARNESSES)

    rendered = render_markdown(matrix)
    table_rows = [line for line in rendered.splitlines() if line.startswith("| ")][1:]

    for harness in TIER_1_HARNESSES:
        assert harness in rendered
    assert all("tier-1" in row for row in table_rows)
    assert not any(UNKNOWN in row for row in table_rows)
    assert sum(row.count(PASS) for row in table_rows) == len(TIER_1_HARNESSES) * len(CAPABILITIES)


def test_render_json_mirrors_markdown_statuses(tier1_evidence):
    matrix = build_compatibility_matrix(evidence=tier1_evidence, harnesses=TIER_1_HARNESSES)

    payload = json.loads(render_json(matrix))

    assert payload["capabilities"] == CAPABILITIES
    for harness in TIER_1_HARNESSES:
        entry = payload["harnesses"][harness]
        assert entry["tier"] == "tier-1"
        assert all(status == PASS for status in entry["capabilities"].values())


def test_docs_compatibility_matches_the_no_evidence_render():
    """docs/compatibility.md is checked in as the current honest state: no
    ``benchmarks/results/harness_conformance.json`` evidence artifact is
    committed yet, so every cell must be UNKNOWN — and the checked-in file
    must not silently drift from what the renderer actually produces today.
    """
    from scripts.render_compatibility_matrix import REPO_ROOT

    doc_path = REPO_ROOT / "docs" / "compatibility.md"
    matrix = build_compatibility_matrix(evidence={})
    expected = render_markdown(matrix)

    assert doc_path.read_text(encoding="utf-8") == expected
