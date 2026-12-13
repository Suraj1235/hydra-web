"""Contracts ensuring public benchmark claims are backed by measured evidence.

Track C's claims pipeline (benchmarks/claims.json + benchmarks/claims.schema.json
+ scripts/render_claims.py) exists so a benchmark number quoted in
README/docs can only ever be the rendered output of an evidence-gated claim
— never hand-typed. Wave 0 landed the schema document and the stub module.
Wave 3 fills in benchmarks/claims.json with real claims and implements
scripts/render_claims.py, so every test below now runs for real: no benchmark
claim's gate is satisfied by today's evidence (no live competitive run with a
recorded independent-attempt floor exists yet), so every claim must render
the honest placeholder, and none of the claims' distinctive marketing text
may appear anywhere in public docs.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# One literal, non-generic substring per claim in benchmarks/claims.json —
# text that would only ever appear if someone hand-typed the claim's rendered
# sentence (or a close paraphrase of it) directly into a doc instead of
# going through scripts/render_claims.py. Every claim's gate is unsatisfied
# today, so none of these strings may appear in README.md, docs/**, or
# gtm/**.
_CLAIM_DISTINCTIVE_SUBSTRINGS = {
    "compile_any_url_coverage": "structured-first compiler reaches a working capability path for",
    "browser_probe_north_star": "browser-as-probe loop resolves",
    "one_ir_across_adapters": "compiled capability IR carries",
    "beats_browser_use": "beats browser_use on task pass rate by",
    "secrets_never_in_context": "independently audited attempts, zero secret-like values ever leaked into agent context",
    "unit_test_count": "tests green and zero known regressions at every audited release checkpoint",
}


def test_claims_schema_document_exists_and_declares_the_evidence_gate():
    schema_path = ROOT / "benchmarks" / "claims.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert schema["type"] == "array"
    item_props = schema["items"]["properties"]
    assert "requires" in item_props
    assert "source" in item_props
    requires_props = item_props["requires"]["properties"]
    assert "competitive_evidence" in requires_props
    assert "min_k" in requires_props
    assert "ci_excludes_zero" in requires_props


def test_render_claims_stub_module_declares_the_pipeline_functions():
    from scripts import render_claims

    assert hasattr(render_claims, "load_claims")
    assert hasattr(render_claims, "load_evidence")
    assert hasattr(render_claims, "gate_is_satisfied")
    assert hasattr(render_claims, "evaluate_claim")
    assert hasattr(render_claims, "render_all")
    assert render_claims.UNGATED_PLACEHOLDER == (
        "[benchmark evidence pending — not a measured statistic]"
    )


def test_claims_manifest_declares_at_least_one_claim():
    from scripts.render_claims import load_claims

    claims = load_claims(ROOT / "benchmarks" / "claims.json")

    assert claims, "benchmarks/claims.json must declare at least one claim"
    assert set(_CLAIM_DISTINCTIVE_SUBSTRINGS) <= {claim["id"] for claim in claims}


def test_ungated_claim_renders_an_honest_placeholder_not_a_fabricated_number():
    from scripts.render_claims import UNGATED_PLACEHOLDER, evaluate_claim

    claim = {
        "id": "example_claim",
        "text_template": "Hydra passes {pass_rate:.0%} of T1-T13",
        "requires": {
            "gate": "live_readiness.ready_for_category_leader_live_tests",
            "competitive_evidence": True,
            "min_k": 3,
        },
        "source": {
            "artifact": "benchmarks/results/latest.json",
            "json_path": "usability_comparison.candidate_ai_usable_rate",
        },
    }
    evidence = {
        "dry_run": True,
        "competitive_evidence": False,
        "live_readiness": {"ready_for_category_leader_live_tests": False},
    }

    rendered = evaluate_claim(claim, evidence)

    assert rendered == UNGATED_PLACEHOLDER
    assert "%" not in rendered


def test_dry_run_evidence_can_never_satisfy_a_competitive_evidence_claim():
    from scripts.render_claims import gate_is_satisfied

    claim = {
        "id": "example_claim",
        "requires": {
            "gate": "competitive_evidence",
            "competitive_evidence": True,
            "min_k": 1,
        },
        "source": {"artifact": "benchmarks/results/latest.json", "json_path": "competitive_evidence"},
    }
    dry_run_evidence = {"dry_run": True, "competitive_evidence": False}

    assert gate_is_satisfied(claim, dry_run_evidence) is False


def test_real_claims_manifest_all_render_the_honest_placeholder_today():
    """No live competitive run with a recorded independent-attempt floor
    exists yet, so every real claim in benchmarks/claims.json must render as
    the honest placeholder against the repo's actual evidence artifact —
    never a guessed or stale number.
    """
    from scripts.render_claims import UNGATED_PLACEHOLDER, render_all

    rendered = render_all()

    assert set(rendered) == set(_CLAIM_DISTINCTIVE_SUBSTRINGS)
    for claim_id, text in rendered.items():
        assert text == UNGATED_PLACEHOLDER, f"{claim_id} rendered a number without a satisfied gate: {text!r}"


def test_readme_frames_head_superiority_as_a_design_target_not_an_achieved_fact():
    """Regression guard for a real over-claim caught in the Task 19 audit:
    README.md previously stated "each best-in-class at one job" for the
    eight Heads as a bare present-tense fact, contradicting the project's
    own tracked competitive standing (most Heads are behind their category
    leader today). The sentence must stay framed as a design target the
    project is working toward, not a claim that every Head has already
    closed the gap.
    """
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "each designed to be best-in-class at one job" in readme
    assert (
        "a design target the project tracks against category leaders, "
        "not a claim that every Head has already closed that gap"
    ) in readme


def test_verify_docs_entrypoint_mirrors_the_ci_docs_verify_gate():
    """scripts/verify_docs.py is the local mirror of the CI docs-verify job:
    it must run render_claims and the two blocking test files in the same
    order the CI gate does, without weakening either check.
    """
    from scripts import verify_docs

    assert hasattr(verify_docs, "main")

    source = (ROOT / "scripts" / "verify_docs.py").read_text(encoding="utf-8")
    assert "scripts.render_claims" in source
    assert "test_claims_are_backed.py" in source
    assert "test_documented_commands.py" in source


def test_public_docs_contain_no_unbacked_claim_strings():
    """None of benchmarks/claims.json's claim sentences may appear anywhere
    in public docs while their gate is unsatisfied — that would be exactly
    the hand-typed-ahead-of-evidence bug the claims pipeline exists to catch
    (mirrors the literal-substring style of test_documented_commands.py).
    """
    from scripts.render_claims import UNGATED_PLACEHOLDER, load_claims, render_all

    rendered = render_all()
    assert all(text == UNGATED_PLACEHOLDER for text in rendered.values()), (
        "a claim's gate is satisfied — update this test's assumptions before trusting it"
    )

    claim_ids = {claim["id"] for claim in load_claims()}
    assert claim_ids == set(_CLAIM_DISTINCTIVE_SUBSTRINGS), (
        "benchmarks/claims.json changed — update _CLAIM_DISTINCTIVE_SUBSTRINGS to match"
    )

    doc_paths = [ROOT / "README.md"]
    doc_paths.extend((ROOT / "docs").rglob("*.md"))
    doc_paths.extend((ROOT / "gtm").rglob("*.md"))
    combined = "\n".join(path.read_text(encoding="utf-8") for path in doc_paths if path.is_file())

    for claim_id, substring in _CLAIM_DISTINCTIVE_SUBSTRINGS.items():
        assert substring not in combined, (
            f"unbacked claim {claim_id!r} text found in public docs: {substring!r}"
        )
