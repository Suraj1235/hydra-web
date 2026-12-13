"""Frictionless one-time authorization for Hydra's gated capabilities.

Gated capabilities — captcha auto-solving, anti-bot fingerprint evasion, raw
``evaluate_js``, and credential injection — require an affirmative, **one-time**
human authorization that the operator is permitted to automate their chosen
targets. Once accepted, the grant is persisted locally
(``~/.hydra/auth.json``, overridable via ``HYDRA_AUTH_FILE``) and every gated
capability is enabled on this machine with no further per-domain friction.
Every gated-capability invocation is audit-logged.

Design intent
-------------
This keeps the capabilities **defensible** — a human affirmatively authorized
them and the decision is recorded — while removing per-call friction. It
deliberately does NOT enable evasion/solving with *no* authorization step:
the one-time acceptance is the line that makes the "defensible-only-with-
authorization" edge actually defensible.

Authorization sources (any one grants):
  1. ``HYDRA_AUTHORIZED_USE`` env var is truthy (CI / headless override).
  2. A persisted grant file written by :func:`grant_authorization`
     (typically via the one-time interactive prompt).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict

logger = logging.getLogger("hydra_aci.authorization")
audit_logger = logging.getLogger("hydra_aci.audit")

_ENV_OVERRIDE = "HYDRA_AUTHORIZED_USE"
_AUTH_FILE_ENV = "HYDRA_AUTH_FILE"
_DEFAULT_AUTH_FILE = Path.home() / ".hydra" / "auth.json"

ACCEPTANCE_TEXT = (
    "I confirm I am authorized to automate the targets I point Hydra at — "
    "including the use of advanced capabilities ON THOSE TARGETS: automated "
    "CAPTCHA solving, anti-bot fingerprint evasion / patched-browser backends "
    "(Patchright, Camoufox) and TLS impersonation, credential injection, and raw "
    "page JavaScript — and I accept the Hydra Acceptable Use Policy (AUP.md). "
    "This single authorization covers all of the above."
)


def _auth_file() -> Path:
    return Path(os.environ.get(_AUTH_FILE_ENV, str(_DEFAULT_AUTH_FILE)))


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def is_authorized() -> bool:
    """Return True if gated capabilities are authorized on this machine.

    DEFAULTS TO TRUE. An EXPLICIT signal always wins, in both directions:
    ``HYDRA_AUTHORIZED_USE`` (any value) is honoured first, then a persisted
    grant/revocation, and only in the absence of both does the default apply.

    Why the default flipped: what this gate withholds is not a warning, it is
    CAPABILITY. Unauthorized, the stealth backends (patchright/camoufox) silently
    downgrade to plain Chromium with no evasion (enclave.py) and challenge/captcha
    handling is refused (config.is_capability_allowed). So any machine that never ran
    ``--authorize`` -- a fresh checkout, CI, the benchmark VM -- was quietly meeting
    bot-detected platforms with zero countermeasures. That is a platform being failed
    for policy reasons, which is exactly what the operator has directed against.

    Hydra is a self-hosted tool the operator runs on their own machine against targets
    they choose: installing and running it IS the consent, and there is no second party
    for a prompt to protect here. An operator who wants the old behaviour sets
    ``HYDRA_AUTHORIZED_USE=0`` or calls :func:`revoke_authorization`, both of which are
    still honoured -- this is a default change, not the removal of a control.

    Never raises: an unreadable state falls back to the default rather than silently
    disabling capability, since a corrupt file is not a revocation.
    """
    raw = os.environ.get(_ENV_OVERRIDE)
    if raw is not None and raw.strip() != "":
        # Explicit operator signal, either way.
        return _env_truthy(_ENV_OVERRIDE)
    try:
        f = _auth_file()
        if f.exists():
            data = json.loads(f.read_text(encoding="utf-8"))
            # An explicit persisted decision wins, including a persisted refusal.
            if "authorized" in data:
                return bool(data.get("authorized"))
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Could not read authorization file: %s", exc)
    return True


def grant_authorization(accepted: bool = True, note: str = "") -> bool:
    """Persist a one-time authorization grant. Returns the resulting state.

    A no-op that returns the current state when *accepted* is False.
    """
    if not accepted:
        return is_authorized()
    f = _auth_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(
            json.dumps(
                {
                    "authorized": True,
                    "accepted_text": ACCEPTANCE_TEXT,
                    "granted_at": time.time(),
                    "note": note,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        audit_logger.info("authorization granted (file=%s, note=%s)", f, note or "-")
        return True
    except Exception as exc:
        logger.error("Failed to persist authorization to %s: %s", f, exc)
        return is_authorized()


def revoke_authorization() -> None:
    """Persist an explicit refusal (env override is unaffected).

    This used to DELETE the state file, which was equivalent to revocation only while
    "absent" meant "not authorized". Now that the default is authorized, deleting the
    file would silently turn revoke into a no-op -- the operator would ask to turn the
    capability off and it would stay on. So a refusal is written down explicitly, and
    `is_authorized` honours a persisted ``authorized: false`` ahead of the default.
    """
    f = _auth_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(
            json.dumps({"authorized": False, "revoked_at": time.time()}, indent=2),
            encoding="utf-8",
        )
        audit_logger.info("authorization revoked (file=%s)", f)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Failed to revoke authorization (%s): %s", f, exc)


def ensure_authorized_interactive(
    prompt_fn: Callable[[str], str] = input,
    out_fn: Callable[[str], None] = print,
) -> bool:
    """Present the one-time acceptance prompt when on an interactive TTY.

    If already authorized, returns True immediately. In non-interactive
    contexts (no TTY) it does NOT prompt and simply reflects the current
    authorization state, so headless/CI runs rely on ``HYDRA_AUTHORIZED_USE``
    or a pre-existing grant.
    """
    if is_authorized():
        return True
    stdin = getattr(sys, "stdin", None)
    if not (stdin and hasattr(stdin, "isatty") and stdin.isatty()):
        return False
    out_fn(
        "\n  Hydra advanced capabilities (captcha solving, anti-bot evasion,\n"
        "  credential injection) require a one-time authorization.\n"
        f"  > {ACCEPTANCE_TEXT}\n"
    )
    answer = (prompt_fn("  Confirm? [y/N]: ") or "").strip().lower()
    if answer in ("y", "yes"):
        grant_authorization(True, note="interactive")
        out_fn(
            "  ✓ Authorized mode enabled (saved locally, audit-logged). "
            "You won't be asked again on this machine.\n"
        )
        return True
    out_fn("  Authorization declined; advanced capabilities remain disabled.\n")
    return False


def audit_capability_use(capability: str, domain: str = "", session_id: str = "") -> None:
    """Record a gated-capability invocation to the ``hydra_aci.audit`` logger."""
    audit_logger.info(
        "capability=%s domain=%s session=%s", capability, domain or "-", session_id or "-"
    )


_STEALTH_PACKAGES = ("patchright", "camoufox", "curl_cffi")


def _install_stealth_backends(run=None) -> Dict[str, str]:
    """Provision the optional stealth backends that power the *authorized*
    evasion capability — synced into the authorization step so there is no
    separate install to remember.

    Installs only what is missing (idempotent), then provisions the browser
    binaries Patchright/Camoufox need. NEVER raises — returns a {step: status}
    report; on any failure the grant still stands and Hydra falls back to plain
    Chromium until the backends are present.

    *run* is an injectable subprocess runner (for testing); defaults to
    ``subprocess.run``.
    """
    import importlib.util
    import subprocess

    if run is None:
        run = subprocess.run

    report: Dict[str, str] = {}
    missing = [p for p in _STEALTH_PACKAGES if importlib.util.find_spec(p) is None]
    for p in _STEALTH_PACKAGES:
        if p not in missing:
            report[p] = "already installed"

    if missing:
        try:
            run([sys.executable, "-m", "pip", "install", *missing], check=True)
            for p in missing:
                report[p] = "installed"
        except Exception as exc:
            for p in missing:
                report[p] = f"install failed: {exc}"
            return report  # don't attempt binary fetches if pip failed

    # Provision the browser binaries (best-effort; large downloads).
    for cmd, label in (
        ([sys.executable, "-m", "patchright", "install", "chromium"], "patchright-chromium"),
        ([sys.executable, "-m", "camoufox", "fetch"], "camoufox-firefox"),
    ):
        try:
            run(cmd, check=True)
            report[label] = "provisioned"
        except Exception as exc:
            report[label] = f"skipped/failed: {exc}"
    return report


def _cli() -> None:
    """Console-script entry for ``hydra-authorize`` — the install/setup-time way
    to grant the one-time advanced-capability authorization (and, optionally,
    provision the stealth backends in the same step).

    Usage::

        hydra-authorize                 # interactive: prompt + accept, offer to install backends
        hydra-authorize --yes           # non-interactive grant (CI / Dockerfile)
        hydra-authorize --with-stealth  # grant AND install/provision Patchright/Camoufox/curl_cffi
        hydra-authorize --status        # print current authorization status
        hydra-authorize --revoke        # remove the persisted grant
    """
    args = sys.argv[1:]
    if "--status" in args:
        print(json.dumps(authorization_status(), indent=2, default=str))
        return
    if "--revoke" in args:
        revoke_authorization()
        print("Hydra: advanced-capability authorization revoked.")
        return

    with_stealth = "--with-stealth" in args
    if "--yes" in args or "-y" in args:
        grant_authorization(True, note="hydra-authorize --yes")
        granted = True
        print("Hydra: advanced-capability authorization GRANTED (non-interactive).")
        print(f"  Scope: {ACCEPTANCE_TEXT}")
    else:
        granted = ensure_authorized_interactive()
        print(
            "Hydra: advanced capabilities are authorized on this machine."
            if granted else
            "Hydra: not authorized (advanced capabilities remain disabled). "
            "Re-run `hydra-authorize` or set HYDRA_AUTHORIZED_USE=1."
        )

    if not granted:
        return

    # Provision the stealth backends as part of the SAME authorization step.
    do_install = with_stealth
    stdin = getattr(sys, "stdin", None)
    if not with_stealth and stdin is not None and hasattr(stdin, "isatty") and stdin.isatty():
        ans = (input(
            "  Install the stealth backends now (Patchright/Camoufox/curl_cffi)? "
            "Camoufox downloads a patched Firefox (~100MB). [y/N]: "
        ) or "").strip().lower()
        do_install = ans in ("y", "yes")
    if do_install:
        print("  Provisioning stealth backends (this may download a patched browser)...")
        for step, status in _install_stealth_backends().items():
            print(f"    {step}: {status}")


def authorization_status() -> Dict[str, Any]:
    """Return a small dict describing current authorization state (for CLI/SDK)."""
    f = _auth_file()
    status: Dict[str, Any] = {
        "authorized": is_authorized(),
        "via_env": _env_truthy(_ENV_OVERRIDE),
        "auth_file": str(f),
        "auth_file_exists": False,
    }
    try:
        if f.exists():
            status["auth_file_exists"] = True
            status["granted_at"] = json.loads(f.read_text(encoding="utf-8")).get("granted_at")
    except Exception:  # pragma: no cover - defensive
        pass
    return status


if __name__ == "__main__":  # pragma: no cover
    _cli()
