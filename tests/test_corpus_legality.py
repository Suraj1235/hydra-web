"""
Task 20 §7.2/§7.3 -- corpus legality gate.

Every row in benchmarks/corpora/{fixtures-50,public-200,validation-500}.json
(and every site in sites.json) must satisfy three REAL, enforced rules:

  1. Any row with target_mode == "live" must carry provenance.robots_ok is True.
  2. Any row whose task.category is "auth" or "anti_bot" must be
     target_mode == "self_hosted" (evasion/credential tasks are only ever
     run against our own honeypot/auth targets, never a real third-party
     site).
  3. Every row must carry COMPLETE provenance: captured_at, source_url,
     sha256, license, robots_ok all present and non-empty (robots_ok must be
     an actual bool, not merely truthy/falsy nonsense).

This module is deliberately dependency-free (stdlib json + pathlib only) so
it never needs the harness' optional adapter deps to run, and TDD-verifies
itself: a crafted illegal row is asserted to FAIL each rule before asserting
the shipped corpora all PASS.
"""
from __future__ import annotations

import json
import pathlib
from typing import Any, Dict, List

import pytest

CORPORA_DIR = pathlib.Path(__file__).parent.parent / "benchmarks" / "corpora"

CORPUS_FILES = ["fixtures-50.json", "public-200.json", "validation-500.json", "goal-only-100.json"]
SITES_FILE = "sites.json"

LIVE_MODE = "live"
SELF_HOSTED_MODE = "self_hosted"
SNAPSHOT_MODE = "snapshot"
VALID_MODES = (SELF_HOSTED_MODE, SNAPSHOT_MODE, LIVE_MODE)

RESTRICTED_CATEGORIES = frozenset({"auth", "anti_bot"})

REQUIRED_PROVENANCE_FIELDS = ("captured_at", "source_url", "sha256", "license", "robots_ok")


# ---------------------------------------------------------------------------
# Pure legality-check functions (the REAL gate; no I/O).
# ---------------------------------------------------------------------------


def check_row_legal(row: Dict[str, Any]) -> List[str]:
    """Return a list of legality-violation strings for a single corpus row
    (site/task rows, i.e. the fixtures-50/public-200/validation-500 shape).
    Empty list == legal.
    """
    violations: List[str] = []
    row_id = row.get("id", "<missing-id>")

    target_mode = row.get("target_mode")
    if target_mode not in VALID_MODES:
        violations.append(f"{row_id}: invalid/missing target_mode {target_mode!r}")

    provenance = row.get("provenance")
    if not isinstance(provenance, dict):
        violations.append(f"{row_id}: missing provenance object entirely")
        provenance = {}
    else:
        for field in REQUIRED_PROVENANCE_FIELDS:
            if field not in provenance:
                violations.append(f"{row_id}: provenance missing field '{field}'")
            elif field == "robots_ok":
                if not isinstance(provenance[field], bool):
                    violations.append(f"{row_id}: provenance.robots_ok must be a real bool")
            elif provenance[field] in (None, ""):
                violations.append(f"{row_id}: provenance.{field} is empty/None")

    # Rule 1: live rows must have robots_ok is True.
    if target_mode == LIVE_MODE:
        robots_ok = provenance.get("robots_ok")
        if robots_ok is not True:
            violations.append(f"{row_id}: target_mode=live but robots_ok is not True ({robots_ok!r})")

    # Rule 2: auth / anti_bot rows must be self_hosted.
    category = row.get("task", {}).get("category") if isinstance(row.get("task"), dict) else None
    if category in RESTRICTED_CATEGORIES and target_mode != SELF_HOSTED_MODE:
        violations.append(
            f"{row_id}: category={category!r} must be target_mode=self_hosted, got {target_mode!r}"
        )

    return violations


def check_site_legal(site: Dict[str, Any]) -> List[str]:
    """Same three rules, applied to a benchmarks/corpora/sites.json entry
    (site registry shape: target_mode + categories + provenance, no nested
    'task' object)."""
    violations: List[str] = []
    site_id = site.get("site_id", "<missing-site_id>")

    target_mode = site.get("target_mode")
    if target_mode not in VALID_MODES:
        violations.append(f"{site_id}: invalid/missing target_mode {target_mode!r}")

    provenance = site.get("provenance")
    if not isinstance(provenance, dict):
        violations.append(f"{site_id}: missing provenance object entirely")
        provenance = {}
    else:
        for field in REQUIRED_PROVENANCE_FIELDS:
            if field not in provenance:
                violations.append(f"{site_id}: provenance missing field '{field}'")
            elif field == "robots_ok":
                if not isinstance(provenance[field], bool):
                    violations.append(f"{site_id}: provenance.robots_ok must be a real bool")
            elif provenance[field] in (None, ""):
                violations.append(f"{site_id}: provenance.{field} is empty/None")

    if target_mode == LIVE_MODE:
        robots_ok = provenance.get("robots_ok")
        if robots_ok is not True:
            violations.append(f"{site_id}: target_mode=live but robots_ok is not True ({robots_ok!r})")

    categories = site.get("categories") or []
    if any(c in RESTRICTED_CATEGORIES for c in categories) and target_mode != SELF_HOSTED_MODE:
        violations.append(
            f"{site_id}: categories={categories!r} include auth/anti_bot but "
            f"target_mode={target_mode!r} != self_hosted"
        )

    return violations


def check_goal_only_row_legal(row: Dict[str, Any]) -> List[str]:
    """New Task 7 rule: any row with ``goal_only: true`` must have a
    ``task.prompt`` that never leaks a target URL -- the defining property
    of a goal-only row is that the destination is NOT named in the prompt,
    so ``TargetResolver`` must resolve it. Non-``goal_only`` rows are exempt
    (they are allowed/expected to name a ``{target_url}`` placeholder).
    """
    violations: List[str] = []
    if not row.get("goal_only"):
        return violations

    row_id = row.get("id", "<missing-id>")
    task = row.get("task") if isinstance(row.get("task"), dict) else {}
    prompt = str(task.get("prompt") or "")

    if "http://" in prompt or "https://" in prompt:
        violations.append(f"{row_id}: goal_only row's prompt leaks a raw URL literal")

    site = row.get("site") if isinstance(row.get("site"), dict) else {}
    target_ref = str(site.get("target_ref") or "")
    if target_ref and target_ref in prompt:
        violations.append(f"{row_id}: goal_only row's prompt leaks site.target_ref {target_ref!r}")

    return violations


def check_corpus_legal(corpus: Dict[str, Any]) -> List[str]:
    violations: List[str] = []
    for row in corpus.get("rows", []):
        violations.extend(check_row_legal(row))
        violations.extend(check_goal_only_row_legal(row))
    return violations


# ---------------------------------------------------------------------------
# Fixtures: load the shipped corpora from disk.
# ---------------------------------------------------------------------------


def _load(name: str) -> Dict[str, Any]:
    path = CORPORA_DIR / name
    assert path.exists(), f"missing corpus file: {path}"
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture(scope="module")
def loaded_corpora() -> Dict[str, Dict[str, Any]]:
    return {name: _load(name) for name in CORPUS_FILES}


@pytest.fixture(scope="module")
def loaded_sites() -> Dict[str, Any]:
    return _load(SITES_FILE)


# ---------------------------------------------------------------------------
# TDD red/green: crafted illegal rows MUST fail each rule.
# ---------------------------------------------------------------------------


def _base_legal_row(**overrides: Any) -> Dict[str, Any]:
    row = {
        "id": "crafted-legal",
        "site": {"site_id": "refapp-local", "target_ref": "refapp", "base_url_env": "BENCH_REFAPP_URL"},
        "task": {
            "category": "structured_api",
            "prompt": "do the thing",
            "verifier_ref": "RequestLogVerifier",
            "evaluator": "score_list_products",
        },
        "target_mode": "self_hosted",
        "provenance": {
            "captured_at": "2026-07-13T00:00:00Z",
            "source_url": "http://127.0.0.1:8099/api/products",
            "sha256": "e" * 64,
            "license": "internal-fixture",
            "robots_ok": True,
        },
    }
    row.update(overrides)
    return row


def test_crafted_legal_row_has_no_violations():
    assert check_row_legal(_base_legal_row()) == []


def test_illegal_live_row_missing_robots_ok_fails():
    bad = _base_legal_row(target_mode="live")
    bad["provenance"] = dict(bad["provenance"])
    bad["provenance"]["robots_ok"] = False
    violations = check_row_legal(bad)
    assert violations, "a live row with robots_ok=False must be flagged illegal"
    assert any("robots_ok" in v for v in violations)


def test_illegal_live_row_missing_robots_ok_key_fails():
    bad = _base_legal_row(target_mode="live")
    bad["provenance"] = {k: v for k, v in bad["provenance"].items() if k != "robots_ok"}
    violations = check_row_legal(bad)
    assert violations
    assert any("robots_ok" in v for v in violations)


def test_illegal_auth_category_not_self_hosted_fails():
    bad = _base_legal_row(target_mode="snapshot")
    bad["task"] = dict(bad["task"], category="auth")
    violations = check_row_legal(bad)
    assert violations
    assert any("auth" in v and "self_hosted" in v for v in violations)


def test_illegal_anti_bot_category_live_fails():
    bad = _base_legal_row(target_mode="live")
    bad["task"] = dict(bad["task"], category="anti_bot")
    bad["provenance"] = dict(bad["provenance"], robots_ok=True)  # even with robots_ok, still illegal
    violations = check_row_legal(bad)
    assert violations
    assert any("anti_bot" in v and "self_hosted" in v for v in violations)


@pytest.mark.parametrize("missing_field", REQUIRED_PROVENANCE_FIELDS)
def test_illegal_missing_provenance_field_fails(missing_field: str):
    bad = _base_legal_row()
    bad["provenance"] = {k: v for k, v in bad["provenance"].items() if k != missing_field}
    violations = check_row_legal(bad)
    assert violations, f"missing provenance.{missing_field} must be flagged illegal"
    assert any(missing_field in v for v in violations)


@pytest.mark.parametrize("empty_field", ["captured_at", "source_url", "sha256", "license"])
def test_illegal_empty_provenance_field_fails(empty_field: str):
    bad = _base_legal_row()
    bad["provenance"] = dict(bad["provenance"])
    bad["provenance"][empty_field] = ""
    violations = check_row_legal(bad)
    assert violations, f"empty provenance.{empty_field} must be flagged illegal"


def test_illegal_robots_ok_non_bool_fails():
    bad = _base_legal_row()
    bad["provenance"] = dict(bad["provenance"], robots_ok="yes")
    violations = check_row_legal(bad)
    assert violations
    assert any("robots_ok must be a real bool" in v for v in violations)


def test_illegal_invalid_target_mode_fails():
    bad = _base_legal_row(target_mode="totally_unrestricted_scrape_everything")
    violations = check_row_legal(bad)
    assert violations
    assert any("invalid/missing target_mode" in v for v in violations)


def test_check_corpus_legal_aggregates_row_violations():
    legal_corpus = {"rows": [_base_legal_row(id="a"), _base_legal_row(id="b")]}
    assert check_corpus_legal(legal_corpus) == []

    illegal_row = _base_legal_row(id="c", target_mode="live")
    illegal_row["provenance"] = dict(illegal_row["provenance"], robots_ok=False)
    illegal_corpus = {"rows": [_base_legal_row(id="a"), illegal_row]}
    violations = check_corpus_legal(illegal_corpus)
    assert violations
    assert any("c:" in v for v in violations)


# ---------------------------------------------------------------------------
# Green: the shipped corpora must all PASS.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("corpus_name", CORPUS_FILES)
def test_shipped_corpus_file_exists_and_parses(corpus_name: str):
    corpus = _load(corpus_name)
    assert isinstance(corpus.get("rows"), list) and corpus["rows"], f"{corpus_name} has no rows"


def test_fixtures_50_has_exactly_50_rows_zero_live(loaded_corpora):
    corpus = loaded_corpora["fixtures-50.json"]
    rows = corpus["rows"]
    assert len(rows) == 50, f"fixtures-50.json must have exactly 50 rows, got {len(rows)}"
    live_rows = [r for r in rows if r["target_mode"] == LIVE_MODE]
    assert live_rows == [], f"fixtures-50.json must have ZERO live rows, found: {[r['id'] for r in live_rows]}"


@pytest.mark.parametrize("corpus_name", CORPUS_FILES)
def test_shipped_corpus_passes_legality(loaded_corpora, corpus_name: str):
    corpus = loaded_corpora[corpus_name]
    violations = check_corpus_legal(corpus)
    assert violations == [], f"{corpus_name} legality violations:\n" + "\n".join(violations)


@pytest.mark.parametrize("corpus_name", CORPUS_FILES)
def test_shipped_corpus_declares_target_manifest_notice(loaded_corpora, corpus_name: str):
    """These are target manifests, never presented as measured results."""
    corpus = loaded_corpora[corpus_name]
    notice = corpus.get("notice", "")
    assert "TARGET MANIFEST" in notice or "NOT MEASURED RESULTS" in notice
    assert "competitive_evidence" not in corpus, (
        f"{corpus_name} must never carry a competitive_evidence field itself "
        "-- that field belongs to the live runner report, not a corpus manifest."
    )


def test_goal_only_100_declared_in_corpus_files():
    assert "goal-only-100.json" in CORPUS_FILES


def test_goal_only_100_is_documented_representative_subset(loaded_corpora):
    corpus = loaded_corpora["goal-only-100.json"]
    assert corpus["status"] == "representative_subset"
    assert corpus["current_row_count"] == len(corpus["rows"])
    assert corpus["current_row_count"] < corpus["target_row_count"] == 100
    assert corpus.get("expansion_plan")


def test_illegal_goal_only_row_leaking_a_url_in_prompt_fails():
    bad = _base_legal_row(
        id="crafted-goal-only-leak",
        goal_only=True,
    )
    bad["task"] = dict(bad["task"], prompt="Go to https://sneaky-leak.example/ and list products")
    violations = check_goal_only_row_legal(bad)
    assert violations, "a goal_only row leaking a raw URL in its prompt must be flagged illegal"
    assert any("leaks a raw URL" in v for v in violations)


def test_illegal_goal_only_row_leaking_target_ref_in_prompt_fails():
    bad = _base_legal_row(id="crafted-goal-only-leak-2", goal_only=True)
    bad["site"] = dict(bad["site"], target_ref="sneaky-target-ref")
    bad["task"] = dict(bad["task"], prompt="Go visit sneaky-target-ref and list products")
    violations = check_goal_only_row_legal(bad)
    assert violations
    assert any("leaks site.target_ref" in v for v in violations)


def test_legal_goal_only_row_with_no_url_or_target_ref_passes():
    good = _base_legal_row(id="crafted-goal-only-legal", goal_only=True)
    good["task"] = dict(good["task"], prompt="Find our internal catalog service and list products")
    assert check_goal_only_row_legal(good) == []


def test_non_goal_only_row_is_exempt_from_the_url_leak_rule():
    row = _base_legal_row(id="crafted-explicit-target")
    row["task"] = dict(row["task"], prompt="Visit https://example.com/ and list products")
    assert check_goal_only_row_legal(row) == []


def test_goal_only_100_rows_never_leak_a_url_in_the_goal_prompt(loaded_corpora):
    corpus = loaded_corpora["goal-only-100.json"]
    violations = []
    for row in corpus["rows"]:
        violations.extend(check_goal_only_row_legal(row))
    assert violations == [], "goal-only-100.json leaks:\n" + "\n".join(violations)


def test_public_200_and_validation_500_are_documented_representative_subsets(loaded_corpora):
    for name in ("public-200.json", "validation-500.json"):
        corpus = loaded_corpora[name]
        assert corpus["status"] == "representative_subset"
        assert corpus["current_row_count"] == len(corpus["rows"])
        assert corpus["current_row_count"] < corpus["target_row_count"], (
            f"{name} must not claim to already be the full "
            f"{corpus['target_row_count']}-row corpus -- it is a documented "
            "subset with an expansion plan, never a fabricated full set."
        )
        assert corpus.get("expansion_plan")


def test_public_200_and_validation_500_live_rows_are_a_minority(loaded_corpora):
    for name in ("public-200.json", "validation-500.json"):
        rows = loaded_corpora[name]["rows"]
        live = [r for r in rows if r["target_mode"] == LIVE_MODE]
        assert live, f"{name} should document at least one clearly-flagged live row"
        assert len(live) < len(rows) / 2, f"{name}: live rows must stay a minority, got {len(live)}/{len(rows)}"


def test_sites_registry_passes_legality(loaded_sites):
    violations: List[str] = []
    for site in loaded_sites["sites"]:
        violations.extend(check_site_legal(site))
    assert violations == [], "sites.json legality violations:\n" + "\n".join(violations)


def test_every_row_site_id_resolves_in_sites_registry(loaded_corpora, loaded_sites):
    known_site_ids = {s["site_id"] for s in loaded_sites["sites"]}
    for corpus_name, corpus in loaded_corpora.items():
        for r in corpus["rows"]:
            site_id = r["site"]["site_id"]
            assert site_id in known_site_ids, f"{corpus_name} row {r['id']} references unknown site_id {site_id!r}"


def test_row_target_mode_matches_its_registered_site_mode(loaded_corpora, loaded_sites):
    """A row must not claim a target_mode looser than what its site is
    registered as (e.g. a row cannot claim self_hosted against a site
    registered as live, or vice-versa silently) -- catches drift between
    sites.json and the per-row corpora.
    """
    site_mode = {s["site_id"]: s["target_mode"] for s in loaded_sites["sites"]}
    for corpus_name, corpus in loaded_corpora.items():
        for r in corpus["rows"]:
            site_id = r["site"]["site_id"]
            assert r["target_mode"] == site_mode[site_id], (
                f"{corpus_name} row {r['id']}: target_mode={r['target_mode']!r} "
                f"does not match sites.json registration for {site_id!r} "
                f"({site_mode[site_id]!r})"
            )


def test_no_row_or_site_presents_a_fabricated_measured_result(loaded_corpora):
    """Rows are manifests: they must never carry result-shaped fields like
    'pass', 'success', 'score', or 'latency_s' that would look like an
    actually-measured benchmark outcome.
    """
    forbidden_keys = {"pass", "success", "score", "latency_s", "measured_result"}
    for corpus_name, corpus in loaded_corpora.items():
        for r in corpus["rows"]:
            leaked = forbidden_keys & set(r.keys())
            assert not leaked, f"{corpus_name} row {r['id']} looks like a measured result: {leaked}"
