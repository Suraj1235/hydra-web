"""Security and reproducibility contracts for the universal plugin artifact."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "package_plugin.py"
PLUGIN_ROOT = ROOT / "claude-plugin"

REQUIRED_PLUGIN_FILES = {
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    ".mcp.json",
    "README.md",
    "launcher.py",
    "skills/hydra-operator/SKILL.md",
}


def _packager():
    assert SCRIPT.is_file(), "scripts/package_plugin.py must package the plugin"
    spec = importlib.util.spec_from_file_location("hydra_package_plugin", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _repo_copy(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    shutil.copytree(
        PLUGIN_ROOT,
        repo / "claude-plugin",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    return repo


def _archive_names(archive: Path) -> list[str]:
    with zipfile.ZipFile(archive) as bundle:
        return bundle.namelist()


def test_plugin_archive_is_byte_deterministic_and_normalized(tmp_path: Path) -> None:
    module = _packager()
    repo = _repo_copy(tmp_path)
    first = repo / "dist-a" / "hydra-universal-plugin.zip"
    second = repo / "dist-b" / "hydra-universal-plugin.zip"

    first_result = module.build_plugin_archive(repo, first)
    for index, path in enumerate(sorted((repo / "claude-plugin").rglob("*"))):
        if path.is_file():
            os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))
    second_result = module.build_plugin_archive(repo, second)

    assert first.read_bytes() == second.read_bytes()
    assert first_result.sha256 == second_result.sha256
    assert first_result.sha256 == hashlib.sha256(first.read_bytes()).hexdigest()
    assert first.with_suffix(".zip.sha256").read_text(encoding="ascii") == (
        f"{first_result.sha256}  {first.name}\n"
    )

    with zipfile.ZipFile(first) as bundle:
        assert bundle.comment == b""
        assert bundle.namelist() == sorted(bundle.namelist())
        for info in bundle.infolist():
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
            assert info.create_system == 3
            assert stat.S_IFMT(info.external_attr >> 16) == stat.S_IFREG
            assert stat.S_IMODE(info.external_attr >> 16) == 0o644
            assert info.compress_type == zipfile.ZIP_STORED
            assert info.extra == b""


def test_plugin_archive_contains_only_bundle_files_and_valid_manifests(
    tmp_path: Path,
) -> None:
    module = _packager()
    repo = _repo_copy(tmp_path)
    archive = repo / "dist" / "hydra-universal-plugin.zip"

    result = module.build_plugin_archive(repo, archive)
    verified = module.verify_plugin_archive(archive)
    names = _archive_names(archive)

    assert result.files == verified.files
    assert {
        name.removeprefix("claude-plugin/") for name in names
    } == REQUIRED_PLUGIN_FILES
    assert all(name.startswith("claude-plugin/") for name in names)
    with zipfile.ZipFile(archive) as bundle:
        for manifest in (
            "claude-plugin/.claude-plugin/plugin.json",
            "claude-plugin/.codex-plugin/plugin.json",
            "claude-plugin/.mcp.json",
        ):
            assert isinstance(json.loads(bundle.read(manifest)), dict)


@pytest.mark.parametrize(
    "relative_path",
    (
        "GTM.md",
        "plans/launch-plan.md",
        "private/operator-notes.txt",
        ".git/config",
        ".env.production",
        "credentials.json",
        "signing-key.pem",
    ),
)
def test_plugin_packaging_fails_closed_on_private_or_credential_files(
    tmp_path: Path, relative_path: str
) -> None:
    module = _packager()
    repo = _repo_copy(tmp_path)
    forbidden = repo / "claude-plugin" / relative_path
    forbidden.parent.mkdir(parents=True, exist_ok=True)
    forbidden.write_text("not for release", encoding="utf-8")

    with pytest.raises(module.PluginPackagingError, match="prohibited"):
        module.build_plugin_archive(repo, repo / "dist" / "plugin.zip")


@pytest.mark.parametrize(
    "payload",
    (
        '{"api_key": "' + "sk" + "-live-1234567890abcdefghijklmnop" + '"}',
        "Authorization: " + "Bearer " + "abcdefghijklmnopqrstuvwxyz123456",
        "-----BEGIN "
        + "PRIVATE KEY-----\nnot-a-real-key\n-----END "
        + "PRIVATE KEY-----",
        "Account" + "Key=" + "abcdefghijklmnopqrstuvwxyz0123456789+/=",
        "https://" + "agent:supersecret123456789@" + "example.test/api",
    ),
)
def test_plugin_packaging_rejects_embedded_credentials(
    tmp_path: Path, payload: str
) -> None:
    module = _packager()
    repo = _repo_copy(tmp_path)
    (repo / "claude-plugin" / "leak.txt").write_text(payload, encoding="utf-8")

    with pytest.raises(module.PluginPackagingError, match="credential"):
        module.build_plugin_archive(repo, repo / "dist" / "plugin.zip")


def test_plugin_packaging_rejects_standalone_high_entropy_token(tmp_path: Path) -> None:
    module = _packager()
    repo = _repo_copy(tmp_path)
    synthetic_token = base64.urlsafe_b64encode(
        hashlib.sha512(b"synthetic credential canary").digest()
    ).decode("ascii")
    (repo / "claude-plugin" / "leak.txt").write_text(synthetic_token, encoding="utf-8")

    with pytest.raises(module.PluginPackagingError, match="credential"):
        module.build_plugin_archive(repo, repo / "dist" / "plugin.zip")


def test_plugin_packaging_rejects_source_symlinks(tmp_path: Path) -> None:
    module = _packager()
    repo = _repo_copy(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("outside", encoding="utf-8")
    link = repo / "claude-plugin" / "linked-secret.txt"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable on this platform: {exc}")

    with pytest.raises(module.PluginPackagingError, match="symbolic link"):
        module.build_plugin_archive(repo, repo / "dist" / "plugin.zip")


def test_plugin_verifier_rejects_archive_symlink_members(tmp_path: Path) -> None:
    module = _packager()
    archive = tmp_path / "symlink.zip"
    info = zipfile.ZipInfo(
        "claude-plugin/linked-secret.txt", date_time=(1980, 1, 1, 0, 0, 0)
    )
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
        bundle.writestr(info, b"../outside-secret.txt")

    with pytest.raises(module.PluginPackagingError, match="non-regular"):
        module.verify_plugin_archive(archive)


@pytest.mark.parametrize(
    "member",
    (
        "../outside.txt",
        "/absolute.txt",
        "claude-plugin/../../outside.txt",
        "claude-plugin/C:\\outside.txt",
        "other-root/file.txt",
    ),
)
def test_plugin_verifier_rejects_archive_path_escape(
    tmp_path: Path, member: str
) -> None:
    module = _packager()
    archive = tmp_path / "malicious.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
        bundle.writestr(member, b"payload")

    with pytest.raises(module.PluginPackagingError):
        module.verify_plugin_archive(archive)


def test_plugin_packaging_cannot_write_inside_source_or_outside_repo(
    tmp_path: Path,
) -> None:
    module = _packager()
    repo = _repo_copy(tmp_path)

    for output in (
        repo / "claude-plugin" / "plugin.zip",
        tmp_path / "outside.zip",
        repo / "README.md",
    ):
        with pytest.raises(module.PluginPackagingError, match="output"):
            module.build_plugin_archive(repo, output)


def test_plugin_packaging_cli_builds_verifies_and_checks_sidecar(
    tmp_path: Path,
) -> None:
    repo = _repo_copy(tmp_path)
    script = repo / "scripts" / "package_plugin.py"
    script.parent.mkdir(parents=True)
    shutil.copy2(SCRIPT, script)
    archive = repo / "dist" / "hydra-universal-plugin.zip"

    build = subprocess.run(
        [sys.executable, str(script), "--output", str(archive)],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    assert json.loads(build.stdout)["ok"] is True

    verify = subprocess.run(
        [sys.executable, str(script), "--verify", str(archive)],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert verify.returncode == 0, verify.stdout + verify.stderr

    archive.with_suffix(".zip.sha256").write_text(
        f"{'0' * 64}  {archive.name}\n", encoding="ascii"
    )
    tampered = subprocess.run(
        [sys.executable, str(script), "--verify", str(archive)],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert tampered.returncode != 0
    assert "checksum does not match" in tampered.stderr
