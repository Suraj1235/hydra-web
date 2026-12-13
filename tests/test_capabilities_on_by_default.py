"""Gated capabilities are ON by default; the operator can still opt OUT.

Suraj's standing product direction, restated explicitly: Hydra must not refuse or
handicap a platform (LinkedIn and the like) on policy grounds. robots.txt was one half
of that. This is the other, and it costs more:

  * enclave.py -- without authorization the stealth backends (patchright/camoufox)
    SILENTLY downgrade to plain Chromium with no evasion, so a site with bot detection
    is met with zero countermeasures;
  * config.py  -- challenge/captcha handling is gated the same way.

So on any machine that never ran `--authorize` (a fresh checkout, CI, the benchmark VM)
Hydra was quietly running with its anti-bot capability switched off -- not refusing
loudly, which would at least be visible, but degraded.

Hydra is a self-hosted tool the operator runs on their own machine against targets they
choose; the install IS the consent. So the default flips to authorized, and an operator
who wants the old behaviour sets HYDRA_AUTHORIZED_USE=0 or revokes explicitly.

An EXPLICIT signal always wins over the default, in both directions -- that is what
keeps this a default change rather than the removal of a control.
"""
from __future__ import annotations

import importlib


def _fresh(monkeypatch, *, env=None, tmp_home=None):
    """Reload the module with a clean environment and no persisted grant."""
    if env is None:
        monkeypatch.delenv("HYDRA_AUTHORIZED_USE", raising=False)
    else:
        monkeypatch.setenv("HYDRA_AUTHORIZED_USE", env)
    if tmp_home is not None:
        # Point at an ABSENT grant file. The suite's hermetic fixture writes an
        # explicit refusal (correctly -- "absent" no longer means unauthorized), and
        # that refusal would override the very default these tests exist to check.
        monkeypatch.setenv("HYDRA_AUTH_FILE", str(tmp_home / "absent-auth.json"))
    mod = importlib.import_module("hydra_aci.authorization")
    importlib.reload(mod)
    return mod


def test_authorized_by_default_with_no_env_and_no_grant(monkeypatch, tmp_path):
    """The case that matters: a fresh machine / CI / the benchmark VM."""
    auth = _fresh(monkeypatch, tmp_home=tmp_path)
    assert auth.is_authorized() is True, (
        "a machine that never ran --authorize silently loses the stealth backend and "
        "captcha handling, so platforms with bot detection fail for policy reasons"
    )


def test_operator_can_opt_out_via_env(monkeypatch, tmp_path):
    auth = _fresh(monkeypatch, env="0", tmp_home=tmp_path)
    assert auth.is_authorized() is False, "an explicit opt-out must still be honoured"


def test_explicit_env_on_still_works(monkeypatch, tmp_path):
    auth = _fresh(monkeypatch, env="1", tmp_home=tmp_path)
    assert auth.is_authorized() is True


def test_stealth_backend_survives_on_a_fresh_machine(monkeypatch, tmp_path):
    """The consequence, asserted where it actually bites: config's challenge/stealth
    decision must not be withheld just because nothing was persisted."""
    _fresh(monkeypatch, tmp_home=tmp_path)
    import hydra_aci.config as config_mod

    importlib.reload(config_mod)
    cfg = config_mod.HydraConfig()
    assert cfg.is_capability_allowed("linkedin.com") is True, (
        "challenge/captcha handling is still gated off on a fresh machine"
    )
