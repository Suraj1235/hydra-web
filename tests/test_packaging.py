"""
Tests for packaging metadata correctness (task D1 / plan P3-5, P5-3).

Checks:
- hydra_aci.__version__ is a 0.x string (honest pre-1.0 label)
- pyproject.toml declares 'mcp' as a runtime dependency (py>=3.11 only,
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
def test_pyproject_mcp_in_deps():
    """pyproject.toml must list 'mcp' as a runtime (core) dependency: ``hydra-mcp`` needs it."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    pyproject_path = repo_root / "pyproject.toml"

    assert pyproject_path.exists(), f"pyproject.toml not found at {pyproject_path}"

    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)

    deps = data.get("project", {}).get("dependencies", [])
    dep_names = [d.split("[")[0].split(">=")[0].split("==")[0].strip().lower() for d in deps]

    assert "mcp" in dep_names, (
        f"'mcp' not found in [project.dependencies]. Got: {deps!r}"
    )


def test_pyyaml_is_a_base_dependency_in_both_manifests():
    """OpenAPI specs are often YAML; without PyYAML a plain install cannot read them."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))

    assert any(dep.lower().startswith("pyyaml") for dep in data["project"]["dependencies"])
    assert "pyyaml" in (repo_root / "requirements.txt").read_text(encoding="utf-8").lower()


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

    assert scripts == {
        "hydra": "hydra_aci.cli:main",
        "hydra-mcp": "hydra_aci.cli.commands:mcp_main",
        "hydra-connect": "hydra_aci.cli.connect:main",
        "hydra-setup": "hydra_aci.cli.connect:setup_main",
    }


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is stdlib on Python >= 3.11 only")
def test_pyproject_ships_the_data_files_the_package_reads():
    """The old tool schemas and the web UI's files must be in the wheel."""
    import tomllib
    import pathlib

    repo_root = pathlib.Path(__file__).parent.parent
    with (repo_root / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)

    pkg_data = data["tool"]["setuptools"]["package-data"]["hydra_aci"]
    assert pkg_data == ["core/surfaces/*.json", "ui/static/*"]
    assert (repo_root / "hydra_aci" / "core" / "surfaces" / "compat_tools.json").is_file()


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
