"""A persistent Chrome profile so logged-in sessions survive between runs.

Motivation: "use my normal profile so I'm already logged in". Chrome >= 136
REFUSES automation/DevTools on the DEFAULT user-data-dir -- verified on Chrome
150, which answers:

    DevTools remote debugging requires a non-default data directory.
    Specify this using --user-data-dir.

That is a deliberate security change (any local process could otherwise read that
profile's cookies), so borrowing the default profile is not available at any price.
Hydra therefore keeps its OWN persistent profile: sign in once, and every later run
starts already authenticated.

Off by default -- an unset `persistent_profile_dir` must keep the previous
ephemeral-context behaviour byte-for-byte.
"""
from __future__ import annotations

import os
import time

import pytest

from hydra_aci.config import HydraConfig


def test_knob_is_declared_and_defaults_off():
    cfg = HydraConfig()
    assert hasattr(cfg, "persistent_profile_dir")
    assert cfg.persistent_profile_dir is None, "must not change default behaviour"


def test_knob_is_env_overridable(monkeypatch, tmp_path):
    monkeypatch.setenv("HYDRA_PROFILE_DIR", str(tmp_path / "prof"))
    assert HydraConfig().persistent_profile_dir == str(tmp_path / "prof")


def test_enclave_exposes_a_persistent_context_slot():
    from hydra_aci.enclave import BrowserEnclave

    enclave = BrowserEnclave(HydraConfig())
    assert enclave.persistent_context is None, "nothing persistent until configured"


@pytest.mark.skipif(
    os.environ.get("HYDRA_SKIP_BROWSER_TESTS") == "1", reason="browser tests disabled"
)
@pytest.mark.asyncio
async def test_cookies_survive_between_two_separate_runs(tmp_path):
    """THE test: a cookie written in run 1 must still be there in run 2.

    That is precisely what "already logged in" means -- a session cookie that
    outlives the process. Uses a local data: page and a directly-set cookie, so
    it needs no network and no real account.
    """
    profile = tmp_path / "hydra-profile"
    cfg = HydraConfig()
    object.__setattr__(cfg, "persistent_profile_dir", str(profile))
    object.__setattr__(cfg, "headless", True)

    from hydra_aci.enclave import BrowserEnclave

    # --- run 1: write a cookie, then shut down completely -------------------
    first = BrowserEnclave(cfg)
    await first.start()
    try:
        assert first.persistent_context is not None, "persistent profile not used"
        # `expires` matters: a cookie without one is a SESSION cookie and is
        # discarded on close no matter how persistent the profile is. Real login
        # cookies carry an expiry, which is why logins survive a browser restart.
        await first.context.add_cookies([{
            "name": "hydra_login", "value": "session-token-abc",
            "domain": "example.com", "path": "/",
            "expires": time.time() + 86_400,
        }])
    finally:
        await first.close()

    assert profile.exists(), "the profile directory was not created on disk"

    # --- run 2: a brand-new enclave must still see it -----------------------
    second = BrowserEnclave(cfg)
    await second.start()
    try:
        cookies = await second.context.cookies("https://example.com/")
        names = {c["name"]: c["value"] for c in cookies}
        assert names.get("hydra_login") == "session-token-abc", (
            "the cookie did not survive the restart, so a login would not either: "
            f"{names}"
        )
    finally:
        await second.close()


@pytest.mark.skipif(
    os.environ.get("HYDRA_SKIP_BROWSER_TESTS") == "1", reason="browser tests disabled"
)
@pytest.mark.asyncio
async def test_unset_profile_still_uses_an_ephemeral_context():
    """The default path must be untouched."""
    cfg = HydraConfig()
    object.__setattr__(cfg, "headless", True)

    from hydra_aci.enclave import BrowserEnclave

    enclave = BrowserEnclave(cfg)
    await enclave.start()
    try:
        assert enclave.persistent_context is None
        assert enclave.browser is not None, "the normal launch path must still run"
        assert enclave.context is not None
    finally:
        await enclave.close()
