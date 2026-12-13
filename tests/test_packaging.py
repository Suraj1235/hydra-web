"""
Tests for packaging metadata correctness (task D1 / plan P3-5, P5-3).

Checks:
- hydra_aci.__version__ is a 0.x string (honest pre-1.0 label)
- pyproject.toml declares 'websockets' as a runtime dependency (py>=3.11 only,
  via the stdlib tomllib; skipped on older interpreters)
"""

import sys
import pytest


def test_version_starts_with_zero():
    """hydra_aci.__version__ must be a 0.x string until the 1.0 DoD is met."""
    import hydra_aci

    assert hydra_aci.__version__.startswith("0."), (
        f"Expected a 0.x version, got {hydra_aci.__version__!r}. "
        "Reset to a 0.x label until the production-readiness DoD is met."
    )


def test_version_is_not_dev_snapshot():
    """The 2.0.0-dev label is a known bad value — ensure it has been replaced."""
    import hydra_aci

    assert hydra_aci.__version__ != "2.0.0-dev", (
        "Version is still the inflated '2.0.0-dev' snapshot; "
        "it should have been reset to a 0.x label."
    )


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is stdlib on Python >= 3.11 only")
def test_pyproject_websockets_in_deps():
    """pyproject.toml must list 'websockets' as a runtime (core) dependency."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    pyproject_path = repo_root / "pyproject.toml"

    assert pyproject_path.exists(), f"pyproject.toml not found at {pyproject_path}"

    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)

    deps = data.get("project", {}).get("dependencies", [])
    dep_names = [d.split("[")[0].split(">=")[0].split("==")[0].strip().lower() for d in deps]

    assert "websockets" in dep_names, (
        f"'websockets' not found in [project.dependencies]. Got: {deps!r}"
    )


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is stdlib on Python >= 3.11 only")
def test_pyproject_pydantic_in_deps():
    """pyproject.toml must list 'pydantic' as a runtime dependency."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    pyproject_path = repo_root / "pyproject.toml"

    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)

    deps = data.get("project", {}).get("dependencies", [])
    dep_names = [d.split("[")[0].split(">=")[0].split("==")[0].strip().lower() for d in deps]

    assert "pydantic" in dep_names, (
        f"'pydantic' not found in [project.dependencies]. Got: {deps!r}"
    )


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is stdlib on Python >= 3.11 only")
def test_pyproject_scripts_entry_points():
    """pyproject.toml must declare Hydra console scripts."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    pyproject_path = repo_root / "pyproject.toml"

    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)

    scripts = data.get("project", {}).get("scripts", {})

    assert "hydra-daemon" in scripts, (
        f"'hydra-daemon' entry point missing from [project.scripts]. Got: {scripts!r}"
    )
    assert "hydra-mcp" in scripts, (
        f"'hydra-mcp' entry point missing from [project.scripts]. Got: {scripts!r}"
    )
    assert "hydra-mcp-http" in scripts, (
        f"'hydra-mcp-http' entry point missing from [project.scripts]. Got: {scripts!r}"
    )
    assert "hydra-connect" in scripts, (
        f"'hydra-connect' entry point missing from [project.scripts]. Got: {scripts!r}"
    )
    assert "hydra-setup" in scripts, (
        f"'hydra-setup' entry point missing from [project.scripts]. Got: {scripts!r}"
    )
    # Verify the callables reference the correct module:function pairs
    assert scripts["hydra-mcp"] == "hydra_aci.mcp_server:main"
    assert scripts["hydra-mcp-http"] == "hydra_aci.mcp_http_server:main"
    assert scripts["hydra-connect"] == "hydra_aci.connect:main"
    assert scripts["hydra-setup"] == "hydra_aci.connect:setup_main"
    assert "run" in scripts["hydra-daemon"] or "main" in scripts["hydra-daemon"]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is stdlib on Python >= 3.11 only")
def test_pyproject_ships_markdown_assets():
    """WS1: assets/*.md must be declared as package-data so the packaged wheel
    ships hydra_aci/assets/doctrine.md (the operator doctrine spliced into the
    driver prompt). Previously only assets/*.json shipped."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    with (repo_root / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)

    pkg_data = (
        data.get("tool", {})
        .get("setuptools", {})
        .get("package-data", {})
        .get("hydra_aci", [])
    )
    assert any(p.strip().endswith(".md") for p in pkg_data), (
        f"assets/*.md not declared in [tool.setuptools.package-data]: {pkg_data!r}"
    )
    assert (repo_root / "hydra_aci" / "assets" / "doctrine.md").exists(), (
        "hydra_aci/assets/doctrine.md is missing"
    )


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is stdlib on Python >= 3.11 only")
def test_pyproject_declares_oss_solvers_extra():
    """WS6.2: the keyless OSS captcha solvers (faster-whisper, hcaptcha-challenger)
    must be an installable extra so `pip install hydra-aci[solvers]` provisions
    them. They were vestigial -- imported by the local solver but in no extra."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    with (repo_root / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)

    extras = data.get("project", {}).get("optional-dependencies", {})
    solvers = extras.get("solvers", [])
    joined = " ".join(solvers).lower()
    assert "faster-whisper" in joined, f"faster-whisper missing from [solvers]: {solvers!r}"
    assert "hcaptcha-challenger" in joined, f"hcaptcha-challenger missing from [solvers]: {solvers!r}"


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is stdlib on Python >= 3.11 only")
def test_pyproject_mypy_section():
    """[tool.mypy] must set python_version and ignore_missing_imports."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    with (repo_root / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)

    mypy = data.get("tool", {}).get("mypy", {})
    assert mypy.get("python_version") == "3.11"
    assert mypy.get("ignore_missing_imports") is True


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is stdlib on Python >= 3.11 only")
def test_pyproject_coverage_source():
    """[tool.coverage.run] must set source = ['hydra_aci']."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    with (repo_root / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)

    coverage_source = data.get("tool", {}).get("coverage", {}).get("run", {}).get("source", [])
    assert "hydra_aci" in coverage_source
