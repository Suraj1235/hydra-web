"""Release-engineering contracts for Hydra's GitHub Actions workflows."""

from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"
RELEASE = ROOT / ".github" / "workflows" / "release.yml"


def _text(path: Path) -> str:
    assert path.is_file(), f"required workflow is missing: {path.relative_to(ROOT)}"
    return path.read_text(encoding="utf-8")


def test_ci_covers_supported_python_and_operating_system_matrix() -> None:
    workflow = _text(CI)

    for version in ("3.11", "3.12", "3.13"):
        assert version in workflow
    for runner in ("ubuntu-latest", "windows-latest", "macos-latest"):
        assert runner in workflow
    assert "3.9" not in workflow
    assert "3.10" not in workflow


def test_ci_quality_and_coverage_gates_are_blocking() -> None:
    workflow = _text(CI).lower()

    assert "continue-on-error" not in workflow
    assert "falling back" not in workflow
    assert re.search(r"ruff\s+check", workflow)
    # ruff must cover EVERY tree the local gate covers. `benchmarks` was omitted,
    # so benchmarks/realsite_board.py -- the board instrument, landed into the repo
    # in 5265235 -- was linted locally but never by CI, and it arrived carrying 3x
    # F401 plus an F811.
    ruff_line = next(
        (ln for ln in workflow.splitlines() if re.search(r"ruff\s+check", ln)), ""
    )
    for tree in ("hydra_aci", "benchmarks", "tests"):
        assert tree in ruff_line, f"CI ruff does not cover {tree}: {ruff_line!r}"
    assert re.search(r"mypy\s+hydra", workflow)
    assert "--cov-branch" in workflow
    assert re.search(r"--cov-fail-under(?:=|\s+)80", workflow)
    assert "pip check" in workflow


def test_ci_installs_optional_dependencies_exercised_by_the_full_suite() -> None:
    workflow = _text(CI)

    assert workflow.count(".[dev,adapters,mcp,browser]") >= 2
    assert workflow.count('"numpy>=1.26,<3"') >= 2


def test_ci_gates_public_claims_behind_an_evidence_backed_docs_verify_job() -> None:
    workflow = _text(CI).lower()

    assert "docs-verify" in workflow
    assert "scripts.render_claims" in workflow
    assert "test_claims_are_backed.py" in workflow
    assert "test_documented_commands.py" in workflow
    assert "benchmarks.harness.runner" in workflow
    assert "--dry-run" in workflow
    assert "github.sha" in workflow
    assert "upload-artifact" in workflow


def test_docs_verify_gate_is_blocking_and_pinned_to_commit_and_os() -> None:
    workflow = _text(CI)
    start = workflow.index("docs-verify:")
    end = workflow.index("\n  package:")
    section = workflow[start:end].lower()

    assert "continue-on-error" not in section
    assert "runner.os" in section
    assert "python_version" in section
    assert "benchmark-evidence-" in section


def test_ci_verifies_repository_wheel_mcp_and_browser_contracts() -> None:
    workflow = _text(CI).lower()

    assert "python -m build" in workflow
    assert "twine check" in workflow
    assert "tests/release" in workflow
    assert "test_packaging.py" in workflow
    assert "hydra-mcp" in workflow
    assert "tools/list" in workflow
    assert "playwright install" in workflow
    assert "browserenclave" in workflow
    assert "working-directory: ${{ runner.temp }}" in workflow
    assert "dist/*.whl" in workflow
    assert "scripts/verify_release_artifact.py" in workflow


def test_ci_built_artifact_smoke_is_cross_platform() -> None:
    workflow = _text(CI)

    package_section = workflow[workflow.index("package:"):]
    for runner in ("ubuntu-latest", "windows-latest", "macos-latest"):
        assert runner in package_section
    assert "/bin/hydra" not in package_section
    assert "${RUNNER_TEMP}" not in package_section


def test_release_uses_verified_artifacts_and_trusted_publishing() -> None:
    workflow = _text(RELEASE).lower()

    assert "tags:" in workflow and "v*" in workflow
    assert "python -m build" in workflow
    assert "twine check" in workflow
    assert "download-artifact" in workflow
    assert "pip check" in workflow
    assert "pypa/gh-action-pypi-publish" in workflow
    assert "id-token: write" in workflow
    assert "softprops/action-gh-release" in workflow
    assert "scripts/verify_release_artifact.py" in workflow


def test_release_emits_supply_chain_evidence_and_multiarch_image() -> None:
    workflow = _text(RELEASE).lower()

    assert "sbom" in workflow
    assert "attest-build-provenance" in workflow
    assert "sigstore" in workflow
    assert "ghcr.io" in workflow
    assert "docker/setup-qemu-action" in workflow
    assert "docker/setup-buildx-action" in workflow
    assert "docker/build-push-action" in workflow
    assert "linux/amd64" in workflow
    assert "linux/arm64" in workflow
    assert "push: true" in workflow


def test_release_packages_and_publishes_verified_universal_plugin() -> None:
    workflow = _text(RELEASE).lower()

    assert "scripts/package_plugin.py" in workflow
    assert "hydra-universal-plugin.zip" in workflow
    assert "hydra-universal-plugin.zip.sha256" in workflow
    assert "universal-plugin" in workflow
    assert "--verify" in workflow
    assert "signed-release-artifacts" in workflow


def test_release_verifies_wheel_and_sdist_away_from_checkout() -> None:
    workflow = _text(RELEASE).lower()

    assert "--kind all" in workflow
    assert "working-directory: ${{ runner.temp }}" in workflow
    assert "${{ github.workspace }}/scripts/verify_release_artifact.py" in workflow
    assert 'pythonpath: ""' in workflow


def test_release_publication_is_gated_on_the_plugin_artifact() -> None:
    workflow = _text(RELEASE).lower()

    pypi = workflow[workflow.index("publish-pypi:") : workflow.index("container:")]
    container = workflow[workflow.index("container:") : workflow.index("github-release:")]
    assert "needs: [build, plugin, verify]" in pypi
    assert "needs: [plugin, verify]" in container
