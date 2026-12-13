"""Package metadata contracts for the public Hydra distribution."""

from __future__ import annotations

import tomllib
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_public_distribution_and_import_namespace_are_unambiguous() -> None:
    config = _pyproject()

    assert config["project"]["name"] == "hydra-aci"
    assert config["project"]["requires-python"] == ">=3.11,<3.14"
    assert config["tool"]["setuptools"]["packages"]["find"]["include"] == ["hydra_aci*"]
    assert config["tool"]["setuptools"]["dynamic"]["version"]["attr"] == "hydra_aci._version.__version__"


def test_supported_python_versions_and_framework_extra_are_explicit() -> None:
    project = _pyproject()["project"]

    classifiers = set(project["classifiers"])
    assert {
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
    } <= classifiers
    assert "frameworks" in project["optional-dependencies"]


def test_version_has_a_small_dependency_free_source_module() -> None:
    version_source = ROOT / "hydra_aci" / "_version.py"
    init_source = (ROOT / "hydra_aci" / "__init__.py").read_text(encoding="utf-8")

    assert version_source.is_file()
    assert "__version__" in version_source.read_text(encoding="utf-8")
    assert "from ._version import __version__" in init_source


def test_required_console_scripts_resolve_inside_the_package() -> None:
    scripts = _pyproject()["project"]["scripts"]

    assert {"hydra", "hydra-mcp", "hydra-connect", "hydra-daemon"} <= scripts.keys()
    for script_name, target in scripts.items():
        module, separator, callable_name = target.partition(":")
        assert separator == ":", script_name
        assert callable_name, script_name
        assert module.startswith("hydra_aci."), (script_name, target)


def test_every_public_console_script_has_a_built_artifact_smoke() -> None:
    scripts = set(_pyproject()["project"]["scripts"])
    verifier = (ROOT / "scripts" / "verify_release_artifact.py").read_text(encoding="utf-8")

    for script in scripts:
        assert script in verifier, f"{script} is missing from the built-artifact verifier"
    assert "shell=True" not in verifier
    assert "pip\", \"check" in verifier
    assert "doctor" in verifier
    assert "tools/list" in verifier


def test_dev_extra_contains_every_blocking_release_tool() -> None:
    dev = {
        re.split(r"[<>=!~\[]", requirement, maxsplit=1)[0]
        for requirement in _pyproject()["project"]["optional-dependencies"]["dev"]
    }

    assert {"pytest", "pytest-asyncio", "pytest-cov", "ruff", "mypy", "build"} <= dev


def test_compatibility_requirements_include_every_core_dependency() -> None:
    core = {
        re.split(r"[<>=!~\[]", requirement, maxsplit=1)[0]
        for requirement in _pyproject()["project"]["dependencies"]
    }
    compatibility = {
        re.split(r"[<>=!~\[]", line, maxsplit=1)[0]
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    }

    assert core <= compatibility
