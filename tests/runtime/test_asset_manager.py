"""Task 3A: signed/versioned lazy asset manager (plan.md lines 1289-1411).

Every network fetch is injected via a fake ``EgressPolicy``-shaped object so
these tests never touch the real network; the point is proving
download->verify->activate atomicity, rollback, and cache reuse.
"""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from hydra_aci.runtime.assets import (
    AssetHostUnavailable,
    AssetManager,
    AssetPlatformMismatch,
    AssetProfile,
    AssetVerificationError,
    _current_platform_tag,
)


def _profile(*, name="demo-asset", version="1.0.0", body: bytes = b"hello world", platform="any") -> AssetProfile:
    digest = hashlib.sha256(body).hexdigest()
    return AssetProfile(
        name=name,
        version=version,
        url=f"https://github.com/example/demo/releases/download/{version}/{name}",
        sha256=digest,
        size_bytes=len(body),
        license="MIT",
        platform=platform,
        arch="any",
    )


class _FakeEgressServing:
    """Serves the given bytes for any fetch() call."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.calls: list[str] = []

    async def fetch(self, method: str, url: str, **kwargs):
        self.calls.append(url)
        return SimpleNamespace(status_code=200, headers={}, body=self.body, url=url)


class _FakeEgressFailing:
    """Every fetch() call raises -- simulates an unreachable asset host."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def fetch(self, method: str, url: str, **kwargs):
        self.calls.append(url)
        raise ConnectionError("simulated asset host unreachable")


@pytest.mark.asyncio
async def test_valid_asset_downloads_verifies_checksum_then_activates(tmp_path: Path):
    body = b"a real signed asset payload"
    profile = _profile(body=body)
    egress = _FakeEgressServing(body)
    manager = AssetManager(egress=egress, root=tmp_path)

    path = await manager.install(profile)

    assert path == manager.activated_path(profile)
    assert path.exists()
    assert path.read_bytes() == body
    assert manager.verify(profile) is True
    assert manager.is_installed(profile) is True


@pytest.mark.asyncio
async def test_corrupt_or_truncated_download_never_activates(tmp_path: Path):
    profile = _profile(body=b"expected bytes")
    # Serve DIFFERENT bytes than the profile's pinned sha256/size expects.
    egress = _FakeEgressServing(b"corrupted!!")
    manager = AssetManager(egress=egress, root=tmp_path)

    with pytest.raises(AssetVerificationError):
        await manager.install(profile)

    assert not manager.activated_path(profile).exists()
    assert not manager._partial_path(profile).exists()
    assert manager.is_installed(profile) is False


@pytest.mark.asyncio
async def test_wrong_platform_asset_is_rejected(tmp_path: Path):
    other_platform = "win-x64" if _current_platform_tag() != "win-x64" else "linux-x64"
    profile = _profile(platform=other_platform)
    egress = _FakeEgressServing(b"hello world")
    manager = AssetManager(egress=egress, root=tmp_path)

    with pytest.raises(AssetPlatformMismatch):
        await manager.install(profile)

    assert egress.calls == []  # no download was even attempted
    assert not manager.activated_path(profile).exists()


@pytest.mark.asyncio
async def test_concurrent_installers_converge_on_one_verified_copy(tmp_path: Path):
    body = b"payload shared by all concurrent installers"
    profile = _profile(body=body)
    egress = _FakeEgressServing(body)

    managers = [AssetManager(egress=egress, root=tmp_path) for _ in range(8)]
    results = await asyncio.gather(*(m.install(profile) for m in managers))

    for path in results:
        assert path == managers[0].activated_path(profile)
        assert path.read_bytes() == body
    assert managers[0].verify(profile) is True
    # No stray partial file should survive.
    assert not managers[0]._partial_path(profile).exists()


@pytest.mark.asyncio
async def test_interrupted_upgrade_rolls_back_to_previous_verified_version(tmp_path: Path):
    v1_body = b"version one payload"
    v1 = _profile(version="1.0.0", body=v1_body)
    egress_v1 = _FakeEgressServing(v1_body)
    manager = AssetManager(egress=egress_v1, root=tmp_path)
    await manager.install(v1)
    assert manager.active_version("demo-asset") == "1.0.0"

    v2 = _profile(version="2.0.0", body=b"version two payload")
    manager._egress = _FakeEgressServing(b"WRONG BYTES ENTIRELY")  # simulates a corrupted v2 download
    with pytest.raises(AssetVerificationError):
        await manager.install(v2)

    restored = manager.rollback(v2)

    assert manager.active_version("demo-asset") == "1.0.0"
    assert restored is not None
    assert restored.read_bytes() == v1_body
    # v1 itself was never touched by the failed v2 install/rollback.
    assert manager.verify(v1) is True


@pytest.mark.asyncio
async def test_second_run_uses_local_cache_when_asset_host_unreachable(tmp_path: Path):
    body = b"cached payload"
    profile = _profile(body=body)

    working_egress = _FakeEgressServing(body)
    manager = AssetManager(egress=working_egress, root=tmp_path)
    await manager.install(profile)

    failing_egress = _FakeEgressFailing()
    manager2 = AssetManager(egress=failing_egress, root=tmp_path)
    path = await manager2.ensure(profile)

    assert path.read_bytes() == body
    assert failing_egress.calls == []  # no network call was made -- served from cache


@pytest.mark.asyncio
async def test_asset_download_goes_through_egress_policy(tmp_path: Path):
    body = b"routed through egress"
    profile = _profile(body=body)
    egress = _FakeEgressServing(body)
    manager = AssetManager(egress=egress, root=tmp_path)

    await manager.install(profile)

    assert egress.calls == [profile.url]


@pytest.mark.asyncio
async def test_asset_host_unavailable_with_no_cache_raises_typed_error(tmp_path: Path):
    profile = _profile()
    egress = _FakeEgressFailing()
    manager = AssetManager(egress=egress, root=tmp_path)

    with pytest.raises(AssetHostUnavailable):
        await manager.install(profile)
