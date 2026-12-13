"""
Render Hydra's harness compatibility matrix from real ``verify_harness``
evidence — never a hand-typed support claim.

Why this script exists
-----------------------
A harness support claim ("Hydra works with Cursor") is exactly the kind of
sentence that goes stale the moment ``verify_harness``'s smoke checks change
shape. This module mirrors ``scripts/render_claims.py``'s gating discipline
for the harness-compatibility surface: a cell in the matrix is
``PASS``/``PARTIAL``/``UNSUPPORTED`` *only* where a real ``verify_harness``
smoke result backs it, and :data:`UNKNOWN` everywhere else. There is no code
path in this module that can turn "no evidence" into a support claim.

Evidence shape
--------------
The evidence artifact (default ``benchmarks/results/harness_conformance.json``,
same "missing file -> {}" honesty as ``scripts/render_claims.load_evidence``)
is a dict shaped::

    {
      "harnesses": {
        "<harness>": {
          "install_report": <verify_harness() report, no smoke flags>,
          "execute_report": <verify_harness(execute_smoke=True, realtime_smoke=True) report>,
          "session_report": <verify_harness(session_smoke=True) report>
        },
        ...
      }
    }

Each ``*_report`` is exactly what ``hydra_aci.harness.verify_harness``
returns — this module never re-derives or guesses a check result, it only
reads the ``ok`` flags ``verify_harness`` already computed.

Capabilities
------------
``mcp-install``, ``execute-smoke``, ``session``, ``realtime-progress``,
``resources``, ``dynamic-tools`` — the same names Task 15's gap analysis
names, each backed by a specific subset of a ``verify_harness`` report.

Tiers
-----
``hydra_aci.harness`` does not (yet) carry tier metadata. If/when it grows a
``HARNESS_TIERS`` mapping, :func:`harness_tiers` prefers it automatically;
until then :data:`DEFAULT_HARNESS_TIERS` here is the single source of truth
for tier classification, and is documented in ``docs/compatibility.md`` so it
is never silently out of sync with what actually ships.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EVIDENCE_PATH = REPO_ROOT / "benchmarks" / "results" / "harness_conformance.json"
DEFAULT_DOC_PATH = REPO_ROOT / "docs" / "compatibility.md"

# Statuses a cell may render as. UNKNOWN is the only legal value when no
# evidence exists for that harness x capability pair.
PASS = "PASS"
PARTIAL = "PARTIAL"
UNSUPPORTED = "UNSUPPORTED"
UNKNOWN = "UNKNOWN"

CAPABILITIES: List[str] = [
    "mcp-install",
    "execute-smoke",
    "session",
    "realtime-progress",
    "resources",
    "dynamic-tools",
]

# Provisional tier classification (Task 15, gap 1). Tier-1 = primary surfaces
# that must fully conform (see tests/test_harness_conformance.py); tier-2 =
# supported, not yet held to the same conformance bar; tier-3 = best-effort.
DEFAULT_HARNESS_TIERS: Dict[str, str] = {
    "codex": "tier-1",
    "claude-code": "tier-1",
    "cursor": "tier-1",
    "cline": "tier-2",
    "windsurf": "tier-2",
    "gemini-cli": "tier-2",
    "antigravity": "tier-3",
    "opencode": "tier-3",
    "openclaw": "tier-3",
}


def harness_tiers() -> Dict[str, str]:
    """Return the harness->tier mapping, preferring the authoritative
    ``hydra_aci.harness.HARNESS_TIERS`` (Task 15's tier metadata landed there
    as ``Dict[str, int]``, e.g. ``{"codex": 1, ...}``). This function always
    renders the ``"tier-N"`` string form used throughout this module and its
    tests, translating the int form when the authoritative mapping is
    present, and falling back to :data:`DEFAULT_HARNESS_TIERS` only if
    ``hydra_aci.harness`` has no ``HARNESS_TIERS`` at all.
    """
    from hydra_aci import harness as harness_module

    override = getattr(harness_module, "HARNESS_TIERS", None)
    if isinstance(override, dict) and override:
        return {name: f"tier-{tier}" for name, tier in override.items()}
    return dict(DEFAULT_HARNESS_TIERS)


def all_harnesses() -> List[str]:
    """Every harness Hydra declares support for, sorted for stable output."""
    from hydra_aci.harness import SUPPORTED_HARNESSES

    return sorted(SUPPORTED_HARNESSES)


def load_evidence(artifact_path: Path = DEFAULT_EVIDENCE_PATH) -> Dict[str, Any]:
    """Load a harness-conformance evidence artifact.

    A missing artifact is "no evidence yet" (an empty dict), not an error —
    a fresh checkout with no conformance run recorded must still render every
    cell as the honest :data:`UNKNOWN` placeholder.
    """
    if not artifact_path.exists():
        return {}
    return json.loads(artifact_path.read_text(encoding="utf-8"))


def _status_from_flags(flags: List[Optional[bool]]) -> str:
    """Fold a list of optional booleans (``None`` = "not measured") into a
    single honest status. Never returns PASS/PARTIAL/UNSUPPORTED unless at
    least one flag carries real evidence.
    """
    known = [flag for flag in flags if isinstance(flag, bool)]
    if not known:
        return UNKNOWN
    if all(known):
        return PASS
    if any(known):
        return PARTIAL
    return UNSUPPORTED


def _check_ok(report: Any, check_name: str) -> Optional[bool]:
    if not isinstance(report, dict):
        return None
    checks = report.get("checks")
    if not isinstance(checks, dict):
        return None
    check = checks.get(check_name)
    if not isinstance(check, dict):
        return None
    ok = check.get("ok")
    return ok if isinstance(ok, bool) else None


def _capability_status(capability: str, harness_evidence: Dict[str, Any]) -> str:
    install_report = harness_evidence.get("install_report")
    execute_report = harness_evidence.get("execute_report")
    session_report = harness_evidence.get("session_report")

    if capability == "mcp-install":
        report = install_report if isinstance(install_report, dict) else (
            execute_report if isinstance(execute_report, dict) else session_report
        )
        flags = [
            _check_ok(report, name)
            for name in (
                "config_exists",
                "hydra_configured",
                "command_present",
                "process_started",
                "process_exit",
                "initialize",
                "tools_list",
                "required_tools",
            )
        ]
        return _status_from_flags(flags)

    if capability == "execute-smoke":
        return _status_from_flags([_check_ok(execute_report, "hydra_execute_smoke")])

    if capability == "realtime-progress":
        realtime_smoke = execute_report.get("realtime_smoke") if isinstance(execute_report, dict) else None
        phase_flag = (
            realtime_smoke.get("phase_progress_received")
            if isinstance(realtime_smoke, dict)
            else None
        )
        return _status_from_flags([
            _check_ok(execute_report, "mcp_realtime_smoke"),
            phase_flag if isinstance(phase_flag, bool) else None,
        ])

    if capability == "session":
        return _status_from_flags([_check_ok(session_report, "mcp_session_smoke")])

    if capability == "resources":
        session_smoke = session_report.get("session_smoke") if isinstance(session_report, dict) else None
        if not isinstance(session_smoke, dict):
            return UNKNOWN
        flags = []
        for key in ("resource_read", "capability_read", "resource_subscribe"):
            entry = session_smoke.get(key)
            flags.append(entry.get("ok") if isinstance(entry, dict) and isinstance(entry.get("ok"), bool) else None)
        return _status_from_flags(flags)

    if capability == "dynamic-tools":
        session_smoke = session_report.get("session_smoke") if isinstance(session_report, dict) else None
        if not isinstance(session_smoke, dict):
            return UNKNOWN
        dynamic_tool_call = session_smoke.get("dynamic_tool_call")
        call_ok = (
            dynamic_tool_call.get("ok")
            if isinstance(dynamic_tool_call, dict) and isinstance(dynamic_tool_call.get("ok"), bool)
            else None
        )
        count = session_smoke.get("dynamic_tool_count")
        count_ok = (count > 0) if isinstance(count, int) else None
        return _status_from_flags([call_ok, count_ok])

    return UNKNOWN


def build_compatibility_matrix(
    evidence: Optional[Dict[str, Any]] = None,
    harnesses: Optional[List[str]] = None,
) -> Dict[str, Dict[str, str]]:
    """Map harness x capability -> PASS/PARTIAL/UNSUPPORTED/UNKNOWN.

    Derives the matrix from ``evidence`` (loaded from
    :data:`DEFAULT_EVIDENCE_PATH` when ``evidence`` is ``None``) -- a harness
    with no recorded ``verify_harness`` report renders every capability as
    :data:`UNKNOWN`, never a guessed status.

    Note: ``hydra_aci.harness`` has since grown its own
    ``build_compatibility_matrix``, but it takes a single merged
    ``verify_harness`` report per harness (param ``results``) with
    underscore-spelled capability keys (``mcp_install``, ...), whereas this
    renderer's evidence artifact keeps the install/execute/session smoke
    runs as separate reports (see the module docstring) and exposes
    hyphenated capability names to match Task 15's public matrix contract.
    The two are deliberately independent, evidence-only implementations of
    the same honesty contract rather than one delegating to the other with a
    shape it does not actually produce.
    """
    if evidence is None:
        evidence = load_evidence()
    target_harnesses = harnesses if harnesses is not None else all_harnesses()
    harness_evidence_map = evidence.get("harnesses") if isinstance(evidence, dict) else None
    harness_evidence_map = harness_evidence_map if isinstance(harness_evidence_map, dict) else {}

    matrix: Dict[str, Dict[str, str]] = {}
    for name in target_harnesses:
        harness_evidence = harness_evidence_map.get(name)
        harness_evidence = harness_evidence if isinstance(harness_evidence, dict) else {}
        matrix[name] = {
            capability: _capability_status(capability, harness_evidence)
            for capability in CAPABILITIES
        }
    return matrix


def render_markdown(matrix: Dict[str, Dict[str, str]], tiers: Optional[Dict[str, str]] = None) -> str:
    """Render ``matrix`` as a markdown table, honestly."""
    tiers = tiers if tiers is not None else harness_tiers()
    header = ["Harness", "Tier"] + CAPABILITIES
    lines = [
        "# Hydra Harness Compatibility Matrix",
        "",
        "Rendered by `scripts/render_compatibility_matrix.py` from real "
        "`verify_harness` smoke evidence — never a hand-typed support claim. "
        "A cell is `PASS` / `PARTIAL` / `UNSUPPORTED` only where a "
        "conformance run measured it; every other cell is honestly "
        "`UNKNOWN`. Regenerate with "
        "`python -m scripts.render_compatibility_matrix`.",
        "",
        "| " + " | ".join(header) + " |",
        "|" + "|".join(["---"] * len(header)) + "|",
    ]
    for name in sorted(matrix):
        tier = tiers.get(name, "unranked")
        row = [name, tier] + [matrix[name].get(capability, UNKNOWN) for capability in CAPABILITIES]
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    return "\n".join(lines)


def render_json(matrix: Dict[str, Dict[str, str]], tiers: Optional[Dict[str, str]] = None) -> str:
    """Render ``matrix`` as JSON, honestly (same statuses as the markdown table)."""
    tiers = tiers if tiers is not None else harness_tiers()
    payload = {
        "capabilities": CAPABILITIES,
        "harnesses": {
            name: {"tier": tiers.get(name, "unranked"), "capabilities": matrix[name]}
            for name in sorted(matrix)
        },
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint: ``python -m scripts.render_compatibility_matrix``.

    Writes the rendered markdown matrix to ``--out`` (default
    ``docs/compatibility.md``), or prints markdown/JSON to stdout with
    ``--stdout``/``--json``.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_DOC_PATH)
    parser.add_argument("--stdout", action="store_true", help="print instead of writing --out")
    parser.add_argument("--json", action="store_true", help="render JSON instead of markdown")
    args = parser.parse_args(argv)

    evidence = load_evidence(args.evidence)
    matrix = build_compatibility_matrix(evidence=evidence)
    rendered = render_json(matrix) if args.json else render_markdown(matrix)

    if args.stdout:
        print(rendered)
    else:
        args.out.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
