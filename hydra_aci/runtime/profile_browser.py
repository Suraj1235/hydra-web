"""A Hydra-managed Chrome that keeps its logins, exposed over CDP.

Why this exists: a run that hits an anti-bot wall or a sign-in page cannot get past
it by trying harder anonymously. What gets past it is a browser that has ALREADY
been signed in (and has already cleared the site's checks) as a human. Chrome will
not let automation borrow the DEFAULT profile for this -- Chrome >= 136 answers
"DevTools remote debugging requires a non-default data directory" (verified on
Chrome 150), because any local process could otherwise read that profile's cookies.
So Hydra runs its OWN persistent profile: the operator signs in once, and every
later run can escalate into it.

Deliberately process-level and idempotent: the browser is launched at most once per
machine and REUSED, because its whole value is the state it accumulates. Returning
None is always acceptable -- escalation is an enhancement, never a dependency.

Reuse is the dangerous half, so it is CHECKED, in two layers that were added for two
different defects:

  1. "Something answers HTTP 200 on the debug port" does not mean "a browser": any
     local service that 200s that path -- a dev server returning its index page for
     every route is the ordinary case -- was adopted and then driven with real
     actions. Adoption requires the payload to be a genuine Chromium DevTools
     server (`_looks_like_a_browser`).
  2. "A genuine Chromium" does not mean "OURS". `/json/version` carries no
     user-data-dir -- there is no field for it -- so an unrelated Chrome on this
     port, or a browser swapped onto it after ours died, was indistinguishable from
     the profile browser and got driven inside whatever logged-in session it held.
     Hydra now RECORDS its own launch in the profile directory it already creates,
     and a record that disagrees with the live listener is disqualifying. See
     `_is_our_profile_browser`, which also records what it still CANNOT prove.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("hydra_aci.runtime.profile_browser")

#: Default debug port for the managed profile browser. Env: HYDRA_PROFILE_PORT.
DEFAULT_PROFILE_PORT = 9333

#: How long to wait for a freshly launched Chrome to answer on its debug port.
_LAUNCH_WAIT_SECONDS = 20.0

#: Bounds a pathological hang on the identity probe; a closed port answers at once.
_CDP_PROBE_TIMEOUT_S = 3.0

#: When Chrome DOES record the debug port it bound, it writes it here, first line,
#: at the ROOT of its --user-data-dir (patchright's driver reads exactly
#: `path.join(userDataDir, "DevToolsActivePort")` / `parseInt(line 0, 10)`).
#:
#: MEASURED, and the reason this is corroborating evidence rather than a
#: requirement: Chrome 151.0.7922.138 on Windows, launched by this very module
#: with `--remote-debugging-port=9333 --user-data-dir=<dir>` and serving
#: /json/version on 9333, wrote NO such file -- not at the root, not anywhere in
#: the tree. Demanding it would refuse our OWN browser and silently delete
#: escalation. So: a marker that disagrees is disqualifying, a missing one proves
#: nothing either way.
_ACTIVE_PORT_FILE = "DevToolsActivePort"

#: What Chrome would not tell us, Hydra writes down itself: the port it launched a
#: browser on and that browser's `webSocketDebuggerUrl`, which Chromium generates
#: fresh per launch and keeps for that browser's lifetime. Lives at the root of our
#: own --user-data-dir (Chrome ignores files it does not own) and is rewritten on
#: every launch, so it names the CURRENT browser or no browser at all.
_LAUNCH_RECORD_FILE = ".hydra_profile_browser.json"

#: Chrome executables to try, in order, on each platform.
_CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)


def _profile_port(config: Any) -> int:
    raw = os.environ.get("HYDRA_PROFILE_PORT") or getattr(config, "profile_browser_port", None)
    try:
        return int(raw) if raw else DEFAULT_PROFILE_PORT
    except (TypeError, ValueError):
        return DEFAULT_PROFILE_PORT


def _probe_cdp_version(port: int) -> Optional[dict[str, Any]]:
    """The `/json/version` payload from 127.0.0.1:*port*, or None.

    None for anything that is not a 200 carrying a JSON object -- including a
    closed port, which is the normal answer.
    """
    try:
        import httpx

        r = httpx.get(
            f"http://127.0.0.1:{port}/json/version", timeout=_CDP_PROBE_TIMEOUT_S
        )
        if r.status_code != 200:
            return None
        payload = r.json()
        return payload if isinstance(payload, dict) else None
    except Exception:  # noqa: BLE001 - not reachable is a normal answer here
        return None


def _probe_once(port: int, probe: Any = None) -> Optional[dict[str, Any]]:
    """One identity probe that never raises -- a refused connection is an answer."""
    try:
        payload = (probe or _probe_cdp_version)(port)
    except Exception:  # noqa: BLE001 - a refused connection is the normal answer
        return None
    return payload if isinstance(payload, dict) else None


def _looks_like_a_browser(payload: Any) -> bool:
    """Is this payload a Chromium DevTools server rather than some other service?

    The same rule `enclave.discover_local_cdp_endpoint` already applies before
    touching a discovered endpoint: BOTH a `Browser` string and a
    `webSocketDebuggerUrl`, so an unrelated local service is never driven.
    """
    if not isinstance(payload, dict):
        return False
    if not str(payload.get("Browser") or "").strip():
        return False
    return bool(_browser_identity(payload))


def _browser_identity(payload: Any) -> str:
    """The one field that identifies a specific RUNNING browser: its debugger URL.

    Chromium mints the GUID in `ws://<host>/devtools/browser/<guid>` when the
    browser starts and keeps it until that browser exits, so it distinguishes one
    launch from another on the same port -- which is exactly the question
    `/json/version` otherwise refuses to answer.
    """
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("webSocketDebuggerUrl") or "").strip()


def _recorded_debug_port(profile_dir: Path) -> Optional[int]:
    """The debug port OUR profile recorded, or None if it recorded nothing usable.

    Unreadable, missing, empty or non-numeric all mean the same thing -- we cannot
    prove a listener is ours -- and all answer None rather than raising.
    """
    try:
        raw = (profile_dir / _ACTIVE_PORT_FILE).read_text(
            encoding="utf-8", errors="replace"
        )
        first = raw.strip().splitlines()[0]
        return int(first.strip())
    except Exception:  # noqa: BLE001 - "cannot prove it is ours" is a normal answer
        return None


def _launch_record(profile_dir: Path) -> Optional[dict[str, Any]]:
    """What Hydra last launched into this profile, or None if that is unknown.

    Missing, unreadable, not JSON, or JSON without BOTH a numeric port and a
    non-empty debugger URL all collapse to None -- "this tells me nothing" -- which
    is deliberately the same answer as absence. A half-written record must never
    become an accusation against a browser.
    """
    try:
        raw = (profile_dir / _LAUNCH_RECORD_FILE).read_text(encoding="utf-8")
        data = json.loads(raw)
        port = int(data["port"])
        ws_url = str(data.get("ws_url") or "").strip()
    except Exception:  # noqa: BLE001 - unknown is a normal answer, never an error
        return None
    if not ws_url:
        return None
    return {"port": port, "ws_url": ws_url, "pid": data.get("pid")}


def _write_launch_record(
    profile_dir: Path, port: int, payload: Any, pid: Optional[int]
) -> None:
    """Write down the browser WE just launched, so a later run can recognise it.

    Only ever called for a browser this module started. Stamping a browser we
    merely FOUND would manufacture the proof out of the guess it is meant to test.
    """
    record = {
        "port": int(port),
        "ws_url": _browser_identity(payload),
        "pid": pid,
        "recorded_at": time.time(),
    }
    path = profile_dir / _LAUNCH_RECORD_FILE
    path.write_text(json.dumps(record), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:  # noqa: PERF203 - permissions are a bonus, never a requirement
        pass


def _clear_launch_record(profile_dir: Path) -> None:
    """Forget the last launch. Called before starting a new browser, so the record
    can only ever describe the browser that is running NOW -- a stale record left
    over a fresh launch would refuse Hydra's own browser."""
    try:
        (profile_dir / _LAUNCH_RECORD_FILE).unlink()
    except Exception:  # noqa: BLE001 - already gone is the common case
        pass


def _is_our_profile_browser(port: int, profile_dir: Path, payload: Any) -> bool:
    """May the thing answering on *port* be adopted and driven?

    "Answers HTTP 200" was the whole test, and it is not one: a local service that
    200s every route -- an ordinary dev server -- was adopted as the profile
    browser and then driven with real actions. Three checks, of unequal strength
    because the available evidence is unequal:

      * REQUIRED -- the payload is a genuine Chromium DevTools server: a `Browser`
        string AND a `webSocketDebuggerUrl`, the same rule
        `enclave.discover_local_cdp_endpoint` already applies to a discovered
        endpoint so an unrelated local service is never driven. Live-confirmed
        against real Chrome 151, which answers with both.

      * DISQUALIFYING WHEN PRESENT -- our user-data-dir's `DevToolsActivePort`
        must not name a different port. See that constant: Chrome frequently does
        not write it at all, so its ABSENCE cannot be held against a listener
        without deleting escalation entirely.

      * DISQUALIFYING WHEN PRESENT -- our own launch record must not name a
        DIFFERENT browser. Once Hydra has launched into this profile it knows the
        debugger GUID of the browser it started; a live listener answering with
        another GUID is, by construction, not that browser. Absence is again not
        evidence: a profile Hydra has never launched into (or whose record was
        cleaned away) keeps the old benefit of the doubt, and a record naming
        another PORT is about another listener entirely.

    WHAT THIS STILL CANNOT PROVE, stated plainly rather than papered over: this is
    an identity check, not authentication. The CDP port has no auth -- the protocol
    has none -- so a hostile process running AS THE SAME USER can read the record
    and echo the recorded GUID back at us. That process can also read the profile's
    cookies straight off disk, so the record is not the weak link there. What it
    does close is everything that is not that: port squatting, an unrelated Chrome
    the operator happens to run, and a browser swapped onto the port after ours
    died. Closing the same-user case needs a transport with no local surface at all
    (`--remote-debugging-pipe`), which changes what every CDP caller receives and
    is not a decision this module can take alone.
    """
    if not _looks_like_a_browser(payload):
        return False
    marker_port = _recorded_debug_port(profile_dir)
    if marker_port is not None and marker_port != port:
        return False
    record = _launch_record(profile_dir)
    if record is None or record["port"] != port:
        return True  # nothing recorded ABOUT THIS PORT: absence proves nothing
    return _browser_identity(payload) == record["ws_url"]


def _resolved_profile_dir(profile_dir: Any) -> Optional[Path]:
    """The configured profile directory as a path, or None if it is unusable."""
    try:
        return Path(str(profile_dir)).expanduser()
    except Exception:  # noqa: BLE001 - a bad path is "no escalation", not an error
        return None


def _find_chrome() -> Optional[str]:
    for name in ("chrome", "google-chrome", "chromium"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in _CHROME_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return None


def profile_browser_cdp_url(config: Any, probe: Any = None) -> Optional[str]:
    """CDP URL for the persistent-profile browser, launching it if needed.

    Returns None whenever escalation is not available -- no profile configured, no
    Chrome on the machine, the browser did not come up in time, or what is on the
    port could not be shown to be OUR profile browser. Callers must treat None as
    "carry on without escalating", never as an error.

    *probe* replaces the `/json/version` request, for tests.
    """
    profile_dir = getattr(config, "persistent_profile_dir", None)
    if not profile_dir:
        return None  # opt-in: nothing to escalate INTO

    resolved = _resolved_profile_dir(profile_dir)
    if resolved is None:
        return None

    port = _profile_port(config)
    url = f"http://127.0.0.1:{port}"

    # Reuse: the accumulated logged-in state is the entire point, so never start a
    # second one alongside it -- but only when the thing on the port is provably
    # ours. Anything else on this port is a stranger's browser, not a shortcut.
    live = _probe_once(port, probe)
    if _looks_like_a_browser(live):
        if _is_our_profile_browser(port, resolved, live):
            logger.info("profile browser already running on port %d; reusing it", port)
            return url
        # A browser holds the port and it is not ours. Launching anyway cannot bind
        # a port that is already taken: it only leaves an orphan window behind and
        # then times out. Refuse now, and say which of the two things happened.
        logger.warning(
            "a browser on port %d is not the one Hydra launched; not escalating "
            "into someone else's session",
            port,
        )
        return None

    exe = _find_chrome()
    if not exe:
        logger.info("no Chrome executable found; profile escalation unavailable")
        return None

    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("cannot create profile dir %s: %s", resolved, exc)
        return None

    # Before the launch, not after: the recorded browser is demonstrably not on
    # this port any more, and a stale record left standing over a fresh launch
    # would refuse Hydra's OWN browser -- the exact failure that deleted
    # escalation the first time a marker was made a requirement.
    _clear_launch_record(resolved)

    try:
        proc = subprocess.Popen(
            [
                exe,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={resolved}",
                "--no-first-run",
                "--no-default-browser-check",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:  # noqa: BLE001 - escalation is best-effort
        logger.warning("failed to launch the profile browser: %s", exc)
        return None

    # Nothing browser-like held this port a moment ago, so the browser that comes
    # up here is the one we just started -- and its identity is written down, which
    # is what lets the NEXT run tell it apart from a stranger.
    deadline = time.monotonic() + _LAUNCH_WAIT_SECONDS
    while time.monotonic() < deadline:
        payload = _probe_once(port, probe)
        if _looks_like_a_browser(payload):
            try:
                _write_launch_record(
                    resolved, port, payload, getattr(proc, "pid", None)
                )
            except Exception as exc:  # noqa: BLE001 - corroboration, not a dependency
                logger.warning("could not record the profile browser launch: %s", exc)
            logger.info("profile browser ready on port %d (profile %s)", port, resolved)
            return url
        time.sleep(0.5)

    logger.warning(
        "profile browser did not answer on port %d within %.0fs; not escalating",
        port, _LAUNCH_WAIT_SECONDS,
    )
    return None
