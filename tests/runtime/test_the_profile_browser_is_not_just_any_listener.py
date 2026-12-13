"""Hydra drove whatever answered on the profile port, not its own profile browser.

`profile_browser_cdp_url` reused a running browser by asking one question: does
127.0.0.1:<port> return HTTP 200 on `/json/version`? The body was never read. So
ANY local process serving that path -- an unrelated Chrome the operator happens
to have on 9333, a dev server, a test double -- was adopted as "our profile
browser" and then driven, with real actions, inside whatever session it held.

The realistic form of that is not exotic: a local dev server returning its index
page for every route answers 200 on `/json/version` too.

Two candidate checks were considered. Only one survived measurement, and this file
records both outcomes because the failed one is the more useful finding:

  * SURVIVED -- the `/json/version` payload of a real Chromium DevTools server
    carries a `Browser` string and a `webSocketDebuggerUrl`. This repo ALREADY
    requires both before touching a discovered endpoint (`enclave.py` -- "so an
    unrelated local service is never driven"); this module simply never applied
    the rule. Confirmed live against Chrome 151.0.7922.138, which answers with
    both. That separates a browser from a non-browser.

  * REFUTED AS A REQUIREMENT -- `<user-data-dir>/DevToolsActivePort`, first line
    the bound port. patchright's bundled driver reads exactly that file, so it
    looked like the missing link between a listener and a specific profile. It
    is not dependable: Chrome 151 on Windows, launched with
    `--remote-debugging-port=9333 --user-data-dir=<dir>` and demonstrably serving
    /json/version on 9333, wrote NO such file anywhere in that tree. Requiring it
    would have refused Hydra's OWN browser and silently deleted escalation --
    which is why `test_a_browser_that_left_no_marker_is_still_adopted` exists and
    asserts the opposite of what the first draft of this file asserted.

The whole point of the module is REUSE of accumulated logged-in state, so the
legitimate reuse path is pinned here too: tightening the check must not cost it.
The residual -- an unrelated CHROME is still indistinguishable from ours when no
marker exists, because `/json/version` has no user-data-dir field -- is pinned as
a limitation test rather than left implied.

Everything stays fail-soft. Escalation is an enhancement, never a dependency, so
every refusal returns None and nothing here may raise.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.runtime import profile_browser

PORT = 9333

#: What a real Chromium DevTools server answers with on /json/version.
CHROME = {
    "Browser": "Chrome/150.0.7000.0",
    "Protocol-Version": "1.3",
    "webSocketDebuggerUrl": f"ws://127.0.0.1:{PORT}/devtools/browser/abc-123",
}


@pytest.fixture(autouse=True)
def _never_launch_chrome(monkeypatch):
    """No test here may start a browser. With no executable found, a refusal to
    adopt shows up cleanly as None instead of a 20s launch wait."""
    monkeypatch.delenv("HYDRA_PROFILE_PORT", raising=False)
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: None)


def _config(profile_dir):
    return SimpleNamespace(
        persistent_profile_dir=str(profile_dir), profile_browser_port=PORT
    )


def _records_port(profile_dir, port):
    """Write the marker Chrome leaves in its user-data-dir when it binds a port."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "DevToolsActivePort").write_text(
        f"{port}\n/devtools/browser/abc-123\n", encoding="utf-8"
    )


def test_something_that_is_not_a_browser_is_not_adopted(tmp_path):
    """THE DEFECT, half one: a 200 was enough. A local service that happens to
    answer on this path must never be driven."""
    profile = tmp_path / "prof"
    _records_port(profile, PORT)
    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: {"ok": True}
    )
    assert url is None, "a non-browser answering 200 was adopted as the profile browser"


def test_a_browser_that_left_no_marker_is_still_adopted(tmp_path):
    """THE MEASURED LIMIT, pinned so nobody "tightens" it back into a regression.

    A real Chrome that wrote no `DevToolsActivePort` is adopted. That is not
    laziness: Chrome 151 launched by this module wrote no marker at all, so
    treating a missing marker as disqualifying refuses Hydra's own browser and
    deletes escalation outright. Absence proves nothing; only a marker naming a
    DIFFERENT port does.

    The cost is stated in `_is_our_profile_browser`: an unrelated CHROME on this
    port is not distinguishable from ours here. Closing that needs Hydra to record
    its own launch, which is a design decision this unit did not take.
    """
    profile = tmp_path / "prof"
    profile.mkdir()  # no marker -- exactly what real Chrome leaves behind
    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: CHROME
    )
    assert url == f"http://127.0.0.1:{PORT}"


def test_a_browser_that_recorded_a_different_port_is_not_adopted(tmp_path):
    """A stale marker from an earlier run on another port proves nothing about
    what is listening now."""
    profile = tmp_path / "prof"
    _records_port(profile, 9999)
    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: CHROME
    )
    assert url is None


def test_our_own_profile_browser_is_still_reused(tmp_path):
    """NO REGRESSION. Reuse of the accumulated logged-in state is the entire
    reason this module exists; the tightening must not cost it."""
    profile = tmp_path / "prof"
    _records_port(profile, PORT)
    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: CHROME
    )
    assert url == f"http://127.0.0.1:{PORT}"


def test_a_marker_naming_the_port_with_trailing_junk_is_read(tmp_path):
    """Chrome writes the port on the FIRST line and a target path after it."""
    profile = tmp_path / "prof"
    profile.mkdir()
    (profile / "DevToolsActivePort").write_text(
        f"{PORT}\n/devtools/browser/abc-123", encoding="utf-8"
    )
    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: CHROME
    )
    assert url == f"http://127.0.0.1:{PORT}"


@pytest.mark.parametrize(
    "payload",
    [{}, {"Browser": ""}, {"webSocketDebuggerUrl": "ws://x"}, "not a dict", None],
)
def test_a_payload_that_is_not_a_browser_is_ignored(payload, tmp_path):
    """Same rule the enclave already applies to a discovered endpoint: BOTH a
    Browser string and a debugger url, or it is not a browser."""
    profile = tmp_path / "prof"
    _records_port(profile, PORT)
    assert profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: payload
    ) is None


def test_a_probe_that_raises_is_not_fatal(tmp_path):
    """FAIL-SOFT. A refused connection is the normal answer on a closed port, and
    escalation is an enhancement -- it returns None, it never raises."""
    profile = tmp_path / "prof"
    _records_port(profile, PORT)

    def _boom(port):
        raise OSError("connection refused")

    assert profile_browser.profile_browser_cdp_url(
        _config(profile), probe=_boom
    ) is None


def test_an_unreadable_marker_is_not_fatal(tmp_path):
    """Junk in the marker, or no permission to read it, means "this tells me
    nothing" -- the same as absent. It must not raise, and it must not be read as
    a disagreement either."""
    profile = tmp_path / "prof"
    profile.mkdir()
    (profile / "DevToolsActivePort").write_text("not a port", encoding="utf-8")
    assert profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: CHROME
    ) == f"http://127.0.0.1:{PORT}"


def test_no_profile_configured_still_returns_none():
    """Opt-in, unchanged: nothing to escalate INTO means nothing is probed."""
    probed: list[int] = []
    assert profile_browser.profile_browser_cdp_url(
        SimpleNamespace(persistent_profile_dir=None),
        probe=lambda port: probed.append(port) or CHROME,
    ) is None
    assert probed == []
