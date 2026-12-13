"""Cross-head login/session orchestration (Task 9) + OAuth2 (Task 9b).

This package composes Head 5 (:class:`~hydra_aci.heads.head5_camouflage.
BiometricCamouflage`), Head 6 (:class:`~hydra_aci.heads.head6_vault.
SecurityVault`), and the runtime FSM (:mod:`hydra_aci.runtime.fsm`) to drive
an authenticated login flow on an auth-gated site without ever letting a
plaintext secret cross a head boundary as *data* -- only opaque
:class:`~hydra_aci.heads.head6_vault.SecretHandle` /
:class:`~hydra_aci.heads.head6_vault.InjectionDescriptor` values do.

See :mod:`hydra_aci.auth.sessions` for the :class:`LoginOrchestrator` entry
point, and :mod:`hydra_aci.auth.oauth` / :mod:`hydra_aci.auth.providers` for
the OAuth2 Authorization-Code + PKCE + Dynamic Client Registration flows,
which use the same handle-only Head 6 seam for ``client_secret``/
``access_token``/``refresh_token`` values.
"""

from .oauth import (
    ClientRegistration,
    OAuthError,
    OAuthTokenHandles,
    PKCEPair,
    build_authorization_url,
    code_challenge_s256,
    exchange_code_for_token,
    generate_code_verifier,
    generate_pkce_pair,
    generate_state,
    refresh_token,
    register_client,
)
from .providers import (
    GITHUB,
    GOOGLE,
    KNOWN_PROVIDERS,
    OAuthProvider,
    OAuthProviderError,
    discover_provider,
    provider_metadata_to_oauth_provider,
)
from .sessions import LoginOrchestrator

__all__ = [
    "LoginOrchestrator",
    # oauth.py
    "OAuthError",
    "PKCEPair",
    "generate_code_verifier",
    "code_challenge_s256",
    "generate_pkce_pair",
    "generate_state",
    "build_authorization_url",
    "OAuthTokenHandles",
    "exchange_code_for_token",
    "refresh_token",
    "ClientRegistration",
    "register_client",
    # providers.py
    "OAuthProvider",
    "OAuthProviderError",
    "GOOGLE",
    "GITHUB",
    "KNOWN_PROVIDERS",
    "discover_provider",
    "provider_metadata_to_oauth_provider",
]
