"""OAuth2/OIDC provider model + discovery (Task 9b).

This module holds no secrets -- an :class:`OAuthProvider` is a plain,
non-secret description of *where* an OAuth2 flow talks to (issuer +
authorization/token/registration endpoints + advertised scopes), built
either from a hard-coded preset below or fetched at runtime via
:func:`discover_provider` (an OpenID Connect Discovery
``.well-known/openid-configuration`` lookup, RFC 8414 / OIDC Discovery 1.0).

See :mod:`hydra_aci.auth.oauth` for the PKCE / authorization-URL / token
exchange / refresh / Dynamic Client Registration flows that consume an
``OAuthProvider``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Sequence

import httpx


class OAuthProviderError(RuntimeError):
    """Raised when a provider cannot be built (e.g. discovery document is
    missing a required endpoint, or the discovery request itself fails)."""


@dataclass(frozen=True)
class OAuthProvider:
    """Non-secret description of an OAuth2/OIDC authorization server.

    Every field here is safe to log, embed in a descriptor, or return from a
    tool call -- none of them are secret material. Client credentials
    (``client_id``/``client_secret``) and issued tokens are handled
    separately in :mod:`hydra_aci.auth.oauth`, always via the Head 6
    :class:`~hydra_aci.heads.head6_vault.SecurityVault`.
    """

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: Optional[str] = None
    scopes: Sequence[str] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        # Normalize to a tuple so callers get a stable, hashable, immutable
        # sequence regardless of what iterable was passed in.
        object.__setattr__(self, "scopes", tuple(self.scopes))


# ---------------------------------------------------------------------------
# A couple of common, hard-coded provider presets.
#
# These are non-secret, publicly documented endpoint URLs -- no network call
# is made to build them. Providers not listed here (or any provider whose
# endpoints may have moved) should use `discover_provider` instead.
# ---------------------------------------------------------------------------

GOOGLE = OAuthProvider(
    issuer="https://accounts.google.com",
    authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
    token_endpoint="https://oauth2.googleapis.com/token",
    registration_endpoint=None,
    scopes=("openid", "email", "profile"),
)

GITHUB = OAuthProvider(
    issuer="https://github.com",
    authorization_endpoint="https://github.com/login/oauth/authorize",
    token_endpoint="https://github.com/login/oauth/access_token",
    registration_endpoint=None,
    scopes=("read:user",),
)

KNOWN_PROVIDERS: Dict[str, OAuthProvider] = {
    "google": GOOGLE,
    "github": GITHUB,
}


def provider_metadata_to_oauth_provider(
    issuer: str,
    document: Dict[str, Any],
    *,
    scopes: Optional[Sequence[str]] = None,
) -> OAuthProvider:
    """Build an :class:`OAuthProvider` from a parsed discovery document.

    Args:
        issuer: The issuer identifier used to look up the document (kept as
            a fallback if the document itself omits ``issuer``).
        document: The parsed JSON body of a
            ``.well-known/openid-configuration`` (or RFC 8414
            ``.well-known/oauth-authorization-server``) response.
        scopes: Optional explicit scope list to request; defaults to the
            document's advertised ``scopes_supported``.

    Raises:
        OAuthProviderError: If the document is missing
            ``authorization_endpoint`` or ``token_endpoint`` -- both are
            required for the Authorization-Code + PKCE flow this package
            implements.
    """

    authorization_endpoint = document.get("authorization_endpoint")
    token_endpoint = document.get("token_endpoint")
    if not authorization_endpoint or not token_endpoint:
        raise OAuthProviderError(
            f"Discovery document for issuer {issuer!r} is missing "
            "'authorization_endpoint' and/or 'token_endpoint'."
        )
    return OAuthProvider(
        issuer=str(document.get("issuer") or issuer),
        authorization_endpoint=str(authorization_endpoint),
        token_endpoint=str(token_endpoint),
        registration_endpoint=(
            str(document["registration_endpoint"])
            if document.get("registration_endpoint")
            else None
        ),
        scopes=tuple(scopes) if scopes else tuple(document.get("scopes_supported") or ()),
    )


async def discover_provider(
    issuer: str,
    *,
    scopes: Optional[Sequence[str]] = None,
    http_client: Optional[httpx.AsyncClient] = None,
    timeout: float = 10.0,
) -> OAuthProvider:
    """Fetch ``{issuer}/.well-known/openid-configuration`` and build a provider.

    Args:
        issuer: The provider's issuer URL (no trailing ``/.well-known/...``
            suffix -- that suffix is appended here per OIDC Discovery 1.0 /
            RFC 8414).
        scopes: Optional explicit scope list; defaults to the document's
            advertised ``scopes_supported``.
        http_client: Optional ``httpx.AsyncClient`` to use (tests inject an
            ``httpx.MockTransport``-backed client here so no real network
            call is made). A private client is created and closed when
            omitted.
        timeout: Request timeout in seconds, used only when this call
            creates its own client.

    Raises:
        OAuthProviderError: If the HTTP request fails, the response is not
            JSON, or the document is missing a required endpoint.
    """

    well_known_url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout)
    try:
        try:
            response = await client.get(well_known_url)
            response.raise_for_status()
            document = response.json()
        except httpx.HTTPError as exc:
            raise OAuthProviderError(
                f"Discovery request to {well_known_url!r} failed: {exc}"
            ) from exc
        except ValueError as exc:
            raise OAuthProviderError(
                f"Discovery response from {well_known_url!r} was not valid JSON."
            ) from exc
    finally:
        if owns_client:
            await client.aclose()

    if not isinstance(document, dict):
        raise OAuthProviderError(
            f"Discovery response from {well_known_url!r} was not a JSON object."
        )
    return provider_metadata_to_oauth_provider(issuer, document, scopes=scopes)


__all__ = [
    "OAuthProvider",
    "OAuthProviderError",
    "GOOGLE",
    "GITHUB",
    "KNOWN_PROVIDERS",
    "discover_provider",
    "provider_metadata_to_oauth_provider",
]
