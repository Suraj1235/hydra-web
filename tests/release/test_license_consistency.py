"""Release guards for Hydra's repository and package license metadata."""

from __future__ import annotations

import hashlib
from pathlib import Path
import tomllib


ROOT = Path(__file__).resolve().parents[2]
AGPL_TEXT_SHA256 = "0d96a4ff68ad6d4b6f1f30f713b18d5184912ba8dd389f86aa7710db079abcb0"


def test_canonical_agpl_v3_only_license_and_package_metadata() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["license"] == "AGPL-3.0-only"
    assert project["project"]["license-files"] == ["LICENSE"]

    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert hashlib.sha256(license_text.encode("utf-8")).hexdigest() == AGPL_TEXT_SHA256


def test_public_project_copy_has_no_stale_mit_license_language() -> None:
    public_metadata = (
        "README.md",
        "AUP.md",
        "CONTRIBUTING.md",
        "docs/architecture.md",
        "docs/comparison.md",
        "scripts/publish-public-snapshot.sh",
        "pyproject.toml",
    )
    stale_phrases = (
        "MIT License",
        "MIT-licensed",
        "license-MIT",
        'license = "MIT"',
        "licensed under MIT",
    )

    for relative_path in public_metadata:
        text = (ROOT / relative_path).read_text(encoding="utf-8")
        stale = [phrase for phrase in stale_phrases if phrase.casefold() in text.casefold()]
        assert not stale, f"{relative_path} contains stale license language: {stale}"
