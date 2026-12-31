"""Behavioral safety contracts for the private-to-public snapshot publisher."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Mapping

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "publish-public-snapshot.sh"


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def _init_repo(path: Path, files: dict[str, str]) -> None:
    path.mkdir(parents=True)
    _git(path, "init", "--initial-branch=main")
    _git(path, "config", "user.name", "Hydra Release Test")
    _git(path, "config", "user.email", "release-test@invalid.example")
    for relative_path, content in files.items():
        destination = path / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
    _git(path, "add", "--all")
    _git(path, "commit", "-m", "fixture")


def _git_bash() -> str:
    if os.name == "nt":
        candidates: list[Path] = []
        git_executable = shutil.which("git")
        if git_executable:
            git_path = Path(git_executable).resolve()
            if git_path.parent.name.lower() in {"bin", "cmd"}:
                git_root = git_path.parent.parent
                candidates.extend((git_root / "bin/bash.exe", git_root / "usr/bin/bash.exe"))

        for environment_name in ("ProgramFiles", "ProgramFiles(x86)"):
            program_files = os.environ.get(environment_name)
            if program_files:
                git_root = Path(program_files) / "Git"
                candidates.extend((git_root / "bin/bash.exe", git_root / "usr/bin/bash.exe"))
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            git_root = Path(local_app_data) / "Programs/Git"
            candidates.extend((git_root / "bin/bash.exe", git_root / "usr/bin/bash.exe"))

        for candidate in dict.fromkeys(candidates):
            if candidate.is_file():
                return str(candidate)
        pytest.skip("Git Bash is required to exercise the release publisher on Windows")

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is required to exercise the release publisher")
    return bash


def _fixture_repositories(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "source"
    public_seed = tmp_path / "public-seed"
    remote = tmp_path / "public.git"

    _init_repo(
        source,
        {
            "README.md": "safe source snapshot\n",
            "assets/current.md": "current\n",
            "internal/operator-notes.md": "must stay private\n",
            "scripts/publish-public-snapshot.sh": SCRIPT.read_text(encoding="utf-8"),
        },
    )
    _init_repo(
        public_seed,
        {
            "README.md": "old public snapshot\n",
            "assets/removed-upstream.md": "deleted in source\n",
        },
    )
    _git(tmp_path, "init", "--bare", str(remote))
    _git(public_seed, "remote", "add", "origin", str(remote))
    _git(public_seed, "push", "origin", "main")
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    return source, remote


def _publish(
    source: Path,
    remote: Path,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    script = source / "scripts" / "publish-public-snapshot.sh"
    assert "HYDRA_PUBLIC_REMOTE" in script.read_text(encoding="utf-8"), (
        "publisher must support a test-scoped local remote before this test may execute it"
    )
    env = os.environ.copy()
    env["HYDRA_PUBLIC_REMOTE"] = remote.as_posix()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [_git_bash(), script.as_posix()],
        cwd=source,
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _remote_paths(remote: Path) -> set[str]:
    result = _git(remote, "ls-tree", "-r", "--name-only", "main")
    return set(result.stdout.splitlines())


def test_publisher_uses_an_explicit_allowlist_and_never_blindly_stages() -> None:
    script = SCRIPT.read_text(encoding="utf-8")

    assert "PUBLIC_ALLOWLIST=(" in script
    assert 'archive --format=tar "$REF" |' not in script
    assert "git add -A" not in script


def test_publisher_excludes_unknown_paths_and_preserves_source_deletions(tmp_path: Path) -> None:
    source, remote = _fixture_repositories(tmp_path)

    result = _publish(source, remote)

    assert result.returncode == 0, result.stderr
    assert _remote_paths(remote) == {
        "README.md",
        "assets/current.md",
        "scripts/publish-public-snapshot.sh",
    }
    assert _git(remote, "show", "main:README.md").stdout == "safe source snapshot\n"


@pytest.mark.parametrize(
    "private_path",
    [
        "HYDRA_MASTER_FIX_PLAN.md",
        "private/operator-notes.md",
        "hydra_aci/operator-token.json",
        "certificates/operator.pem",
    ],
)
def test_publisher_refuses_private_tracked_paths(tmp_path: Path, private_path: str) -> None:
    source, remote = _fixture_repositories(tmp_path)
    destination = source / private_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("synthetic private fixture\n", encoding="utf-8")
    _git(source, "add", "--force", "--", private_path)
    _git(source, "commit", "-m", "add forbidden fixture")
    before = _git(remote, "rev-parse", "main").stdout.strip()

    result = _publish(source, remote)

    assert result.returncode != 0
    assert "refusing public snapshot" in result.stderr.lower()
    assert _git(remote, "rev-parse", "main").stdout.strip() == before


def test_publisher_rejects_secret_content_without_echoing_it(tmp_path: Path) -> None:
    source, remote = _fixture_repositories(tmp_path)
    canary = "sk-" + "A" * 48
    (source / "assets/current.md").write_text(f"accidental={canary}\n", encoding="utf-8")
    _git(source, "add", "assets/current.md")
    _git(source, "commit", "-m", "add synthetic secret canary")

    result = _publish(source, remote)

    assert result.returncode != 0
    assert "potential secret" in result.stderr.lower()
    assert canary not in result.stdout
    assert canary not in result.stderr


def test_publisher_pins_source_commit_before_public_clone(tmp_path: Path) -> None:
    source, remote = _fixture_repositories(tmp_path)
    reviewed_commit = _git(source, "rev-parse", "HEAD").stdout.strip()
    (source / "README.md").write_text("unreviewed concurrent snapshot\n", encoding="utf-8")
    _git(source, "add", "README.md")
    _git(source, "commit", "-m", "concurrent source advance")
    advanced_commit = _git(source, "rev-parse", "HEAD").stdout.strip()
    _git(source, "update-ref", "refs/heads/main", reviewed_commit, advanced_commit)

    bash_env = tmp_path / "git-clone-hook.sh"
    bash_env.write_text(
        "git() {\n"
        "  if [[ \"${1:-}\" == \"clone\" ]]; then\n"
        "    \"$HYDRA_REAL_GIT\" -C \"$HYDRA_TEST_SOURCE\" update-ref "
        "refs/heads/main \"$HYDRA_TEST_ADVANCE_TO\"\n"
        "  fi\n"
        "  \"$HYDRA_REAL_GIT\" \"$@\"\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    real_git = shutil.which("git")
    assert real_git is not None

    result = _publish(
        source,
        remote,
        extra_env={
            "HYDRA_REAL_GIT": Path(real_git).as_posix(),
            "HYDRA_TEST_SOURCE": source.as_posix(),
            "HYDRA_TEST_ADVANCE_TO": advanced_commit,
            "BASH_ENV": bash_env.as_posix(),
        },
    )

    assert result.returncode == 0, result.stderr
    assert _git(source, "rev-parse", "main").stdout.strip() == advanced_commit
    assert _git(remote, "show", "main:README.md").stdout == "safe source snapshot\n"


@pytest.mark.parametrize(
    "payload",
    [
        b"binary-prefix\x00sk-" + b"A" * 48,
        b"github_pat_" + b"B" * 64,
        ("github_pat_" + "C" * 64).encode("utf-16"),
    ],
    ids=["nul-binary", "github-fine-grained-pat", "utf16-github-pat"],
)
def test_publisher_scans_binary_and_utf16_secret_content(
    tmp_path: Path,
    payload: bytes,
) -> None:
    source, remote = _fixture_repositories(tmp_path)
    canary_path = source / "assets/current.md"
    canary_path.write_bytes(payload)
    _git(source, "add", "assets/current.md")
    _git(source, "commit", "-m", "add encoded synthetic secret")
    before = _git(remote, "rev-parse", "main").stdout.strip()

    result = _publish(source, remote)

    assert result.returncode != 0
    assert "potential secret" in result.stderr.lower()
    assert _git(remote, "rev-parse", "main").stdout.strip() == before


@pytest.mark.skipif(os.name != "nt", reason="Windows Bash selection contract")
def test_git_bash_prefers_git_installation_over_windows_subsystem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_root = tmp_path / "PortableGit"
    git_executable = git_root / "cmd/git.exe"
    git_bash = git_root / "bin/bash.exe"
    wsl_bash = tmp_path / "Windows/System32/bash.exe"
    for executable in (git_executable, git_bash, wsl_bash):
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.touch()

    def fake_which(command: str) -> str | None:
        if command == "git":
            return str(git_executable)
        if command == "bash":
            return str(wsl_bash)
        return None

    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty-program-files"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty-program-files-x86"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local-app-data"))
    monkeypatch.setattr(shutil, "which", fake_which)

    assert Path(_git_bash()).resolve() == git_bash.resolve()


@pytest.mark.skipif(os.name != "nt", reason="Windows Bash selection contract")
def test_git_bash_never_falls_back_to_wsl_bash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wsl_bash = tmp_path / "Windows/System32/bash.exe"
    wsl_bash.parent.mkdir(parents=True)
    wsl_bash.touch()

    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty-program-files"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty-program-files-x86"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local-app-data"))
    monkeypatch.setattr(
        shutil,
        "which",
        lambda command: str(wsl_bash) if command == "bash" else None,
    )

    with pytest.raises(pytest.skip.Exception, match="Git Bash"):
        _git_bash()
