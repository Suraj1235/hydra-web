"""Contracts that keep public setup instructions aligned with shipped artifacts."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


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


def test_readme_separates_the_north_star_from_current_evidence() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8").lower()

    assert "the 95% problem" in readme
    assert "north-star hypothesis" in readme
    assert "not a measured statistic" in readme
    assert "browser-probe_north_star" in readme
    assert "12 of 13" not in readme
    assert "no percentage of the worldwide web is asserted today" in readme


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
