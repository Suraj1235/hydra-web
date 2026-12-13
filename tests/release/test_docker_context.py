"""Container contracts that keep Hydra images reproducible and private."""

from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"


def _lines(path: Path) -> list[str]:
    assert path.is_file(), f"required container file is missing: {path.name}"
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _docker_pattern_regex(pattern: str) -> re.Pattern[str]:
    pattern = pattern.strip().replace("\\", "/").strip("/")
    regex = ""
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    regex += "(?:.*/)?"
                    index += 1
                else:
                    regex += ".*"
                continue
            regex += "[^/]*"
        elif char == "?":
            regex += "[^/]"
        elif char == "[":
            close = pattern.find("]", index + 1)
            if close != -1:
                regex += pattern[index : close + 1]
                index = close
            else:
                regex += re.escape(char)
        else:
            regex += re.escape(char)
        index += 1
    return re.compile(f"^{regex}$")


def _docker_ignores(path: str) -> bool:
    normalized = path.strip("/").replace("\\", "/")
    prefixes = [
        "/".join(normalized.split("/")[:index])
        for index in range(1, len(normalized.split("/")) + 1)
    ]
    ignored = False
    for raw_pattern in _lines(DOCKERIGNORE):
        negated = raw_pattern.startswith("!")
        pattern = raw_pattern[1:] if negated else raw_pattern
        matcher = _docker_pattern_regex(pattern)
        if any(matcher.fullmatch(prefix) for prefix in prefixes):
            ignored = not negated
    return ignored


def test_docker_context_excludes_nested_private_and_secret_material() -> None:
    sensitive_paths = (
        "hydra_aci/private/operator-notes.md",
        "hydra_aci/nested/private/operator-notes.md",
        "hydra_aci/secrets/vault-export.txt",
        "hydra_aci/auth/.env.production",
        "hydra_aci/auth/operator.pem",
        "hydra_aci/auth/SIGNING.KEY",
        "hydra_aci/auth/credentials-prod.json",
        "hydra_aci/auth/token.json",
        "hydra_aci/auth/session-token.json",
        "hydra_aci/auth/SECRETS.JSON",
    )

    assert [path for path in sensitive_paths if not _docker_ignores(path)] == []


def test_docker_context_keeps_package_source_needed_by_the_build() -> None:
    public_source = (
        "hydra_aci/__init__.py",
        "hydra_aci/runtime/orchestrator.py",
        "hydra_aci/security/tokenizer.py",
    )

    assert [path for path in public_source if _docker_ignores(path)] == []


def test_dockerfile_pins_matching_playwright_runtime() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")

    version = re.search(r"ARG PLAYWRIGHT_VERSION=(\d+\.\d+\.\d+)", dockerfile)
    assert version, "Dockerfile must declare an exact PLAYWRIGHT_VERSION"
    assert "mcr.microsoft.com/playwright/python:v${PLAYWRIGHT_VERSION}-" in dockerfile
    assert 'playwright==${PLAYWRIGHT_VERSION}' in dockerfile
    assert ":latest" not in dockerfile


def test_dockerfile_builds_artifact_and_runs_as_non_root() -> None:
    dockerfile = DOCKERFILE.read_text(encoding="utf-8").lower()

    assert "python -m build --wheel" in dockerfile
    assert "copy pyproject.toml readme.md license ./" in dockerfile
    assert "pip install --no-cache-dir -e" not in dockerfile
    assert re.search(r"^user\s+hydra$", dockerfile, re.MULTILINE)
    assert "healthcheck" in dockerfile
    assert 'cmd ["hydra-mcp"]' in dockerfile
