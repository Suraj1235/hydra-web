"""Attaching to a warmed browser required the operator to configure it.

The moat is an unbeatable web experience with **as little human assistance as
needed**. The CDP path is the one route measured to reach content that every
other configuration is refused on -- but today it only engages if a human both
starts Chrome with `--remote-debugging-port` AND exports `HYDRA_CDP_ENDPOINT`.
Two manual steps make it an experiment, not a product.

This closes the second one: if a debug port is already listening, Hydra finds it
itself. `HYDRA_CDP_ENDPOINT` stays as an override for a remote or non-standard
endpoint; it stops being the entry point.

MEASURED context, so this is not mistaken for a wall-defeating trick: a
persistent profile does NOT get past the 403s. Six configurations were tested --
httpx, curl-cffi across three JA3 profiles, the Jina proxy, chromium headless,
chromium headful with a persistent profile, patchright headless, and patchright
driving REAL Chrome headful with a profile -- and every one is refused while
example.com returns 200. Fresh browser identity is not the lever. A session that
has ALREADY passed is a different thing, and that is what this reaches.

Deliberately conservative about someone else's browser:
  * only loopback, never a remote host discovered by scan;
  * only a payload that actually looks like a CDP endpoint;
  * an explicit endpoint always wins, so configuration is never overridden;
  * nothing listening means the normal chromium path, unchanged.
"""
from __future__ import annotations

import pytest

from hydra_aci.enclave import discover_local_cdp_endpoint

_CHROME = {
    "Browser": "Chrome/141.0.7390.55",
    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc-123",
}


def test_a_listening_debug_port_is_found():
    """THE POINT -- no env var, no configuration."""
    found = discover_local_cdp_endpoint(probe=lambda port: _CHROME if port == 9222 else None)
    assert found == "http://127.0.0.1:9222"


def test_a_non_default_port_is_found_too():
    """Operators pick other ports; discovery should not assume 9222."""
    found = discover_local_cdp_endpoint(
        probe=lambda port: _CHROME if port == 9223 else None,
        ports=(9222, 9223),
    )
    assert found == "http://127.0.0.1:9223"


def test_nothing_listening_leaves_the_normal_path_alone():
    """The overwhelmingly common case. It must return None, not raise, so the
    chromium backend proceeds exactly as before."""
    assert discover_local_cdp_endpoint(probe=lambda port: None) is None


def test_the_first_listening_port_wins_deterministically():
    """Two browsers open must not make the choice depend on scan order luck."""
    found = discover_local_cdp_endpoint(
        probe=lambda port: _CHROME, ports=(9222, 9223, 9229)
    )
    assert found == "http://127.0.0.1:9222"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"Browser": ""},
        {"webSocketDebuggerUrl": "ws://x"},
        "not a dict",
        None,
    ],
)
def test_a_payload_that_is_not_a_browser_is_ignored(payload):
    """Something else on 9222 is not a browser. Requiring BOTH a Browser string
    and a debugger url keeps an unrelated local service from being driven."""
    assert discover_local_cdp_endpoint(probe=lambda port: payload) is None


def test_a_probe_that_raises_is_not_fatal():
    """A refused connection is the normal answer on a closed port."""

    def _boom(port):
        raise OSError("connection refused")

    assert discover_local_cdp_endpoint(probe=_boom) is None


def test_discovery_never_leaves_the_loopback_interface():
    """Never scan or attach to anything but this machine -- a discovered remote
    debugger would be someone else's browser."""
    seen: list[int] = []

    def _record(port):
        seen.append(port)
        return None

    discover_local_cdp_endpoint(probe=_record)
    assert seen, "no ports were probed at all"
    found = discover_local_cdp_endpoint(probe=lambda port: _CHROME)
    assert found is not None and found.startswith("http://127.0.0.1:")
