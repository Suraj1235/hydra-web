"""Auto-discovery must never take a decision the operator already made.

`discover_local_cdp_endpoint` lets Hydra attach to a browser that is already
running without `HYDRA_CDP_ENDPOINT` being set. That is the point -- the moat is
an unbeatable web experience with as little human assistance as needed.

But a discovery that silently overrode configuration would be worse than the
manual step it replaces, so this pins the boundaries by driving the real
resolver:

  * an explicitly configured endpoint wins, always;
  * a run that asked for a specific browser identity (patchright, camoufox)
    keeps it -- those were chosen deliberately, and quietly attaching to some
    other browser would discard the choice;
  * a vendor/remote backend is untouched;
  * and with nothing listening, the ordinary chromium path is exactly as before.
"""
from __future__ import annotations

import pytest

from hydra_aci import enclave as enclave_mod
from hydra_aci.config import HydraConfig
from hydra_aci.enclave import BrowserEnclave

FOUND = "http://127.0.0.1:9222"


@pytest.fixture
def a_browser_is_running(monkeypatch):
    monkeypatch.setattr(enclave_mod, "discover_local_cdp_endpoint", lambda *a, **k: FOUND)


@pytest.fixture
def nothing_is_running(monkeypatch):
    monkeypatch.setattr(enclave_mod, "discover_local_cdp_endpoint", lambda *a, **k: None)


def test_a_running_browser_is_used_without_any_configuration(a_browser_is_running):
    """THE POINT -- no env var, no constructor argument."""
    enc = BrowserEnclave(config=HydraConfig())
    assert enc._resolve_configured_backend() == "cdp"
    assert enc.cdp_url == FOUND


def test_an_explicit_endpoint_is_never_overridden(a_browser_is_running):
    """The operator named a target; discovery must not swap it."""
    enc = BrowserEnclave(config=HydraConfig(), cdp_url="http://10.0.0.5:9222")
    assert enc._resolve_configured_backend() == "cdp"
    assert enc.cdp_url == "http://10.0.0.5:9222"


@pytest.mark.parametrize("backend", ["patchright", "camoufox"])
def test_a_deliberate_browser_identity_is_kept(a_browser_is_running, backend):
    """These are chosen for their fingerprint. Attaching elsewhere would discard
    the very thing the caller asked for."""
    enc = BrowserEnclave(config=HydraConfig(), backend_override=backend)
    assert enc._resolve_configured_backend() == backend
    assert not enc.cdp_url


def test_nothing_listening_leaves_chromium_alone(nothing_is_running):
    """The overwhelmingly common case must be byte-for-byte the old behaviour."""
    enc = BrowserEnclave(config=HydraConfig())
    assert enc._resolve_configured_backend() == "chromium"
    assert not enc.cdp_url


def test_discovery_is_not_consulted_when_an_endpoint_is_configured(monkeypatch):
    """Not merely 'does not override' -- it must not even probe, so a configured
    run does no local scanning at all."""
    calls: list[int] = []
    monkeypatch.setattr(
        enclave_mod, "discover_local_cdp_endpoint",
        lambda *a, **k: calls.append(1) or FOUND,
    )
    enc = BrowserEnclave(config=HydraConfig(), cdp_url="http://10.0.0.5:9222")
    enc._resolve_configured_backend()
    assert calls == []
