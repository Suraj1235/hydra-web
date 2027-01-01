"""Contracts that keep public setup instructions aligned with shipped artifacts."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]

# Benchmark sentences no measurement backs: none may appear in public docs.
_UNMEASURED_CLAIMS = {
    "compile_any_url_coverage": "structured-first compiler reaches a working capability path for",
    "browser_probe_north_star": "browser-as-probe loop resolves",
    "one_ir_across_adapters": "compiled capability IR carries",
    "beats_browser_use": "beats browser_use on task pass rate by",
    "secrets_never_in_context": "independently audited attempts, zero secret-like values ever leaked into agent context",
    "unit_test_count": "tests green and zero known regressions at every audited release checkpoint",
}


def _package_version() -> str:
    source = (ROOT / "hydra_aci" / "_version.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', source, re.MULTILINE)
    assert match is not None
    return match.group(1)


def test_readme_version_matches_the_package() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    version = _package_version()

    assert f"`{version}`" in readme
    assert "`0.9.x`" not in readme


def test_readme_reports_the_blind_result_with_its_losses() -> None:
    """A results table without the loss would be a claim of its own."""

    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "**107**" in readme and "| CUAWright | 133 |" in readme
    assert "Hydra placed last" in readme
    assert "that is not a claim" in readme
    assert "| **All 144** | **113** | **98** |" in readme  # the live-web runs, all of them


def test_documented_hydra_cli_exists_as_a_console_script() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject["project"]["scripts"]
    quickstart = readme.split("## ⚡ Quickstart", 1)[1].split("\n---", 1)[0]

    if re.search(r"\bhydra\s+(?:mount|compile|call|run|setup)\b", quickstart):
        assert "hydra" in scripts


def test_public_project_policies_have_no_todo_placeholders() -> None:
    policy_text = "\n".join(
        (ROOT / name).read_text(encoding="utf-8")
        for name in ("SECURITY.md", "CONTRIBUTING.md")
    )

    assert "[TODO" not in policy_text
    assert "Planned (P1): BaseAdapter refactor" not in policy_text


def test_changelog_version_matches_the_current_release_line() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    assert "version is now `0.9.0`" not in changelog
    assert f"version is now `{_package_version()}`" in changelog


def test_readme_claims_no_lead_it_has_not_measured() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8").lower()

    for phrase in ("best-in-class", "state of the art", "state-of-the-art", "most capable", "the fastest",
                   "beats every", "number one"):
        assert phrase not in readme, phrase


def test_public_docs_contain_no_unbacked_claim_strings() -> None:
    doc_paths = [ROOT / "README.md", *(ROOT / "docs").rglob("*.md"), *(ROOT / "gtm").rglob("*.md")]
    combined = "\n".join(path.read_text(encoding="utf-8") for path in doc_paths if path.is_file())

    for claim_id, substring in _UNMEASURED_CLAIMS.items():
        assert substring not in combined, f"unbacked claim {claim_id!r} text found in public docs: {substring!r}"
