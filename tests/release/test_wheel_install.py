"""Built-wheel contracts independent of editable source checkouts."""

from __future__ import annotations

import configparser
import shutil
import subprocess
import sys
import tarfile
import venv
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]

# Minimal set of ROOT entries needed to build the sdist/wheel. Building from a
# private per-test copy (rather than cwd=ROOT) means concurrent `-n auto`
# workers never share setuptools' intermediate `build/` directory or
# `*.egg-info` — each build gets its own isolated tree, so there is no
# "file is being used by another process" collision (WinError 183/32) between
# workers, and no clean-race from a shared rmtree.
_SOURCE_ENTRIES = ("pyproject.toml", "README.md", "LICENSE", "hydra_aci")

_IGNORE_PATTERNS = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")


def _isolated_source_copy(tmp_path: Path) -> Path:
    """Copy the minimal buildable source tree into *tmp_path* and return it.

    Each caller (each test invocation) gets a unique ``tmp_path`` from
    pytest, so builds run in fully independent directories with their own
    private ``build/`` and ``*.egg-info`` intermediates.
    """
    src_root = tmp_path / "src"
    src_root.mkdir(parents=True, exist_ok=True)
    for entry in _SOURCE_ENTRIES:
        source = ROOT / entry
        dest = src_root / entry
        if source.is_dir():
            shutil.copytree(source, dest, ignore=_IGNORE_PATTERNS)
        else:
            shutil.copy2(source, dest)
    return src_root


def _build_wheel(tmp_path: Path) -> Path:
    src_root = _isolated_source_copy(tmp_path / "src-wheel")
    out_dir = tmp_path / "out-wheel"
    out_dir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            ".",
            "--no-deps",
            "--wheel-dir",
            str(out_dir),
        ],
        cwd=src_root,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    wheels = tuple(out_dir.glob("*.whl"))
    assert len(wheels) == 1
    return wheels[0]


def _build_sdist(tmp_path: Path) -> Path:
    src_root = _isolated_source_copy(tmp_path / "src-sdist")
    out_dir = tmp_path / "out-sdist"
    out_dir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--sdist",
            "--outdir",
            str(out_dir),
        ],
        cwd=src_root,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    sdists = tuple(out_dir.glob("*.tar.gz"))
    assert len(sdists) == 1
    return sdists[0]


def test_every_console_script_module_is_packaged(tmp_path: Path) -> None:
    wheel = _build_wheel(tmp_path)

    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        entry_points_name = next(name for name in names if name.endswith(".dist-info/entry_points.txt"))
        parser = configparser.ConfigParser()
        parser.read_string(archive.read(entry_points_name).decode("utf-8"))

        for script_name, target in parser["console_scripts"].items():
            module = target.partition(":")[0]
            module_path = module.replace(".", "/")
            assert (
                f"{module_path}.py" in names or f"{module_path}/__init__.py" in names
            ), f"{script_name} points to unpackaged module {module}"


def test_wheel_contains_the_public_readme_assets(tmp_path: Path) -> None:
    wheel = _build_wheel(tmp_path)

    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        assert any(name.endswith(".dist-info/METADATA") for name in names)
        assert "hydra_aci/__init__.py" in names
        assert "hydra_aci/_version.py" in names


def test_sdist_contains_rebuildable_public_sources_only(tmp_path: Path) -> None:
    sdist = _build_sdist(tmp_path)

    with tarfile.open(sdist, "r:gz") as archive:
        names = {name.replace("\\", "/") for name in archive.getnames()}

    assert any(name.endswith("/pyproject.toml") for name in names)
    assert any(name.endswith("/README.md") for name in names)
    assert any(name.endswith("/hydra_aci/_version.py") for name in names)
    assert not any("/benchmarks/results/" in name for name in names)
    assert not any("/private/" in name for name in names)


def test_wheel_resolves_from_isolated_install_without_checkout_sources(
    tmp_path: Path,
) -> None:
    wheel = _build_wheel(tmp_path)
    environment = tmp_path / "venv"
    venv.EnvBuilder(with_pip=True).create(environment)
    python = environment / (
        "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    )
    install = subprocess.run(
        [str(python), "-m", "pip", "install", "--no-deps", str(wheel)],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert install.returncode == 0, install.stdout + install.stderr

    probe = subprocess.run(
        [
            str(python),
            "-I",
            "-c",
            (
                "import importlib.util, pathlib; "
                "spec = importlib.util.find_spec('hydra_aci'); "
                "assert spec is not None and spec.origin is not None; "
                "print(pathlib.Path(spec.origin).resolve())"
            ),
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    origin = Path(probe.stdout.strip()).resolve()
    assert origin.is_relative_to(environment.resolve())
    assert not origin.is_relative_to(ROOT.resolve())
