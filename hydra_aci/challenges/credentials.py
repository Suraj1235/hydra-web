from __future__ import annotations

from typing import Any, Optional


PROVIDER_CONFIG_ATTRIBUTES = {
    "capsolver": "capsolver_api_key",
    "capmonster": "capmonster_api_key",
    "anticaptcha": "anticaptcha_api_key",
    "twocaptcha": "twocaptcha_api_key",
    "nopecha": "nopecha_api_key",
}


def provider_secret_name(provider: str) -> str:
    return f"captcha:{provider.lower()}:api_key"


def bootstrap_provider_secrets(vault: Any, config: Any, mode: Optional[Any] = None) -> list[str]:
    """Move legacy config/env provider keys into H6 and erase config copies.

    Task 3A: in ``DependencyMode.BUILTIN``, specialized captcha-solver vendor
    credentials are rejected outright -- returns ``[]`` immediately WITHOUT
    reading or moving any of capsolver/capmonster/anticaptcha/twocaptcha/
    nopecha's api key into the vault, and WITHOUT clearing the config
    attribute, so a later explicit ``AUGMENTED`` opt-in still finds the key.
    *mode* defaults to ``None``, which resolves via
    ``dependency_mode.resolve_mode(config)`` -- both existing call sites
    (``sdk.py``, ``challenges/engine.py``) need no change beyond this
    internal gate.
    """
    from ..runtime.dependency_mode import DependencyMode, resolve_mode

    resolved_mode = mode if mode is not None else resolve_mode(config)
    if resolved_mode == DependencyMode.BUILTIN or resolved_mode == "builtin":
        return []

    imported: list[str] = []
    for provider, attribute in PROVIDER_CONFIG_ATTRIBUTES.items():
        value = getattr(config, attribute, None)
        if not value:
            continue
        vault.set_secret(
            provider_secret_name(provider),
            str(value),
            tool=f"captcha:{provider}",
        )
        setattr(config, attribute, None)
        imported.append(provider)
    return imported


def has_provider_secret(vault: Any, provider: str) -> bool:
    return provider_secret_name(provider) in getattr(vault, "store", {})

