"""`HYDRA_LOG_LEVEL` must actually change what gets logged.

`config.py` reads the env var into `HydraConfig.log_level` and nothing ever
applies it, so the documented knob did nothing:

    config.log_level                              -> "INFO"   (env honoured)
    logging.getLogger("hydra_aci.runtime.orchestrator")
        .getEffectiveLevel()                      -> WARNING  (never applied)

Compounding it, the one function that could apply a level --
`setup_structured_logging` -- configures the logger named ``hydra`` while every
module logs under ``hydra_aci.*`` (`logging.getLogger(__name__)`), so it could not
have affected them even if something called it. Nothing does.

CONCRETE HARM, not tidiness: an operator cannot raise the level to diagnose a live
run. It produced a wrong inference during this session's C11 investigation -- a run
launched with HYDRA_LOG_LEVEL=INFO to check whether the in-loop grounding bounce
fired (it logs at logger.info) came back with zero INFO lines, which reads as "the
bounce never fired" when in fact the level was still WARNING and that line could
never have been emitted.

Same defect class as the timeout knobs made real in 4cdbeb7 (a declared,
env-overridable setting with no effect).

DELIBERATELY NARROW: the level is applied only when the env var is EXPLICITLY set,
so default behaviour is byte-identical (Hydra does not become chatty for every
embedder just because the config default happens to say "INFO"). `propagate` stays
True -- flipping it would break pytest's caplog for hydra_aci loggers. A handler is
attached ONLY when the application configured none anywhere (see the second half of
this file: the level alone leaves INFO records dropped by Python's last-resort
handler, so the knob still showed the operator nothing).
"""
from __future__ import annotations

import importlib
import logging

import pytest


@pytest.fixture(autouse=True)
def _restore_logging():
    """Logging is global; save and restore so these tests cannot leak level
    changes into the rest of the suite."""
    logger = logging.getLogger("hydra_aci")
    before_level = logger.level
    yield
    logger.setLevel(before_level)


def _module_logger() -> logging.Logger:
    from hydra_aci.runtime import orchestrator

    return logging.getLogger(orchestrator.__name__)


def test_env_var_actually_raises_the_module_logger_level(monkeypatch):
    logging.getLogger("hydra_aci").setLevel(logging.WARNING)
    monkeypatch.setenv("HYDRA_LOG_LEVEL", "INFO")

    from hydra_aci.config import HydraConfig

    config = HydraConfig()

    assert config.log_level.upper() == "INFO"
    assert _module_logger().isEnabledFor(logging.INFO), (
        "HYDRA_LOG_LEVEL=INFO was read into config.log_level but never applied -- "
        "an operator raising the level still sees nothing, and an absence of INFO "
        "lines is not evidence that the code path did not run"
    )


def test_debug_level_is_also_honoured(monkeypatch):
    logging.getLogger("hydra_aci").setLevel(logging.WARNING)
    monkeypatch.setenv("HYDRA_LOG_LEVEL", "DEBUG")

    from hydra_aci.config import HydraConfig

    HydraConfig()

    assert _module_logger().isEnabledFor(logging.DEBUG)


def test_default_is_unchanged_when_the_env_var_is_absent(monkeypatch):
    """Guard the narrowing: without the env var, Hydra must NOT force its config
    default onto the logger and start emitting INFO for every embedder."""
    monkeypatch.delenv("HYDRA_LOG_LEVEL", raising=False)
    logging.getLogger("hydra_aci").setLevel(logging.WARNING)

    from hydra_aci.config import HydraConfig

    HydraConfig()

    assert logging.getLogger("hydra_aci").level == logging.WARNING, (
        "constructing a config with no env override silently changed the level"
    )


def test_setup_structured_logging_targets_the_hierarchy_modules_actually_use():
    """It configured the logger named "hydra"; every module logs under
    "hydra_aci.*", so it was a no-op for all of them."""
    structured_logging = importlib.import_module("hydra_aci.structured_logging")
    logging.getLogger("hydra_aci").setLevel(logging.WARNING)

    structured_logging.setup_structured_logging("INFO")
    try:
        assert _module_logger().isEnabledFor(logging.INFO), (
            "setup_structured_logging did not affect hydra_aci.* loggers"
        )
    finally:
        # It installs a handler and disables propagation; undo both so the rest of
        # the suite (and caplog) is unaffected.
        hydra_aci_logger = logging.getLogger("hydra_aci")
        hydra_aci_logger.handlers.clear()
        hydra_aci_logger.propagate = True


# --- the level alone is not enough: output needs a handler -------------------
#
# Raising the `hydra_aci` logger's LEVEL lets records pass that logger's own
# check, but they then propagate to the root logger. An application that never
# called logging.basicConfig() has no root handler, so Python falls back to the
# "handler of last resort", which emits WARNING and above ONLY -- every INFO record
# is dropped at output. So HYDRA_LOG_LEVEL=INFO still showed the operator nothing.
#
# Proven live, twice: a C11 board probe launched with HYDRA_LOG_LEVEL=INFO produced
# an 11-line log containing only Head 4/Head 5 WARNINGs. The first commit's
# end-to-end check passed only because it called logging.basicConfig() itself,
# which the board driver does not.
#
# Setting the env var is an explicit operator request for diagnostics, so it now
# also ensures a handler EXISTS -- but only when the application configured none,
# so we never duplicate an app's own logging. `propagate` stays True so pytest's
# caplog keeps working.


@pytest.fixture
def _isolated_handlers():
    root = logging.getLogger()
    hydra = logging.getLogger("hydra_aci")
    saved = (list(root.handlers), list(hydra.handlers), hydra.propagate, hydra.level)
    yield root, hydra
    root.handlers, hydra.handlers, hydra.propagate, hydra.level = (
        saved[0], saved[1], saved[2], saved[3],
    )


def test_a_handler_is_ensured_when_the_app_configured_none(monkeypatch, _isolated_handlers):
    root, hydra = _isolated_handlers
    root.handlers = []
    hydra.handlers = []
    monkeypatch.setenv("HYDRA_LOG_LEVEL", "INFO")

    from hydra_aci.config import HydraConfig

    HydraConfig()

    assert hydra.handlers, (
        "level was raised but no handler exists anywhere, so INFO records still hit "
        "Python's last-resort handler and are dropped -- the operator sees nothing"
    )
    assert hydra.propagate is True, "propagate must stay True or caplog breaks"


def test_no_handler_is_added_when_the_app_already_has_one(monkeypatch, _isolated_handlers):
    """Never duplicate an application's own logging setup."""
    root, hydra = _isolated_handlers
    root.handlers = [logging.StreamHandler()]
    hydra.handlers = []
    monkeypatch.setenv("HYDRA_LOG_LEVEL", "INFO")

    from hydra_aci.config import HydraConfig

    HydraConfig()

    assert not hydra.handlers, "added a duplicate handler on top of the app's own"


def test_no_handler_when_the_env_var_is_absent(monkeypatch, _isolated_handlers):
    """A plain embedder that never asked for logs gets nothing attached."""
    root, hydra = _isolated_handlers
    root.handlers = []
    hydra.handlers = []
    monkeypatch.delenv("HYDRA_LOG_LEVEL", raising=False)

    from hydra_aci.config import HydraConfig

    HydraConfig()

    assert not hydra.handlers
