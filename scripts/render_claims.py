"""
Render benchmark claims from a claims manifest + a measured evidence artifact.

Why this script exists
-----------------------
Public claims (README/docs sentences with a benchmark number in them) must
never be hand-typed from memory — that is exactly how a stale or fabricated
number survives a refactor. ``benchmarks/claims.json`` (schema:
``benchmarks/claims.schema.json``) declares each claim's text template and
the evidence gate it requires; this script is the only code path allowed to
turn a claim into rendered text, and it must refuse (return an honest
placeholder) rather than guess when the gate is not satisfied.

Track C Wave 3 fills in the Wave 0 stub. ``gate_is_satisfied`` checks, in
order: (1) the run(s) referenced by the claim's evidence artifact carry
``competitive_evidence: true`` when required (a dry-run artifact can never
satisfy a competitive-evidence claim), (2) the run recorded at least
``min_k`` independent attempts (read from
``evidence_package.statistics_summary.min_n_observed`` — the real floor
:func:`benchmarks.harness.runner._build_statistics_summary` measured, never
an assumed constant), (3) the claim's ``requires.gate`` dotted path resolves
to a truthy value, and (4) if ``requires.ci_excludes_zero`` is set, the
resolved source value's ``ci_excludes_zero`` field (when present) is
explicitly ``True``. Any missing/unresolvable evidence at any step is
treated as "gate not satisfied" — never as a pass.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import jsonschema

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLAIMS_PATH = REPO_ROOT / "benchmarks" / "claims.json"
DEFAULT_SCHEMA_PATH = REPO_ROOT / "benchmarks" / "claims.schema.json"

# Placeholder emitted for any claim whose `requires` gate is not satisfied.
# Never interpolate partial/guessed numbers into this string.
UNGATED_PLACEHOLDER = "[benchmark evidence pending — not a measured statistic]"

# Minimum independent attempts a run must have recorded before ANY claim can
# be considered backed, read from the evidence package's statistics summary
# (benchmarks.harness.runner._build_statistics_summary). A missing/None value
# means the artifact was never run with repeated attempts (e.g. runs=1 or
# dry-run) and can satisfy no claim requiring min_k > 1.
_STATISTICS_MIN_K_PATH = "evidence_package.statistics_summary.min_n_observed"


def load_claims(claims_path: Path = DEFAULT_CLAIMS_PATH) -> List[Dict[str, Any]]:
    """Load and schema-validate claim entries from ``claims_path``.

    Validates against ``benchmarks/claims.schema.json`` before returning; an
    invalid manifest raises ``jsonschema.ValidationError`` rather than
    silently rendering nothing.
    """
    schema = json.loads(DEFAULT_SCHEMA_PATH.read_text(encoding="utf-8"))
    claims = json.loads(claims_path.read_text(encoding="utf-8"))
    jsonschema.validate(instance=claims, schema=schema)
    return claims


def load_evidence(artifact_path: Path) -> Dict[str, Any]:
    """Load a JSON evidence artifact (e.g. benchmarks/results/latest.json)
    referenced by a claim's ``source.artifact``.

    A missing artifact is treated as "no evidence yet" (an empty dict) rather
    than an error — a fresh checkout with no benchmark run yet must still be
    able to render every claim as the honest placeholder.
    """
    if not artifact_path.exists():
        return {}
    return json.loads(artifact_path.read_text(encoding="utf-8"))


def _resolve_json_path(payload: Dict[str, Any], json_path: str) -> Any:
    """Resolve a dotted ``json_path`` (e.g. 'live_readiness.blockers') against
    a loaded evidence payload. Dotted segments that are all digits index into
    a list (e.g. ``"runs.0.web_usability"``). Raises ``KeyError``/``TypeError``/
    ``IndexError`` on a missing or non-traversable path rather than returning
    a silent default.
    """
    current: Any = payload
    for segment in json_path.split("."):
        if isinstance(current, list):
            if not segment.lstrip("-").isdigit():
                raise TypeError(
                    f"expected a list index at segment {segment!r} of path {json_path!r}"
                )
            current = current[int(segment)]
        elif isinstance(current, dict):
            current = current[segment]
        else:
            raise TypeError(
                f"cannot traverse into {type(current).__name__} at segment "
                f"{segment!r} of path {json_path!r}"
            )
    return current


def gate_is_satisfied(claim: Dict[str, Any], evidence: Dict[str, Any]) -> bool:
    """Evaluate ``claim["requires"]`` against ``evidence``.

    Checks, in order: (1) ``competitive_evidence`` flag on the relevant
    run(s), (2) ``min_k`` against the run's recorded independent-attempt
    floor, (3) the dotted ``gate`` path is truthy, (4) if ``ci_excludes_zero``
    is set, that the resolved source value's own ``ci_excludes_zero`` field
    (when present) is explicitly ``True``. All must hold; any
    missing/unavailable evidence counts as "gate not satisfied", never as a
    pass.
    """
    requires = claim["requires"]
    try:
        if requires.get("competitive_evidence") and evidence.get("competitive_evidence") is not True:
            return False

        min_k = requires.get("min_k", 1)
        try:
            observed_k = _resolve_json_path(evidence, _STATISTICS_MIN_K_PATH)
        except (KeyError, TypeError, IndexError):
            observed_k = None
        if not isinstance(observed_k, int) or observed_k < min_k:
            return False

        gate_value = _resolve_json_path(evidence, requires["gate"])
        if not gate_value:
            return False

        if requires.get("ci_excludes_zero"):
            source_value = _resolve_json_path(evidence, claim["source"]["json_path"])
            if isinstance(source_value, dict) and "ci_excludes_zero" in source_value:
                if source_value["ci_excludes_zero"] is not True:
                    return False
    except (KeyError, TypeError, IndexError):
        return False
    return True


def evaluate_claim(claim: Dict[str, Any], evidence: Dict[str, Any]) -> str:
    """Return the rendered claim text if its gate is satisfied by
    ``evidence``, else :data:`UNGATED_PLACEHOLDER`. Never fabricates a
    number and never partially fills ``text_template``.
    """
    if not gate_is_satisfied(claim, evidence):
        return UNGATED_PLACEHOLDER

    try:
        value = _resolve_json_path(evidence, claim["source"]["json_path"])
    except (KeyError, TypeError, IndexError):
        return UNGATED_PLACEHOLDER

    try:
        if isinstance(value, dict):
            return claim["text_template"].format(**value)
        return claim["text_template"].format(value=value)
    except (KeyError, IndexError, ValueError):
        # A satisfied gate whose source value doesn't carry every field the
        # template references is still "not backed enough to render" — never
        # a partially-filled string.
        return UNGATED_PLACEHOLDER


def render_all(
    claims_path: Path = DEFAULT_CLAIMS_PATH,
    artifact_root: Path = REPO_ROOT,
) -> Dict[str, str]:
    """Render every claim in ``claims_path``, keyed by claim ``id``."""
    claims = load_claims(claims_path)
    evidence_cache: Dict[str, Dict[str, Any]] = {}
    rendered: Dict[str, str] = {}
    for claim in claims:
        artifact_rel = claim["source"]["artifact"]
        if artifact_rel not in evidence_cache:
            evidence_cache[artifact_rel] = load_evidence(artifact_root / artifact_rel)
        rendered[claim["id"]] = evaluate_claim(claim, evidence_cache[artifact_rel])
    return rendered


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint: ``python -m scripts.render_claims [--claim ID]``.

    Prints each rendered claim (or the ungated placeholder) to stdout, one
    per line as ``<id>: <text>``. Returns a nonzero exit code if any
    requested claim id does not exist in the manifest.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claims", type=Path, default=DEFAULT_CLAIMS_PATH)
    parser.add_argument("--claim", action="append", dest="claim_ids", default=None)
    args = parser.parse_args(argv)

    claims = load_claims(args.claims)
    by_id = {claim["id"]: claim for claim in claims}
    requested_ids = args.claim_ids if args.claim_ids else [claim["id"] for claim in claims]

    evidence_cache: Dict[str, Dict[str, Any]] = {}
    exit_code = 0
    for claim_id in requested_ids:
        claim = by_id.get(claim_id)
        if claim is None:
            print(f"{claim_id}: <unknown claim id>")
            exit_code = 1
            continue
        artifact_rel = claim["source"]["artifact"]
        if artifact_rel not in evidence_cache:
            evidence_cache[artifact_rel] = load_evidence(REPO_ROOT / artifact_rel)
        print(f"{claim_id}: {evaluate_claim(claim, evidence_cache[artifact_rel])}")

    return exit_code


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
