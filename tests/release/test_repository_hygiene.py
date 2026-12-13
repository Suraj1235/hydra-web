"""Release-blocking repository hygiene contracts."""

from __future__ import annotations

import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _tracked_files() -> tuple[str, ...]:
    result = subprocess.run(
        ["git", "ls-files"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return tuple(line.strip().replace("\\", "/") for line in result.stdout.splitlines())


def test_private_and_runtime_artifacts_are_not_tracked() -> None:
    tracked = _tracked_files()
    forbidden = (
        ".env",
        "hydra_archive.db",
        "gtm/",
        ".venv/",
        "browser-profile",
        "plan.md",
    )

    violations = [
        path
        for path in tracked
        if path != ".env.example" and any(marker in path.lower() for marker in forbidden)
    ]

    assert violations == []


def test_publication_script_does_not_rewrite_public_history() -> None:
    script = (ROOT / "scripts" / "publish-public-snapshot.sh").read_text(encoding="utf-8")

    assert "push --force" not in script
    assert "previous public commit is discarded" not in script


def _is_ignored(path: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "--quiet", "--no-index", "--", path],
        cwd=ROOT,
        check=False,
    )
    return result.returncode == 0


def test_local_private_artifacts_are_ignored_without_hiding_public_fixtures() -> None:
    ignored = (
        "HYDRA_MASTER_FIX_PLAN.md",
        "HYDRA_MASTER_FIX_PLAN.local.md",
        "plan.local.md",
        ".env.local",
        "nested/.env.production",
        "credentials.json",
        "credentials-local.json",
        "token.json",
        "tokens.dev.json",
        "private/operator-notes.md",
        "certificates/operator.pem",
        "certificates/operator.key",
    )
    public_fixtures = (
        ".env.example",
        ".env.sample",
        ".env.template",
        "docs/plans/release-plan.md",
        "tests/fixtures/token_payload.json",
        "tests/fixtures/credential_schema.json",
    )

    assert [path for path in ignored if not _is_ignored(path)] == []
    assert [path for path in public_fixtures if _is_ignored(path)] == []


def test_gitattributes_keeps_text_normalization_conservative() -> None:
    attributes_path = ROOT / ".gitattributes"
    assert attributes_path.is_file()
    attributes = attributes_path.read_text(encoding="utf-8").splitlines()

    assert "* text=auto" in attributes
    assert "*.sh text eol=lf" in attributes
    assert "*.py text eol=lf" in attributes
    assert "*.png binary" in attributes
    assert "* text eol=lf" not in attributes
