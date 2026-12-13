"""hydra_aci.runtime.assets — signed, versioned, lazily-installed Hydra
release assets (plan.md Task 3A steps 3-4).

``AssetManager`` downloads a described :class:`AssetProfile` atomically into
the platform data directory, verifies its sha256/size BEFORE activation,
never executes an unverified partial file, reuses a verified install across
sessions (works from local cache when Hydra's asset host is unreachable),
and rolls back a bad/interrupted upgrade to the previous verified version
(kept alongside in a version-suffixed directory, never overwritten in
place).

All network I/O for the download goes through an injected
:class:`hydra_aci.egress.EgressPolicy`-shaped object's ``fetch()`` coroutine
-- this module never opens its own httpx/urllib client, reusing the
existing SSRF-safe pinned-DNS request path rather than re-implementing it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform as _platform
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import platformdirs


class AssetVerificationError(RuntimeError):
    """A downloaded/installed asset failed its sha256/size verification."""


class AssetPlatformMismatch(RuntimeError):
    """The asset profile's platform/arch does not match the running machine."""


class AssetHostUnavailable(RuntimeError):
    """The asset host could not be reached and no verified local copy exists."""


def _current_platform_tag() -> str:
    system = _platform.system().lower()
    if system == "windows":
        return "win-x64"
    if system == "darwin":
        machine = _platform.machine().lower()
        return "macos-arm64" if machine in ("arm64", "aarch64") else "macos-x64"
    if system == "linux":
        return "linux-x64"
    return system


@dataclass(frozen=True)
class AssetProfile:
    """A signed, versioned, platform-scoped downloadable Hydra asset."""

    name: str
    version: str
    url: str
    sha256: str
    size_bytes: int
    license: str = "unknown"
    # "any" | "win-x64" | "linux-x64" | "macos-arm64" | "macos-x64"
    platform: str = "any"
    arch: str = "any"
    compatible_hydra_version_range: str = "*"

    def matches_current_platform(self) -> bool:
        if self.platform == "any":
            return True
        return self.platform == _current_platform_tag()


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _assets_root() -> Path:
    override = os.environ.get("HYDRA_ASSETS_DIR")
    if override:
        return Path(override)
    return Path(platformdirs.user_data_dir("hydra-aci", appauthor=False)) / "assets"


class AssetManager:
    """Download/verify/activate/rollback lifecycle for signed Hydra assets."""

    def __init__(
        self,
        *,
        egress: Any,
        root: Optional[Path] = None,
        emit_event: Optional[Callable[[str, dict], None]] = None,
    ) -> None:
        self._egress = egress
        self._root = Path(root) if root is not None else _assets_root()
        self._emit_event = emit_event

    # ------------------------------------------------------------------
    # Paths
    # ------------------------------------------------------------------
    def _asset_dir(self, profile: AssetProfile) -> Path:
        return self._root / profile.name

    def _version_dir(self, profile: AssetProfile) -> Path:
        return self._asset_dir(profile) / profile.version

    def _partial_path(self, profile: AssetProfile) -> Path:
        return self._asset_dir(profile) / f"{profile.version}.partial"

    def _lock_path(self, profile: AssetProfile) -> Path:
        return self._asset_dir(profile) / ".lock"

    def _current_pointer_path(self, profile: AssetProfile) -> Path:
        return self._asset_dir(profile) / "current.json"

    def _previous_pointer_path(self, profile: AssetProfile) -> Path:
        return self._asset_dir(profile) / "previous.json"

    def activated_path(self, profile: AssetProfile) -> Path:
        """The final activated file path once *profile* is verified-installed."""
        return self._version_dir(profile) / profile.name

    def _emit(self, phase: str, profile: AssetProfile, **extra: Any) -> None:
        if self._emit_event is None:
            return
        try:
            self._emit_event(
                "asset_install",
                {"phase": phase, "name": profile.name, "version": profile.version, **extra},
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Public surface
    # ------------------------------------------------------------------
    def is_installed(self, profile: AssetProfile) -> bool:
        return self.activated_path(profile).exists()

    def verify(self, profile: AssetProfile) -> bool:
        """Re-checksum an existing install -- catches on-disk corruption on
        reuse, not only at download time."""
        path = self.activated_path(profile)
        if not path.exists():
            return False
        try:
            if path.stat().st_size != profile.size_bytes:
                return False
            return _sha256_of(path) == profile.sha256.lower()
        except OSError:
            return False

    async def ensure(self, profile: AssetProfile) -> Path:
        """Return a verified local path, downloading only if not cached."""
        if self.is_installed(profile) and self.verify(profile):
            return self.activated_path(profile)
        return await self.install(profile)

    async def install(self, profile: AssetProfile) -> Path:
        """Atomically download, verify, and activate *profile*.

        Never executes/activates a partial or checksum-mismatched file.
        """
        if not profile.matches_current_platform():
            raise AssetPlatformMismatch(
                f"asset {profile.name!r} v{profile.version} targets platform "
                f"{profile.platform!r}; current platform is "
                f"{_current_platform_tag()!r}"
            )

        if self.is_installed(profile) and self.verify(profile):
            return self.activated_path(profile)

        asset_dir = self._asset_dir(profile)
        asset_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self._lock_path(profile)

        acquired = await self._acquire_lock(lock_path)
        try:
            # Re-check after acquiring the lock -- a concurrent installer
            # may have already finished the same install.
            if self.is_installed(profile) and self.verify(profile):
                return self.activated_path(profile)
            return await self._download_verify_activate(profile)
        finally:
            self._release_lock(lock_path, acquired)

    async def _download_verify_activate(self, profile: AssetProfile) -> Path:
        partial_path = self._partial_path(profile)
        self._emit("download_started", profile)

        try:
            response = await self._egress.fetch(
                "GET",
                profile.url,
                max_bytes=max(profile.size_bytes * 2, 1 << 20),
            )
        except Exception as exc:
            if self.is_installed(profile) and self.verify(profile):
                return self.activated_path(profile)
            self._emit("download_unavailable", profile, detail=str(exc))
            raise AssetHostUnavailable(
                f"could not download asset {profile.name!r} v{profile.version}: {exc}"
            ) from exc

        body = getattr(response, "body", None)
        if body is None:
            body = response if isinstance(response, (bytes, bytearray)) else b""
        partial_path.parent.mkdir(parents=True, exist_ok=True)
        with partial_path.open("wb") as fh:
            fh.write(bytes(body))

        self._emit("verifying", profile)
        size_ok = partial_path.stat().st_size == profile.size_bytes
        digest_ok = size_ok and _sha256_of(partial_path) == profile.sha256.lower()
        if not (size_ok and digest_ok):
            self._emit("verification_failed", profile)
            try:
                partial_path.unlink()
            except FileNotFoundError:
                pass
            raise AssetVerificationError(
                f"asset {profile.name!r} v{profile.version} failed checksum/size "
                "verification -- download discarded, nothing activated"
            )

        version_dir = self._version_dir(profile)
        version_dir.mkdir(parents=True, exist_ok=True)
        final_path = self.activated_path(profile)
        os.replace(partial_path, final_path)
        self._write_current_pointer(profile)
        self._emit("verified", profile)
        return final_path

    def rollback(self, profile: AssetProfile) -> Optional[Path]:
        """Remove a bad/interrupted install of *profile.version* and revert
        the active pointer to the previous verified version (its directory
        is kept alongside, never overwritten in place).

        Returns the restored path, or ``None`` when no previous verified
        version is on record.
        """
        bad_dir = self._version_dir(profile)
        if bad_dir.exists():
            shutil.rmtree(bad_dir, ignore_errors=True)
        partial = self._partial_path(profile)
        if partial.exists():
            try:
                partial.unlink()
            except OSError:
                pass

        # Common case: the failed/interrupted version never actually became
        # 'current' (verification failed before activation), so the current
        # pointer already reflects the still-good previous version -- there
        # is nothing to restore beyond confirming and reporting it.
        current_ptr = self._read_pointer(self._current_pointer_path(profile))
        if current_ptr and current_ptr.get("version") != profile.version:
            restored_profile = self._profile_from_pointer(profile, current_ptr)
            if self.verify(restored_profile):
                self._emit("rolled_back", profile, restored=restored_profile.version)
                return self.activated_path(restored_profile)

        # Rarer case: the bad version HAD been marked current (e.g. a crash
        # between activation and the next install starting) -- fall back to
        # the recorded 'previous' pointer.
        previous_ptr = self._read_pointer(self._previous_pointer_path(profile))
        self._emit(
            "rolled_back",
            profile,
            restored=previous_ptr.get("version") if previous_ptr else None,
        )
        if not previous_ptr:
            return None

        restored_profile = self._profile_from_pointer(profile, previous_ptr)
        if not self.verify(restored_profile):
            return None
        self._write_current_pointer(restored_profile, _push_previous=False)
        return self.activated_path(restored_profile)

    def _profile_from_pointer(self, base_profile: AssetProfile, pointer: dict) -> AssetProfile:
        return AssetProfile(
            name=base_profile.name,
            version=str(pointer["version"]),
            url=base_profile.url,
            sha256=str(pointer["sha256"]),
            size_bytes=int(pointer["size_bytes"]),
            license=base_profile.license,
            platform=base_profile.platform,
            arch=base_profile.arch,
            compatible_hydra_version_range=base_profile.compatible_hydra_version_range,
        )

    def active_version(self, name: str) -> Optional[str]:
        """The version currently pointed to as 'current' for asset *name*,
        or ``None`` if nothing has ever been installed."""
        pointer_path = self._root / name / "current.json"
        data = self._read_pointer(pointer_path)
        return str(data["version"]) if data else None

    # ------------------------------------------------------------------
    # Current/previous pointer bookkeeping
    # ------------------------------------------------------------------
    def _read_pointer(self, path: Path) -> Optional[dict]:
        try:
            if not path.exists():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _write_pointer_atomic(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)

    def _write_current_pointer(self, profile: AssetProfile, *, _push_previous: bool = True) -> None:
        current_path = self._current_pointer_path(profile)
        if _push_previous:
            existing = self._read_pointer(current_path)
            if existing and existing.get("version") != profile.version:
                self._write_pointer_atomic(self._previous_pointer_path(profile), existing)
        self._write_pointer_atomic(
            current_path,
            {
                "version": profile.version,
                "sha256": profile.sha256,
                "size_bytes": profile.size_bytes,
            },
        )

    # ------------------------------------------------------------------
    # Cross-process convergence lock (atomic exclusive-create + cleanup,
    # same "temp file then commit" spirit as config.py's
    # _write_settings_atomic -- here the "commit" is releasing the lock).
    # ------------------------------------------------------------------
    async def _acquire_lock(self, lock_path: Path, timeout: float = 30.0) -> bool:
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return True
            except FileExistsError:
                if loop.time() >= deadline:
                    # A very slow/stale peer -- proceed without the lock
                    # rather than hang forever. The caller re-checks
                    # is_installed()/verify() immediately after, and the
                    # final activation step is still an atomic os.replace,
                    # so this can never corrupt the activated file.
                    return False
                await asyncio.sleep(0.02)

    def _release_lock(self, lock_path: Path, acquired: bool) -> None:
        if not acquired:
            return
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass
