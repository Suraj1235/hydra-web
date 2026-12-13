"""Setting HYDRA_CDP_ENDPOINT did nothing unless you also set the backend.

`config.cdp_endpoint` is read from `HYDRA_CDP_ENDPOINT`, and the CDP connect path
exists and works -- but `_resolve_configured_backend` returns
`config.browser_backend`, which defaults to `"chromium"`. So a user who pointed
Hydra at their own signed-in Chrome got a fresh anonymous browser instead, and
the endpoint was silently ignored. Attaching required knowing to ALSO set
`HYDRA_BROWSER_BACKEND=cdp` -- benchmark configuration, not a product path.

That matters beyond ergonomics. Board 12 leaves three classes blocked at the
HTTP edge (C11 DataDome, C17b GitHub 403 + captcha, C18 DataDome) in a few
hundred bytes with no captcha widget to solve -- IP reputation. Stealth cannot
fix that, and if it could, the fix would be indistinguishable from what abusers
do. Borrowing the session the user already has, with their consent, is the one
approach that is both effective and legitimate: the agent acts as the user
rather than impersonating a browser.

(C17c used to be justified here, as "blocked on a configured endpoint being
honoured". It no longer is: gating a board class on the operator launching Chrome
with a debug port made it a `max_steps=0` placeholder that never ran once. C17c is
now an anonymous commit-and-persist class on mojeek.com/preferences. This axis
stands on its own -- honouring a configured endpoint is right whether or not a
benchmark class depends on it.)

CONFIGURING THE ENDPOINT IS THE CONSENT SIGNAL. A user does not start Chrome with
`--remote-debugging-port` and export the address by accident. An EXPLICIT backend
choice still wins, so anyone who has deliberately selected another engine is
unaffected.
"""
from __future__ import annotations

from hydra_aci.config import HydraConfig
from hydra_aci.enclave import BrowserEnclave


def _enclave(**cfg):
    config = HydraConfig()
    for key, value in cfg.items():
        object.__setattr__(config, key, value)
    enclave = BrowserEnclave.__new__(BrowserEnclave)
    enclave.config = config
    enclave._backend_override = cfg.pop("_backend_override", None)
    enclave.browserbase_api_key = None
    enclave.cdp_url = cfg.get("cdp_endpoint")
    return enclave


def test_a_configured_endpoint_selects_the_cdp_backend():
    """THE REGRESSION -- the endpoint was set and silently ignored."""
    enclave = _enclave(cdp_endpoint="http://127.0.0.1:9222")
    assert enclave._resolve_configured_backend() == "cdp", (
        "a configured CDP endpoint is still ignored, so the user's own "
        "signed-in browser is never used"
    )


def test_no_endpoint_keeps_the_default():
    enclave = _enclave(cdp_endpoint=None)
    assert enclave._resolve_configured_backend() == "chromium"


def test_an_explicit_backend_choice_still_wins():
    """Someone who deliberately selected another engine must not be overridden
    by the mere presence of an endpoint."""
    enclave = _enclave(cdp_endpoint="http://127.0.0.1:9222", browser_backend="camoufox")
    assert enclave._resolve_configured_backend() == "camoufox"


def test_an_explicit_override_still_wins():
    enclave = _enclave(cdp_endpoint="http://127.0.0.1:9222")
    enclave._backend_override = "patchright"
    assert enclave._resolve_configured_backend() == "patchright"


def test_a_blank_endpoint_is_not_a_choice():
    """An empty string is configuration noise, not consent."""
    for blank in ("", "   ", None):
        assert _enclave(cdp_endpoint=blank)._resolve_configured_backend() == "chromium"


def test_the_endpoint_is_read_from_the_environment(monkeypatch):
    """The documented way to set it must reach the config."""
    monkeypatch.setenv("HYDRA_CDP_ENDPOINT", "http://127.0.0.1:9222")
    assert HydraConfig().cdp_endpoint == "http://127.0.0.1:9222"
