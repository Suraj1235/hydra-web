"""Durable, artifact-bound trust decisions for upstream MCP integrations."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class MCPArtifactVerificationError(ValueError):
    """The configured launch artifact cannot safely match a trust decision."""


def default_trust_store_path() -> Path:
    """Return a platform-local state path that never writes into a mounted project."""

    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return root / "Hydra" / "state" / "mcp-trust.json"
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return root / "hydra" / "mcp-trust.json"


def _normalize_path(value: Optional[str], *, base: Optional[str] = None) -> Optional[str]:
    if not value:
        return None
    path = Path(value).expanduser()
    if base and not path.is_absolute():
        path = Path(base) / path
    return os.path.normcase(str(path.resolve(strict=False)))


def _resolve_command(value: Optional[str], *, base: Optional[str] = None) -> Optional[str]:
    if not value:
        return None
    command = str(value).strip()
    if any(char in command for char in ("/", "\\")) or Path(command).is_absolute():
        return _normalize_path(command, base=base)
    resolved = shutil.which(command)
    return _normalize_path(resolved) if resolved else os.path.normcase(command)


def _sha256_file(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    candidate = Path(path)
    if not candidate.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with candidate.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _normalize_url(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    parsed = urlsplit(value)
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    port = parsed.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        hostname = f"{hostname}:{port}"
    path = parsed.path or "/"
    query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    return urlunsplit((scheme, hostname, path, query, ""))


def _package_selector(command: Optional[str], args: tuple[str, ...]) -> Optional[str]:
    launcher = Path(command or "").name.lower().removesuffix(".exe").removesuffix(".cmd")
    if launcher not in {"npx", "uvx", "bunx", "pipx", "pnpm"}:
        return None
    candidates = list(args)
    if launcher == "pnpm" and candidates and candidates[0] == "dlx":
        candidates.pop(0)
    if launcher == "pipx" and candidates and candidates[0] == "run":
        candidates.pop(0)
    selector = next((item for item in candidates if item and not item.startswith("-")), None)
    if selector and not _is_exact_package_selector(selector, launcher=launcher):
        raise MCPArtifactVerificationError(
            f"mutable package selector {selector!r} is not eligible for persistent trust"
        )
    return selector


_EXACT_SEMVER_RE = re.compile(
    r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z"
)


def _is_exact_package_selector(selector: str, *, launcher: str) -> bool:
    if launcher == "uvx":
        _, separator, version = selector.rpartition("==")
        return bool(separator and _EXACT_SEMVER_RE.fullmatch(version))
    package, separator, version = selector.rpartition("@")
    return bool(package and separator and _EXACT_SEMVER_RE.fullmatch(version))


def _argument_file_hashes(
    args: tuple[str, ...],
    *,
    working_directory: Optional[str],
) -> tuple[tuple[str, str], ...]:
    artifacts: list[tuple[str, str]] = []
    for argument in args:
        if not argument or argument.startswith("-"):
            continue
        path = _normalize_path(argument, base=working_directory)
        digest = _sha256_file(path)
        if path and digest:
            artifacts.append((path, digest))
    return tuple(artifacts)


def _normalize_checksum(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    checksum = str(value).strip().lower()
    digest = checksum.split(":", 1)[1] if checksum.startswith("sha256:") else checksum
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise MCPArtifactVerificationError("declared checksum must be a complete SHA-256 digest")
    return f"sha256:{digest}"


@dataclass(frozen=True)
class MCPTrustSubject:
    """Normalized identity of one exact MCP executable or remote endpoint."""

    app_name: str
    command: Optional[str]
    executable_sha256: Optional[str]
    package_selector: Optional[str]
    args: tuple[str, ...]
    argument_files: tuple[tuple[str, str], ...]
    url: Optional[str]
    source_path: Optional[str]
    version: Optional[str]
    checksum: Optional[str]
    requested_env_keys: tuple[str, ...]
    working_directory: Optional[str]
    identity_id: str

    @classmethod
    def create(
        cls,
        *,
        app_name: str,
        command: Optional[str] = None,
        args: Iterable[str] = (),
        url: Optional[str] = None,
        source_path: Optional[str] = None,
        version: Optional[str] = None,
        checksum: Optional[str] = None,
        requested_env_keys: Iterable[str] = (),
        working_directory: Optional[str] = None,
    ) -> "MCPTrustSubject":
        normalized_source = _normalize_path(source_path)
        source_parent = str(Path(normalized_source).parent) if normalized_source else None
        normalized_cwd = _normalize_path(working_directory, base=source_parent)
        normalized_command = _resolve_command(command, base=normalized_cwd or source_parent)
        normalized_args = tuple(str(item) for item in args)
        executable_sha256 = _sha256_file(normalized_command)
        normalized_checksum = _normalize_checksum(checksum)
        normalized_package_selector = _package_selector(
            command,
            normalized_args,
        )
        normalized_argument_files = _argument_file_hashes(
            normalized_args,
            working_directory=normalized_cwd,
        )
        normalized_url = _normalize_url(url)
        normalized_version = str(version) if version is not None else None
        normalized_env_keys = tuple(
            sorted({str(item) for item in requested_env_keys})
        )
        if normalized_checksum:
            if executable_sha256 is None:
                raise MCPArtifactVerificationError(
                    "declared checksum cannot be verified because the executable is not readable"
                )
            if normalized_checksum != f"sha256:{executable_sha256}":
                raise MCPArtifactVerificationError("declared checksum does not match executable SHA-256")
        payload = {
            "app_name": str(app_name),
            "command": normalized_command,
            "executable_sha256": executable_sha256,
            "package_selector": normalized_package_selector,
            "args": normalized_args,
            "argument_files": normalized_argument_files,
            "url": normalized_url,
            "source_path": normalized_source,
            "version": normalized_version,
            "checksum": normalized_checksum,
            "requested_env_keys": normalized_env_keys,
            "working_directory": normalized_cwd,
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return cls(
            app_name=str(app_name),
            command=normalized_command,
            executable_sha256=executable_sha256,
            package_selector=normalized_package_selector,
            args=normalized_args,
            argument_files=normalized_argument_files,
            url=normalized_url,
            source_path=normalized_source,
            version=normalized_version,
            checksum=normalized_checksum,
            requested_env_keys=normalized_env_keys,
            working_directory=normalized_cwd,
            identity_id=f"mcp:{digest}",
        )


@dataclass(frozen=True)
class MCPTrustDecision:
    subject: MCPTrustSubject
    approved: bool
    approved_env_keys: tuple[str, ...]
    reason: str
    origin: str = "operator"


class MCPTrustStore:
    """Restricted local store of exact, non-secret MCP trust decisions."""

    def __init__(self, *, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else None
        self.decisions: list[MCPTrustDecision] = []
        self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        for item in payload.get("decisions", []) if isinstance(payload, dict) else []:
            try:
                subject_data = dict(item["subject"])
                subject_data["args"] = tuple(subject_data.get("args", ()))
                subject_data["argument_files"] = tuple(
                    tuple(artifact)
                    for artifact in subject_data.get("argument_files", ())
                )
                subject_data["requested_env_keys"] = tuple(
                    subject_data.get("requested_env_keys", ())
                )
                self.decisions.append(
                    MCPTrustDecision(
                        subject=MCPTrustSubject(**subject_data),
                        approved=bool(item["approved"]),
                        approved_env_keys=tuple(item.get("approved_env_keys", ())),
                        reason=str(item["reason"]),
                        origin=str(item.get("origin", "operator")),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue

    def _persist(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.parent.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        except OSError:
            pass
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps({"version": 1, "decisions": [asdict(item) for item in self.decisions]}, indent=2),
            encoding="utf-8",
        )
        try:
            temporary.chmod(stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        os.replace(temporary, self.path)
        try:
            self.path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    def approve(
        self,
        subject: MCPTrustSubject,
        *,
        approved_env_keys: Iterable[str] = (),
        reason: str,
        origin: str = "operator",
    ) -> MCPTrustDecision:
        if not reason.strip():
            raise ValueError("trust approval requires a non-empty reason")
        requested = set(subject.requested_env_keys)
        approved = {str(item) for item in approved_env_keys}
        unknown = approved - requested
        if unknown:
            raise ValueError(f"cannot approve unrequested environment keys: {', '.join(sorted(unknown))}")
        decision = MCPTrustDecision(
            subject=subject,
            approved=True,
            approved_env_keys=tuple(sorted(approved)),
            reason=reason.strip(),
            origin=origin,
        )
        self.decisions = [
            item for item in self.decisions if item.subject.identity_id != subject.identity_id
        ]
        self.decisions.append(decision)
        self._persist()
        return decision

    def revoke(self, subject: MCPTrustSubject) -> bool:
        original = len(self.decisions)
        self.decisions = [
            item for item in self.decisions if item.subject.identity_id != subject.identity_id
        ]
        changed = len(self.decisions) != original
        if changed:
            self._persist()
        return changed

    def decision_for(self, subject: MCPTrustSubject) -> Optional[MCPTrustDecision]:
        for decision in reversed(self.decisions):
            if decision.subject.identity_id == subject.identity_id and decision.approved:
                return decision
        return None

    def has_decision_for_app(self, app_name: str) -> bool:
        return any(item.subject.app_name == app_name for item in self.decisions)

    def safe_status(self) -> dict[str, Any]:
        return {
            "path": str(self.path) if self.path else None,
            "decision_count": len(self.decisions),
            "identity_ids": [item.subject.identity_id for item in self.decisions],
        }
