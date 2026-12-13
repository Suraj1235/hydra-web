"""Browser engine/backend selection for the real browser-as-probe loop.

Task 8 step 2 requires picking "Lightpanda or a lightweight engine for
compatible read/probe work, Chromium/Patchright/Camoufox for complex
interaction, and remote runtimes for configured scale or hostile
environments." Today ``hydra_aci.enclave.BrowserEnclave`` already resolves a
single configured backend once per session
(``BrowserEnclave._resolve_configured_backend``); this module is the seam
for a probe-loop-aware, per-step decision on top of that existing set of
backends, not a new backend implementation.

``select_engine`` is pure policy: it never launches a browser, imports
Playwright, or touches the network. It only *names* one of
:data:`VALID_ENGINES` for the caller to hand to ``BrowserEnclave`` (or an
equivalent constructor). Availability probing (``importlib`` checks for
optional packages) is the only I/O-adjacent thing it does, and that is
side-effect free.

Decision table
--------------

Evaluated top-to-bottom; the first matching row wins::

    1. context["engine_override"] set               -> that engine
                                                         (availability-resolved,
                                                         mirrors BrowserEnclave's
                                                         own fallback-to-chromium
                                                         behavior)
    2. config.browser_backend != "chromium"          -> that engine
       (explicit non-default config override)           (availability-resolved)
    3. context["remote_scale"] is True                -> "browserbase"
       OR (hostile AND browserbase configured)           (if configured, else
                                                            falls through)
    4. hostile is True                                -> "camoufox", else
                                                            "patchright", else
                                                            "chromium"
                                                            (whichever stealth
                                                            engine is available)
    5. goal_complexity in                             -> "lightpanda" if
       {"read_only", "probe_compatible"}                  configured, else
                                                            "chromium"
    6. goal_complexity in                             -> "chromium"
       {"interactive", "complex_interaction"}             (default full engine;
       (or unspecified)                                   Patchright/Camoufox
                                                           remain available via
                                                           explicit override)

"Configured"/"available" means: ``lightpanda`` requires a
``lightpanda_url``; ``browserbase`` requires a ``browserbase_api_key``;
``cdp`` requires a ``cdp_url``; ``patchright``/``camoufox`` require the
respective package to be importable. When a requested backend is not
available, selection falls back to ``"chromium"`` — the same fallback
``BrowserEnclave.start`` documents for its own backend resolution.
"""

from __future__ import annotations

import importlib.util
from typing import Any, Iterable, Optional

#: The valid backend identifiers accepted by
#: ``hydra_aci.enclave.BrowserEnclave._resolve_configured_backend``. Kept in
#: sync with that set so callers of ``select_engine`` can validate a result
#: without importing the enclave module.
VALID_ENGINES = (
    "chromium",
    "firefox",
    "webkit",
    "browserbase",
    "lightpanda",
    "cdp",
    "patchright",
    "camoufox",
)

#: Backends considered "lightweight" — cheap to spin up and sufficient for
#: read-only/probe-compatible traffic (navigation, XHR observation, no
#: complex interaction).
_LIGHTWEIGHT_ENGINES = ("lightpanda",)

#: Backends considered stealth-capable full engines, preferred for hostile
#: (anti-automation / challenge-flagged) sites, in preference order.
_STEALTH_ENGINES = ("camoufox", "patchright")

# Same two engines, CDP-capable one FIRST. Used when stealth is merely PREFERRED
# (the default posture) rather than a response to observed hostility.
#
# Why the split: camoufox is a Firefox fork, and Playwright's CDP endpoint
# (`new_cdp_session`, which Head 2 uses for `Accessibility.getFullAXTree`) is
# Chromium-only. With camoufox first, EVERY browser mount on a non-hostile site
# lost its AXTree and Head 2 fell through to an empty stub tree + direct-DOM
# recovery, so the driver was handed a degraded tool menu on every interactive
# class. Patchright is a patched CHROMIUM, so it keeps the anti-detection
# properties AND a working CDP compile. Observed hostility still gets camoufox's
# stronger engine-level fingerprint spoofing (see select_engine) -- this only
# changes the default, where compile quality dominates and there is no attacker
# to evade yet.
_CDP_CAPABLE_STEALTH_ENGINES = ("patchright", "camoufox")

_DEFAULT_ENGINE = "chromium"

_READ_ONLY_COMPLEXITIES = frozenset({"read_only", "probe_compatible"})


def _get(context: Any, key: str, default: Any = None) -> Any:
    """Read ``key`` off ``context``, which may be a dict or a plain object."""
    if context is None:
        return default
    if isinstance(context, dict):
        return context.get(key, default)
    return getattr(context, key, default)


def _package_importable(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _configured_backends(context: Any) -> Optional[Iterable[str]]:
    """Test/override seam: an explicit iterable of available backend ids.

    When provided, this replaces real ``importlib``/config-based detection
    entirely (used by tests to simulate environments without installing the
    optional packages).
    """
    override = _get(context, "available_backends", None)
    if override is None:
        return None
    return set(override)


def _is_available(engine: str, context: Any, config: Any, dependency_mode: Any = None) -> bool:
    """Task 3A note: *dependency_mode* is an optional, currently-unused
    pass-through seam (defaulted so every existing caller/test is
    unaffected). It exists so a later task's asset-backed patchright/
    camoufox install (``runtime.assets`` / ``runtime.upstreams``) has an
    explicit wiring point here without changing today's selection logic --
    availability still resolves via the existing ``_package_importable``
    check unchanged. No behavior change in this task.
    """
    forced = _configured_backends(context)
    if forced is not None:
        return engine in forced

    if engine in ("chromium", "firefox", "webkit"):
        # Bundled local Playwright browsers; always considered available —
        # BrowserEnclave launches these directly with no extra config.
        return True
    if engine == "lightpanda":
        return bool(
            _get(context, "lightpanda_url", None)
            or getattr(config, "lightpanda_url", None)
        )
    if engine == "cdp":
        return bool(
            _get(context, "cdp_url", None)
            or getattr(config, "cdp_endpoint", None)
        )
    if engine == "browserbase":
        return bool(_get(context, "browserbase_api_key", None))
    if engine == "patchright":
        return _package_importable("patchright")
    if engine == "camoufox":
        return _package_importable("camoufox")
    return False


def _resolve_with_fallback(requested: str, context: Any, config: Any) -> str:
    """Resolve ``requested`` to itself when available, else ``"chromium"``.

    Mirrors ``BrowserEnclave.start``'s documented behavior: an unavailable
    lightpanda/cdp/browserbase/patchright/camoufox backend falls back to a
    local Chromium launch rather than failing selection outright.
    """
    if requested not in VALID_ENGINES:
        return _DEFAULT_ENGINE
    if _is_available(requested, context, config):
        return requested
    return _DEFAULT_ENGINE


def select_engine(context: Any) -> str:
    """Select a browser engine/backend for the next probe-loop step.

    Args:
        context: Probe/session context carrying the signals a selection
            decision needs. Recognized keys (dict) / attributes (object),
            all optional:

            - ``goal_complexity`` (str): ``"read_only"``,
              ``"probe_compatible"``, ``"interactive"``, or
              ``"complex_interaction"``. Defaults to ``"interactive"``.
            - ``hostile`` (bool): True when H7 has already observed
              anti-automation/challenge signals for this session. Defaults
              to ``False``.
            - ``remote_scale`` (bool): True when this session is configured
              to require remote/scaled execution. Defaults to ``False``.
            - ``engine_override`` (str): an explicit forced backend name;
              takes priority over every other signal (still
              availability-resolved — see module docstring).
            - ``config`` (HydraConfig-like): consulted for
              ``browser_backend`` (an explicit non-``"chromium"`` value is
              treated as a config-level override) and ``lightpanda_url`` /
              ``cdp_endpoint`` (availability signals).
            - ``lightpanda_url`` / ``cdp_url`` / ``browserbase_api_key``:
              direct availability signals, mirroring
              ``BrowserEnclave.__init__``'s own constructor parameters.
              These take precedence over the equivalent ``config``
              attributes when both are supplied.
            - ``available_backends`` (Iterable[str]): test/override seam
              that replaces all real availability detection.

    Returns:
        One backend identifier from :data:`VALID_ENGINES`, suitable to pass
        through to ``BrowserEnclave`` construction/configuration for the
        next probe step.
    """
    config = _get(context, "config", None)

    # 1. Explicit per-call override always wins (availability-resolved).
    override = _get(context, "engine_override", None)
    if override:
        return _resolve_with_fallback(override, context, config)

    # 2. Explicit config-level override (browser_backend != default).
    config_backend = getattr(config, "browser_backend", None) if config is not None else None
    if config_backend and config_backend != _DEFAULT_ENGINE:
        return _resolve_with_fallback(config_backend, context, config)

    # Stealth mode (operator opt-in via config.stealth_mode) forces the
    # stealth-engine preference for every step, not just under observed
    # hostility — the whole point of opting in is to always look human.
    stealth_always = bool(getattr(config, "stealth_mode", False)) if config is not None else False
    stealth_preferred = bool(getattr(config, "stealth_preferred", False)) if config is not None else False
    hostile_signal = bool(_get(context, "hostile", False))
    hostile = hostile_signal or stealth_always
    remote_scale = bool(_get(context, "remote_scale", False))

    # 3. Configured-remote / hostile-with-remote-configured -> browserbase.
    if remote_scale or hostile:
        if _is_available("browserbase", context, config):
            return "browserbase"

    # 4. Hostile (and no remote configured) -> best available stealth engine.
    # OBSERVED hostility (or an explicit stealth_mode opt-in) takes maximum
    # evasion: camoufox first. A mere stealth PREFERENCE -- the default posture on
    # an ordinary site -- takes the CDP-capable engine first instead, because
    # losing the AXTree costs a good compile on every interactive class while
    # buying evasion nobody is asking for yet.
    if hostile_signal or stealth_always or stealth_preferred:
        engines = (
            _STEALTH_ENGINES
            if (hostile_signal or stealth_always)
            else _CDP_CAPABLE_STEALTH_ENGINES
        )
        for stealth_engine in engines:
            if _is_available(stealth_engine, context, config):
                return stealth_engine
        return _DEFAULT_ENGINE

    # 5. Read-only / probe-compatible work -> lightweight engine when configured.
    goal_complexity = _get(context, "goal_complexity", "interactive")
    if goal_complexity in _READ_ONLY_COMPLEXITIES:
        for lightweight_engine in _LIGHTWEIGHT_ENGINES:
            if _is_available(lightweight_engine, context, config):
                return lightweight_engine
        return _DEFAULT_ENGINE

    # 6. Interactive / complex interaction (default) -> full local engine.
    return _DEFAULT_ENGINE
