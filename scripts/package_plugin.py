"""Build and verify Hydra's deterministic universal plugin release bundle."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
from typing import NamedTuple
import zipfile


ARCHIVE_ROOT = "claude-plugin"
DEFAULT_ARCHIVE = "hydra-universal-plugin.zip"
FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
MAX_FILES = 256
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024

REQUIRED_FILES = frozenset(
    {
        ".claude-plugin/plugin.json",
        ".codex-plugin/plugin.json",
        ".mcp.json",
        "README.md",
        "launcher.py",
        "skills/hydra-operator/SKILL.md",
    }
)
_TRANSIENT_PARTS = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache"})
_TEXT_SUFFIXES = frozenset(
    {"", ".json", ".md", ".py", ".txt", ".toml", ".yaml", ".yml"}
)
_CREDENTIAL_FILE_NAMES = frozenset(
    {
        "credentials",
        "credentials.json",
        "id_ed25519",
        "id_rsa",
        "secrets",
        "secrets.json",
        "token",
        "token.json",
    }
)
_CREDENTIAL_SUFFIXES = frozenset({".key", ".p12", ".pem", ".pfx"})
_PRIVATE_SEGMENTS = frozenset({".private", "gtm", "plans", "private"})
_REPOSITORY_SEGMENTS = frozenset({".git", ".hg", ".svn"})
_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")
_SECRET_PATTERNS = (
    re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE),
    re.compile(
        rb"\bAuthorization\s*[:=]\s*Bearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE
    ),
    re.compile(rb"\bAccountKey\s*=\s*[A-Za-z0-9+/=]{16,}", re.IGNORECASE),
    re.compile(rb"https?://[^/\s:@]+:[^/\s@]{8,}@", re.IGNORECASE),
    re.compile(
        rb"\b(?:github_pat_|gh[pousr]_|sk-(?:ant-|proj-|live-)?|AIza)[A-Za-z0-9._-]{16,}"
    ),
)
_ASSIGNED_SECRET = re.compile(
    r"""(?ix)
    \b(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|password|secret)
    \b[\"']?\s*[:=]\s*[\"']?
    ([A-Za-z0-9._~+/=-]{16,})
    """
)
_HIGH_ENTROPY_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]{40,}={0,2})(?![A-Za-z0-9_-])"
)


class PluginPackagingError(RuntimeError):
    """Raised when the plugin source or archive violates release policy."""


class PluginArtifact(NamedTuple):
    path: Path
    sha256: str
    files: tuple[str, ...]
    size: int


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _validate_relative_name(name: str) -> PurePosixPath:
    if not name or "\\" in name or any(ord(char) < 32 for char in name):
        raise PluginPackagingError(f"unsafe plugin path: {name!r}")
    relative = PurePosixPath(name)
    if relative.is_absolute() or not relative.parts:
        raise PluginPackagingError(f"unsafe plugin path: {name!r}")
    if any(part in {"", ".", ".."} or ":" in part for part in relative.parts):
        raise PluginPackagingError(f"unsafe plugin path: {name!r}")
    return relative


def _prohibited_path(relative: PurePosixPath) -> str | None:
    lowered = tuple(part.casefold() for part in relative.parts)
    name = lowered[-1]
    if any(part in _PRIVATE_SEGMENTS for part in lowered):
        return "private plan or GTM path"
    if any(part in _REPOSITORY_SEGMENTS for part in lowered):
        return "repository metadata path"
    if name.startswith(".env"):
        return "environment credential file"
    if (
        name in _CREDENTIAL_FILE_NAMES
        or PurePosixPath(name).suffix in _CREDENTIAL_SUFFIXES
    ):
        return "credential file"
    tokens = {token for token in _TOKEN_SPLIT.split(name) if token}
    if "gtm" in tokens:
        return "GTM file"
    if "plan" in tokens and PurePosixPath(name).suffix in {".md", ".txt"}:
        return "private plan file"
    return None


def _scan_credentials(data: bytes, relative: PurePosixPath) -> None:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(data):
            raise PluginPackagingError(
                f"credential-like content detected in {relative.as_posix()}"
            )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PluginPackagingError(
            f"unsupported non-text plugin file: {relative.as_posix()}"
        ) from exc
    if _ASSIGNED_SECRET.search(text):
        raise PluginPackagingError(
            f"credential-like assignment detected in {relative.as_posix()}"
        )
    for match in _HIGH_ENTROPY_TOKEN.finditer(text):
        token = match.group(1).rstrip("=")
        if not (
            any(char.isupper() for char in token)
            and any(char.islower() for char in token)
            and any(char.isdigit() for char in token)
            and len(set(token)) >= 16
        ):
            continue
        counts = Counter(token)
        entropy = -sum(
            (count / len(token)) * math.log2(count / len(token))
            for count in counts.values()
        )
        if entropy >= 4.0:
            raise PluginPackagingError(
                f"credential-like high-entropy token detected in {relative.as_posix()}"
            )


def _read_source_files(source: Path) -> list[tuple[PurePosixPath, bytes]]:
    source = source.resolve(strict=True)
    files: list[tuple[PurePosixPath, bytes]] = []
    total_size = 0

    for directory, directory_names, file_names in os.walk(source, followlinks=False):
        current = Path(directory)
        for name in tuple(directory_names):
            child = current / name
            if child.is_symlink():
                raise PluginPackagingError(
                    f"symbolic link is prohibited in plugin source: {child}"
                )
        directory_names[:] = sorted(
            name for name in directory_names if name not in _TRANSIENT_PARTS
        )

        for name in sorted(file_names):
            path = current / name
            if name.endswith((".pyc", ".pyo")) or name == ".DS_Store":
                continue
            if path.is_symlink():
                raise PluginPackagingError(
                    f"symbolic link is prohibited in plugin source: {path}"
                )
            resolved = path.resolve(strict=True)
            if not _is_relative_to(resolved, source) or not resolved.is_file():
                raise PluginPackagingError(f"plugin source escaped its root: {path}")

            relative = _validate_relative_name(path.relative_to(source).as_posix())
            reason = _prohibited_path(relative)
            if reason is not None:
                raise PluginPackagingError(
                    f"prohibited {reason}: {relative.as_posix()}"
                )
            if relative.suffix.casefold() not in _TEXT_SUFFIXES:
                raise PluginPackagingError(
                    f"unsupported plugin file type: {relative.as_posix()}"
                )

            size = resolved.stat().st_size
            if size > MAX_FILE_BYTES:
                raise PluginPackagingError(
                    f"plugin file exceeds {MAX_FILE_BYTES} bytes: {relative.as_posix()}"
                )
            data = resolved.read_bytes()
            _scan_credentials(data, relative)
            total_size += len(data)
            if total_size > MAX_TOTAL_BYTES:
                raise PluginPackagingError(
                    f"plugin bundle exceeds {MAX_TOTAL_BYTES} uncompressed bytes"
                )
            files.append((relative, data))

    files.sort(key=lambda item: item[0].as_posix())
    if len(files) > MAX_FILES:
        raise PluginPackagingError(f"plugin bundle exceeds {MAX_FILES} files")
    available = {relative.as_posix() for relative, _ in files}
    missing = sorted(REQUIRED_FILES - available)
    if missing:
        raise PluginPackagingError(
            f"required plugin files are missing: {', '.join(missing)}"
        )
    if len({name.casefold() for name in available}) != len(available):
        raise PluginPackagingError(
            "plugin paths collide on case-insensitive filesystems"
        )
    return files


def _safe_output(repo_root: Path, source: Path, output: Path) -> Path:
    root = repo_root.resolve(strict=True)
    resolved = output.resolve(strict=False)
    if not _is_relative_to(resolved, root):
        raise PluginPackagingError("output must remain inside the repository")
    if _is_relative_to(resolved, source):
        raise PluginPackagingError("output cannot be written inside plugin source")
    return resolved


def _archive_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=FIXED_TIMESTAMP)
    info.create_system = 3
    info.compress_type = zipfile.ZIP_STORED
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    info.internal_attr = 0
    info.extra = b""
    info.comment = b""
    return info


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def build_plugin_archive(repo_root: Path, output: Path) -> PluginArtifact:
    """Build the fixed-root plugin ZIP and a matching SHA-256 sidecar."""

    root = repo_root.resolve(strict=True)
    source = (root / ARCHIVE_ROOT).resolve(strict=True)
    if not source.is_dir() or not _is_relative_to(source, root):
        raise PluginPackagingError(
            "claude-plugin source must be a repository directory"
        )
    if output.suffix.casefold() != ".zip":
        raise PluginPackagingError("output must use the .zip extension")
    destination = _safe_output(root, source, output)
    source_files = _read_source_files(source)

    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    os.close(handle)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(
            temporary,
            mode="w",
            compression=zipfile.ZIP_STORED,
            allowZip64=False,
            strict_timestamps=True,
        ) as bundle:
            for relative, data in source_files:
                name = f"{ARCHIVE_ROOT}/{relative.as_posix()}"
                bundle.writestr(_archive_info(name), data)
        temporary.replace(destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise

    verified = verify_plugin_archive(destination)
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    sidecar = destination.with_suffix(destination.suffix + ".sha256")
    _safe_output(root, source, sidecar)
    _atomic_write(sidecar, f"{digest}  {destination.name}\n".encode("ascii"))
    return PluginArtifact(
        destination, digest, verified.files, destination.stat().st_size
    )


def _relative_archive_name(name: str) -> PurePosixPath:
    normalized = _validate_relative_name(name)
    if len(normalized.parts) < 2 or normalized.parts[0] != ARCHIVE_ROOT:
        raise PluginPackagingError(
            f"archive member is outside {ARCHIVE_ROOT}/: {name!r}"
        )
    return PurePosixPath(*normalized.parts[1:])


def verify_plugin_archive(archive: Path) -> PluginArtifact:
    """Fail closed unless *archive* is a safe, normalized plugin bundle."""

    archive = archive.resolve(strict=True)
    names: list[str] = []
    relative_names: set[str] = set()
    total_size = 0
    try:
        with zipfile.ZipFile(archive) as bundle:
            if bundle.comment:
                raise PluginPackagingError("plugin archive comment must be empty")
            infos = bundle.infolist()
            if len(infos) > MAX_FILES:
                raise PluginPackagingError(f"plugin archive exceeds {MAX_FILES} files")
            for info in infos:
                relative = _relative_archive_name(info.filename)
                relative_name = relative.as_posix()
                if info.is_dir():
                    raise PluginPackagingError(
                        f"directory entries are prohibited: {info.filename}"
                    )
                if info.flag_bits & 0x1:
                    raise PluginPackagingError(
                        f"encrypted member is prohibited: {info.filename}"
                    )
                mode = info.external_attr >> 16
                if stat.S_IFMT(mode) != stat.S_IFREG:
                    raise PluginPackagingError(
                        f"non-regular archive member: {info.filename}"
                    )
                if info.date_time != FIXED_TIMESTAMP or stat.S_IMODE(mode) != 0o644:
                    raise PluginPackagingError(
                        f"non-deterministic metadata: {info.filename}"
                    )
                if (
                    info.compress_type != zipfile.ZIP_STORED
                    or info.extra
                    or info.comment
                ):
                    raise PluginPackagingError(
                        f"non-deterministic ZIP entry: {info.filename}"
                    )
                reason = _prohibited_path(relative)
                if reason is not None:
                    raise PluginPackagingError(f"prohibited {reason}: {relative_name}")
                if relative.suffix.casefold() not in _TEXT_SUFFIXES:
                    raise PluginPackagingError(
                        f"unsupported plugin file type: {relative_name}"
                    )
                if info.file_size > MAX_FILE_BYTES:
                    raise PluginPackagingError(
                        f"archive member is too large: {info.filename}"
                    )
                data = bundle.read(info)
                _scan_credentials(data, relative)
                total_size += len(data)
                if total_size > MAX_TOTAL_BYTES:
                    raise PluginPackagingError("plugin archive exceeds its size budget")
                names.append(info.filename)
                if relative_name.casefold() in {
                    name.casefold() for name in relative_names
                }:
                    raise PluginPackagingError(
                        f"duplicate or case-colliding archive member: {info.filename}"
                    )
                relative_names.add(relative_name)
    except zipfile.BadZipFile as exc:
        raise PluginPackagingError(f"invalid plugin ZIP: {archive}") from exc

    if names != sorted(names):
        raise PluginPackagingError("plugin archive members are not sorted")
    missing = sorted(REQUIRED_FILES - relative_names)
    if missing:
        raise PluginPackagingError(
            f"required plugin files are missing: {', '.join(missing)}"
        )

    with zipfile.ZipFile(archive) as bundle:
        for manifest in (
            f"{ARCHIVE_ROOT}/.claude-plugin/plugin.json",
            f"{ARCHIVE_ROOT}/.codex-plugin/plugin.json",
            f"{ARCHIVE_ROOT}/.mcp.json",
        ):
            try:
                parsed = json.loads(bundle.read(manifest))
            except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise PluginPackagingError(
                    f"invalid JSON manifest: {manifest}"
                ) from exc
            if not isinstance(parsed, dict):
                raise PluginPackagingError(
                    f"manifest must contain a JSON object: {manifest}"
                )

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return PluginArtifact(archive, digest, tuple(names), archive.stat().st_size)


def _verify_checksum(artifact: PluginArtifact) -> None:
    sidecar = artifact.path.with_suffix(artifact.path.suffix + ".sha256")
    if not sidecar.exists():
        return
    expected = f"{artifact.sha256}  {artifact.path.name}\n"
    try:
        actual = sidecar.read_text(encoding="ascii")
    except UnicodeDecodeError as exc:
        raise PluginPackagingError("plugin checksum must be ASCII") from exc
    if actual != expected:
        raise PluginPackagingError("plugin checksum does not match the archive")


def _summary(artifact: PluginArtifact) -> str:
    return json.dumps(
        {
            "artifact": artifact.path.name,
            "files": len(artifact.files),
            "ok": True,
            "sha256": artifact.sha256,
            "size": artifact.size,
        },
        sort_keys=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--output", type=Path)
    operation.add_argument("--verify", type=Path)
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    try:
        if args.verify is not None:
            artifact = verify_plugin_archive(args.verify)
            _verify_checksum(artifact)
        else:
            output = args.output or repo_root / "dist" / DEFAULT_ARCHIVE
            artifact = build_plugin_archive(repo_root, output)
    except (OSError, PluginPackagingError) as exc:
        parser.error(str(exc))
    print(_summary(artifact))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
