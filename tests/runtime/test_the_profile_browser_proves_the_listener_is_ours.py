"""WAVE ZERO Z9, half two: "a genuine Chromium" is not "OUR profile browser".

`226f834` closed half one -- a dev server 200ing `/json/version` is no longer
adopted, because the payload must now carry a `Browser` string AND a
`webSocketDebuggerUrl`. It left the other half open and said so in prose:
`/json/version` has no user-data-dir field, so ANY listener that looks like a
Chromium DevTools server on the profile port was adopted and then driven with
real actions inside whatever logged-in session it held. Two of those are
ordinary, not exotic: an unrelated Chrome the operator has on 9333, and a local
process that simply answers with the two fields the check reads.

The closing move is the one the module named and declined to take: Hydra RECORDS
its own launch -- the port plus the `webSocketDebuggerUrl` GUID, which Chrome
regenerates per launch and which is stable for that browser's lifetime -- inside
the profile directory it already creates, and a record that DISAGREES with the
live listener is disqualifying.

The trap this file exists to pin, because a prior attempt fell into it: a
tightening that refuses Hydra's OWN browser deletes escalation silently. So two
directions are asserted in equal measure -- a stranger is refused, and our own
browser (freshly launched over a STALE record, or adopted with no record at all)
is not.

What is NOT claimed, and must not be read into this file: this is an identity
check, not authentication. A hostile process running as the same user can read
the record and echo the GUID back -- but that process can already read the
profile's cookies straight off disk. What it stops is everything that is not
that: port squatting, an unrelated Chrome, and a browser swapped onto the port
after ours died.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hydra_aci.runtime import profile_browser

PORT = 9333
OURS = "ws://127.0.0.1:9333/devtools/browser/ours-aaaa"
THEIRS = "ws://127.0.0.1:9333/devtools/browser/theirs-bbbb"


def _chrome(ws: str) -> dict:
    return {
        "Browser": "Chrome/151.0.7922.138",
        "Protocol-Version": "1.3",
        "webSocketDebuggerUrl": ws,
    }


@pytest.fixture(autouse=True)
def _no_ambient_port(monkeypatch):
    monkeypatch.delenv("HYDRA_PROFILE_PORT", raising=False)


def _config(profile_dir):
    return SimpleNamespace(
        persistent_profile_dir=str(profile_dir), profile_browser_port=PORT
    )


def _record(profile_dir, *, port=PORT, ws=OURS):
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / profile_browser._LAUNCH_RECORD_FILE).write_text(
        json.dumps({"port": port, "ws_url": ws, "pid": 4242}), encoding="utf-8"
    )


def _read_record(profile_dir):
    return json.loads(
        (profile_dir / profile_browser._LAUNCH_RECORD_FILE).read_text(encoding="utf-8")
    )


def _fake_launch(monkeypatch, spawned: list):
    """Chrome is 'found' and 'launched' without any process being started."""
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: "chrome.exe")
    monkeypatch.setattr(profile_browser, "_LAUNCH_WAIT_SECONDS", 2.0)

    def _popen(argv, **kwargs):
        spawned.append(argv)
        return SimpleNamespace(pid=31337)

    monkeypatch.setattr(profile_browser.subprocess, "Popen", _popen)


def test_a_browser_that_is_not_the_one_we_launched_is_refused(tmp_path, monkeypatch):
    """THE DEFECT. We recorded our browser's identity; the thing answering now is a
    different browser. It holds someone else's session and must not be driven."""
    profile = tmp_path / "prof"
    _record(profile, ws=OURS)
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: None)

    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: _chrome(THEIRS)
    )
    assert url is None, "a browser we never launched was adopted as our profile browser"


def test_a_stranger_on_the_port_does_not_spawn_a_second_chrome(tmp_path, monkeypatch):
    """A refusal must be a refusal. Launching anyway cannot bind the busy port; it
    only leaves an orphan window behind and then times out."""
    profile = tmp_path / "prof"
    _record(profile, ws=OURS)
    spawned: list = []
    _fake_launch(monkeypatch, spawned)

    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: _chrome(THEIRS)
    )
    assert url is None
    assert spawned == [], "spawned a browser against a port a stranger already holds"


def test_our_own_recorded_browser_is_reused(tmp_path, monkeypatch):
    """NO REGRESSION, and now on PROOF rather than resemblance: the live GUID is the
    one we wrote down, so this is the browser we launched."""
    profile = tmp_path / "prof"
    _record(profile, ws=OURS)
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: None)

    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: _chrome(OURS)
    )
    assert url == f"http://127.0.0.1:{PORT}"


def test_a_launch_records_the_identity_it_can_later_prove(tmp_path, monkeypatch):
    """Nothing above works unless the launch writes the record."""
    profile = tmp_path / "prof"
    spawned: list = []
    _fake_launch(monkeypatch, spawned)
    seen = {"launched": False}

    def _probe(port):
        return _chrome(OURS) if seen["launched"] else None

    def _popen(argv, **kwargs):
        spawned.append(argv)
        seen["launched"] = True
        return SimpleNamespace(pid=31337)

    monkeypatch.setattr(profile_browser.subprocess, "Popen", _popen)

    url = profile_browser.profile_browser_cdp_url(_config(profile), probe=_probe)
    assert url == f"http://127.0.0.1:{PORT}"
    assert spawned, "nothing was launched"
    record = _read_record(profile)
    assert record["port"] == PORT
    assert record["ws_url"] == OURS
    assert record["pid"] == 31337


def test_a_stale_record_never_refuses_our_own_fresh_browser(tmp_path, monkeypatch):
    """THE TRAP. The recorded browser is dead, the port is free, so we launch a new
    one -- which has a NEW GUID. Checking a fresh browser against the dead one's
    record would refuse Hydra's own browser and delete escalation."""
    profile = tmp_path / "prof"
    _record(profile, ws="ws://127.0.0.1:9333/devtools/browser/dead-cccc")
    spawned: list = []
    _fake_launch(monkeypatch, spawned)
    seen = {"launched": False}

    def _probe(port):
        return _chrome(OURS) if seen["launched"] else None

    def _popen(argv, **kwargs):
        spawned.append(argv)
        seen["launched"] = True
        return SimpleNamespace(pid=31337)

    monkeypatch.setattr(profile_browser.subprocess, "Popen", _popen)

    url = profile_browser.profile_browser_cdp_url(_config(profile), probe=_probe)
    assert url == f"http://127.0.0.1:{PORT}", "refused our own freshly launched browser"
    assert _read_record(profile)["ws_url"] == OURS, "record still names the dead browser"


def test_a_browser_with_no_record_at_all_is_still_adopted(tmp_path, monkeypatch):
    """PINNED COMPATIBILITY, same ruling as the DevToolsActivePort marker: absence
    proves nothing. A profile Hydra has never launched into (or whose record was
    cleaned away) must not lose escalation."""
    profile = tmp_path / "prof"
    profile.mkdir()
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: None)

    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: _chrome(THEIRS)
    )
    assert url == f"http://127.0.0.1:{PORT}"


def test_adopting_a_browser_never_stamps_it_as_ours(tmp_path, monkeypatch):
    """A record is written for a browser we LAUNCHED, never for one we merely found.
    Stamping an adopted listener would manufacture the proof out of the guess."""
    profile = tmp_path / "prof"
    profile.mkdir()
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: None)

    profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: _chrome(THEIRS)
    )
    assert not (profile / profile_browser._LAUNCH_RECORD_FILE).exists()


def test_a_corrupt_record_is_not_fatal(tmp_path, monkeypatch):
    """Junk, or no permission to read it, means "this tells me nothing" -- the same
    as absent. It must not raise and it must not be read as a disagreement."""
    profile = tmp_path / "prof"
    profile.mkdir()
    (profile / profile_browser._LAUNCH_RECORD_FILE).write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: None)

    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: _chrome(OURS)
    )
    assert url == f"http://127.0.0.1:{PORT}"


def test_a_record_for_a_different_port_says_nothing_about_this_one(tmp_path, monkeypatch):
    """The operator moved HYDRA_PROFILE_PORT. The record describes a listener on the
    OLD port, so it is not evidence about this one -- the same as absent."""
    profile = tmp_path / "prof"
    _record(profile, port=9999, ws=OURS)
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: None)

    url = profile_browser.profile_browser_cdp_url(
        _config(profile), probe=lambda port: _chrome(THEIRS)
    )
    assert url == f"http://127.0.0.1:{PORT}"


def test_a_write_failure_never_costs_the_escalation(tmp_path, monkeypatch):
    """Recording is corroboration, not a dependency: if the record cannot be written
    the freshly launched browser is still returned."""
    profile = tmp_path / "prof"
    spawned: list = []
    _fake_launch(monkeypatch, spawned)
    seen = {"launched": False}

    def _probe(port):
        return _chrome(OURS) if seen["launched"] else None

    def _popen(argv, **kwargs):
        spawned.append(argv)
        seen["launched"] = True
        return SimpleNamespace(pid=31337)

    monkeypatch.setattr(profile_browser.subprocess, "Popen", _popen)

    def _boom(*args, **kwargs):
        raise OSError("read-only profile")

    monkeypatch.setattr(profile_browser, "_write_launch_record", _boom)

    url = profile_browser.profile_browser_cdp_url(_config(profile), probe=_probe)
    assert url == f"http://127.0.0.1:{PORT}"


def test_a_probe_that_raises_is_still_not_fatal(tmp_path, monkeypatch):
    """FAIL-SOFT, unchanged: escalation is an enhancement, so every refusal returns
    None and nothing here raises."""
    profile = tmp_path / "prof"
    _record(profile, ws=OURS)
    monkeypatch.setattr(profile_browser, "_find_chrome", lambda: None)

    def _boom(port):
        raise OSError("connection refused")

    assert profile_browser.profile_browser_cdp_url(_config(profile), probe=_boom) is None
