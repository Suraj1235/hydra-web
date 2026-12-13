"""OAuth2 Authorization-Code + PKCE + Dynamic Client Registration (Task 9b).

This module implements the client side of RFC 6749 (OAuth 2.0) Authorization
Code grant, hardened with RFC 7636 PKCE (S256 only -- the ``plain`` method is
intentionally not offered), plus RFC 7591 Dynamic Client Registration (DCR).

CRITICAL SECURITY INVARIANT: a ``client_secret``, ``access_token``, or
``refresh_token`` is never returned, logged, or embedded in a descriptor by
this module as a plaintext value. Every function that would otherwise hand
one back instead stores it in the Head 6
:class:`~hydra_aci.heads.head6_vault.SecurityVault` and returns an opaque
:class:`~hydra_aci.heads.head6_vault.SecretHandle` referencing it -- mirroring
the handle-only seam :mod:`hydra_aci.auth.sessions` already uses for form
login secrets. The *only* sanctioned way to read the plaintext back out is
:meth:`~hydra_aci.heads.head6_vault.SecurityVault.resolve_handle` (or
``vault.use_credentials``/``RequestSigner.sign_headers`` for the promoted
``Authorization`` header case), exactly as documented on ``SecretHandle``
itself.

The PKCE ``code_verifier`` is a short-lived, single-use value that RFC 7636
requires the *client* to send in the clear (over TLS) in the token-exchange
request body -- it is not a long-lived credential and is therefore handled
as a plain, in-memory string here (never persisted, never logged), rather
than vaulted like the three secrets named above.

Flow::

    provider = GOOGLE  # or `await discover_provider(issuer)`
    pkce = generate_pkce_pair()
    state = generate_state()
    url = build_authorization_url(
        provider, client_id, redirect_uri, scopes, state, pkce.code_challenge,
    )
    # ... user completes the browser redirect, app receives `code` + `state` ...
    handles = await exchange_code_for_token(
        provider, vault, code=code, code_verifier=pkce.code_verifier,
        client_id=client_id, redirect_uri=redirect_uri, session_id=session_id,
    )
    # handles.access_token_handle / handles.refresh_token_handle are opaque
    # SecretHandle references -- never the plaintext token.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence
from urllib.parse import urlencode, urlparse

import httpx

from ..heads.head6_vault import SecretHandle, SecurityVault
from .providers import OAuthProvider

# RFC 7636 S4.1: code_verifier is 43-128 characters from the "unreserved"
# character set (ALPHA / DIGIT / "-" / "." / "_" / "~").
_MIN_VERIFIER_LEN = 43
_MAX_VERIFIER_LEN = 128


class OAuthError(RuntimeError):
    """Raised for OAuth flow failures (transport errors, malformed
    responses, or a token/registration endpoint declining the request).

    Never constructed with a raw secret value in its message -- callers
    should describe *what* failed, not the credential involved.
    """


# ---------------------------------------------------------------------------
# PKCE (RFC 7636)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PKCEPair:
    """A PKCE ``code_verifier``/``code_challenge`` pair for one auth attempt.

    ``code_verifier`` is not vaulted (see module docstring) but callers
    should still treat it as sensitive for the lifetime of the flow: hold it
    only in memory, discard it once :func:`exchange_code_for_token` returns,
    and never log it.
    """

    code_verifier: str
    code_challenge: str
    code_challenge_method: str = "S256"


def generate_code_verifier(length: int = 96) -> str:
    """Generate an RFC 7636-compliant PKCE ``code_verifier``.

    Args:
        length: Desired verifier length in characters, must be between 43
            and 128 inclusive per RFC 7636 S4.1.

    Raises:
        ValueError: If *length* is outside the RFC-mandated range.
    """
    if not (_MIN_VERIFIER_LEN <= length <= _MAX_VERIFIER_LEN):
        raise ValueError(
            "PKCE code_verifier length must be between "
            f"{_MIN_VERIFIER_LEN} and {_MAX_VERIFIER_LEN} characters "
            f"(RFC 7636 S4.1); got {length}."
        )
    # secrets.token_urlsafe(n) base64url-encodes n random bytes, yielding
    # ~4n/3 characters drawn from [A-Za-z0-9_-] -- a subset of RFC 7636's
    # "unreserved" alphabet. Requesting `length` bytes always overshoots the
    # target character count, so trimming to `length` is safe.
    return secrets.token_urlsafe(length)[:length]


def code_challenge_s256(code_verifier: str) -> str:
    """Return the S256 PKCE ``code_challenge`` for *code_verifier*.

    ``code_challenge = BASE64URL-ENCODE(SHA256(ASCII(code_verifier)))``, with
    base64url padding stripped, per RFC 7636 S4.2. The ``plain`` transform
    method is not implemented -- S256 is the only method this module offers.
    """
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def generate_pkce_pair(length: int = 96) -> PKCEPair:
    """Generate a fresh :class:`PKCEPair` for one authorization attempt."""
    verifier = generate_code_verifier(length)
    return PKCEPair(code_verifier=verifier, code_challenge=code_challenge_s256(verifier))


def generate_state(length: int = 32) -> str:
    """Generate an unguessable ``state`` value for CSRF protection."""
    return secrets.token_urlsafe(length)


# ---------------------------------------------------------------------------
# Authorization URL (RFC 6749 S4.1.1 + RFC 7636 S4.3)
# ---------------------------------------------------------------------------


def build_authorization_url(
    provider: OAuthProvider,
    client_id: str,
    redirect_uri: str,
    scopes: Sequence[str],
    state: str,
    code_challenge: str,
    *,
    code_challenge_method: str = "S256",
    extra_params: Optional[Dict[str, str]] = None,
) -> str:
    """Build the browser-redirect authorization URL for *provider*.

    No secret is ever part of this URL -- ``client_id`` is a public
    identifier and everything else here (scopes, state, PKCE challenge) is
    non-secret by design (the ``code_challenge`` is a one-way hash of the
    verifier, not the verifier itself).
    """
    params: Dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
    }
    if extra_params:
        params.update(extra_params)
    separator = "&" if urlparse(provider.authorization_endpoint).query else "?"
    return f"{provider.authorization_endpoint}{separator}{urlencode(params)}"


# ---------------------------------------------------------------------------
# Token handles -- the only shape a token exchange/refresh ever returns.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OAuthTokenHandles:
    """Opaque references to the tokens obtained from a token exchange/refresh.

    No field on this dataclass ever holds a plaintext token -- only vault
    ``SecretHandle`` references (or ``None`` when the provider did not issue
    that token type). ``token_type``/``expires_in``/``scope`` are protocol
    metadata, not secrets, and are safe to log.
    """

    access_token_handle: SecretHandle
    refresh_token_handle: Optional[SecretHandle] = None
    token_type: str = "Bearer"
    expires_in: Optional[int] = None
    scope: Optional[str] = None


def _store_access_token(
    vault: SecurityVault,
    provider: OAuthProvider,
    access_token: str,
    *,
    domain: Optional[str],
    session_id: str,
    token_type: str,
) -> SecretHandle:
    """Store *access_token* in the vault and return an opaque handle.

    Stored under a ``placement="header"`` scope so a later
    ``vault.use_credentials(...).sign_headers(url)`` can attach it as
    ``Authorization: <token_type> <access_token>`` directly -- reusing Head
    6's existing ``RequestSigner`` scope enforcement rather than inventing a
    parallel one (the same pattern :mod:`hydra_aci.auth.sessions` uses to
    promote captured cookies).
    """
    key_name = f"__oauth_access_token__:{provider.issuer}:{session_id}:{secrets.token_urlsafe(8)}"
    header_value = f"{token_type} {access_token}" if token_type else access_token
    try:
        vault.set_secret(
            key_name,
            header_value,
            domain=domain,
            session=session_id,
            scope={"placement": "header", "header": "Authorization"},
        )
    finally:
        del header_value
    return vault.secret_handle(
        key_name, domain=domain, field_role="access_token", session=session_id
    )


def _store_refresh_token(
    vault: SecurityVault,
    provider: OAuthProvider,
    refresh_token: str,
    *,
    domain: Optional[str],
    session_id: str,
) -> SecretHandle:
    """Store *refresh_token* in the vault and return an opaque handle.

    Deliberately stored *without* a ``header``/``cookie`` placement -- a
    refresh token must never be attached to an outgoing request the way a
    bearer access token is; it is only ever read back via
    :meth:`SecurityVault.resolve_handle` from :func:`refresh_token`.
    """
    key_name = f"__oauth_refresh_token__:{provider.issuer}:{session_id}:{secrets.token_urlsafe(8)}"
    vault.set_secret(key_name, refresh_token, domain=domain, session=session_id)
    return vault.secret_handle(
        key_name, domain=domain, field_role="refresh_token", session=session_id
    )


def _store_token_response(
    vault: SecurityVault,
    provider: OAuthProvider,
    payload: Dict[str, Any],
    *,
    domain: Optional[str],
    session_id: str,
) -> OAuthTokenHandles:
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise OAuthError(
            f"Token endpoint response from {provider.token_endpoint!r} is "
            "missing a non-empty 'access_token'."
        )
    token_type = str(payload.get("token_type") or "Bearer")
    access_handle = _store_access_token(
        vault, provider, access_token, domain=domain, session_id=session_id, token_type=token_type
    )
    del access_token

    refresh_handle: Optional[SecretHandle] = None
    refresh_token_value = payload.get("refresh_token")
    if isinstance(refresh_token_value, str) and refresh_token_value:
        refresh_handle = _store_refresh_token(
            vault, provider, refresh_token_value, domain=domain, session_id=session_id
        )
    del refresh_token_value

    expires_in = payload.get("expires_in")
    return OAuthTokenHandles(
        access_token_handle=access_handle,
        refresh_token_handle=refresh_handle,
        token_type=token_type,
        expires_in=int(expires_in) if isinstance(expires_in, (int, float)) else None,
        scope=str(payload["scope"]) if payload.get("scope") else None,
    )


# ---------------------------------------------------------------------------
# Token exchange (RFC 6749 S4.1.3 + RFC 7636 S4.5)
# ---------------------------------------------------------------------------


async def exchange_code_for_token(
    provider: OAuthProvider,
    vault: SecurityVault,
    *,
    code: str,
    code_verifier: str,
    client_id: str,
    redirect_uri: str,
    client_secret_handle: Optional[SecretHandle] = None,
    domain: Optional[str] = None,
    session_id: str = "default",
    http_client: Optional[httpx.AsyncClient] = None,
    timeout: float = 10.0,
) -> OAuthTokenHandles:
    """Exchange an authorization *code* for tokens, stored in *vault*.

    Posts ``grant_type=authorization_code`` to ``provider.token_endpoint``
    per RFC 6749 S4.1.3, including the PKCE ``code_verifier`` per RFC 7636
    S4.5 (never ``code_challenge`` again -- that was only for the
    authorization-URL leg).

    If *client_secret_handle* is supplied (confidential client), the secret
    is resolved from the vault, included in the POST body for this single
    request, and discarded immediately after -- it is never logged, and
    never appears in the returned :class:`OAuthTokenHandles`.

    Returns:
        An :class:`OAuthTokenHandles` referencing the issued tokens by
        opaque vault handle. The plaintext access/refresh token values never
        appear in the return value, in this module's logs, or in any
        exception it raises.

    Raises:
        OAuthError: If the HTTP request fails, the response is not JSON, or
            the response is missing ``access_token``.
    """
    data: Dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    if client_secret_handle is not None:
        data["client_secret"] = vault.resolve_handle(client_secret_handle)

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout)
    try:
        try:
            response = await client.post(provider.token_endpoint, data=data)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            raise OAuthError(
                f"Token exchange request to {provider.token_endpoint!r} failed."
            ) from exc
        except ValueError as exc:
            raise OAuthError(
                f"Token exchange response from {provider.token_endpoint!r} "
                "was not valid JSON."
            ) from exc
    finally:
        data.clear()
        if owns_client:
            await client.aclose()

    if not isinstance(payload, dict):
        raise OAuthError(
            f"Token exchange response from {provider.token_endpoint!r} was "
            "not a JSON object."
        )
    return _store_token_response(vault, provider, payload, domain=domain, session_id=session_id)


# ---------------------------------------------------------------------------
# Refresh (RFC 6749 S6)
# ---------------------------------------------------------------------------


async def refresh_token(
    provider: OAuthProvider,
    vault: SecurityVault,
    refresh_token_handle: SecretHandle,
    *,
    client_id: str,
    client_secret_handle: Optional[SecretHandle] = None,
    domain: Optional[str] = None,
    session_id: str = "default",
    http_client: Optional[httpx.AsyncClient] = None,
    timeout: float = 10.0,
) -> OAuthTokenHandles:
    """Refresh an access token using *refresh_token_handle*, per RFC 6749 S6.

    The refresh token is resolved from the vault only for the instant it
    takes to build the POST body, and is discarded immediately after --
    same handle-in, handle-out contract as :func:`exchange_code_for_token`.
    If the provider does not rotate the refresh token (no ``refresh_token``
    in the response), the *existing* handle is carried forward unchanged
    rather than silently dropped.

    Raises:
        OAuthError: If the HTTP request fails, the response is not JSON, or
            the response is missing ``access_token``.
    """
    refresh_value = vault.resolve_handle(refresh_token_handle)
    data: Dict[str, str] = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_value,
        "client_id": client_id,
    }
    del refresh_value
    if client_secret_handle is not None:
        data["client_secret"] = vault.resolve_handle(client_secret_handle)

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout)
    try:
        try:
            response = await client.post(provider.token_endpoint, data=data)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            raise OAuthError(
                f"Refresh request to {provider.token_endpoint!r} failed."
            ) from exc
        except ValueError as exc:
            raise OAuthError(
                f"Refresh response from {provider.token_endpoint!r} was not "
                "valid JSON."
            ) from exc
    finally:
        data.clear()
        if owns_client:
            await client.aclose()

    if not isinstance(payload, dict):
        raise OAuthError(
            f"Refresh response from {provider.token_endpoint!r} was not a "
            "JSON object."
        )
    handles = _store_token_response(vault, provider, payload, domain=domain, session_id=session_id)
    if handles.refresh_token_handle is None:
        # Provider didn't rotate the refresh token -- keep using the one we
        # were given rather than losing the ability to refresh again later.
        handles = OAuthTokenHandles(
            access_token_handle=handles.access_token_handle,
            refresh_token_handle=refresh_token_handle,
            token_type=handles.token_type,
            expires_in=handles.expires_in,
            scope=handles.scope,
        )
    return handles


# ---------------------------------------------------------------------------
# Dynamic Client Registration (RFC 7591)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClientRegistration:
    """Result of a successful Dynamic Client Registration.

    ``client_id`` is a public identifier (safe to log/store as plaintext);
    ``client_secret_handle`` is an opaque vault handle -- present only when
    the authorization server registered a confidential client and returned
    a ``client_secret``, ``None`` for a public client.
    """

    client_id: str
    client_secret_handle: Optional[SecretHandle] = None
    client_id_issued_at: Optional[int] = None
    client_secret_expires_at: Optional[int] = None


async def register_client(
    provider: OAuthProvider,
    vault: SecurityVault,
    *,
    redirect_uris: Sequence[str],
    client_name: Optional[str] = None,
    grant_types: Sequence[str] = ("authorization_code", "refresh_token"),
    response_types: Sequence[str] = ("code",),
    token_endpoint_auth_method: str = "client_secret_post",
    domain: Optional[str] = None,
    session_id: str = "default",
    http_client: Optional[httpx.AsyncClient] = None,
    timeout: float = 10.0,
) -> ClientRegistration:
    """Register a new OAuth client via *provider*'s DCR endpoint (RFC 7591).

    If the server issues a ``client_secret``, it is stored in the vault
    immediately and only its opaque handle is returned -- it never appears
    in the returned :class:`ClientRegistration`, this module's logs, or any
    exception raised here.

    Raises:
        OAuthError: If *provider* has no ``registration_endpoint``, the HTTP
            request fails, the response is not JSON, or the response is
            missing ``client_id``.
    """
    if not provider.registration_endpoint:
        raise OAuthError(
            f"Provider {provider.issuer!r} does not advertise a "
            "'registration_endpoint' -- Dynamic Client Registration is not "
            "supported for this provider."
        )

    body: Dict[str, Any] = {
        "redirect_uris": list(redirect_uris),
        "grant_types": list(grant_types),
        "response_types": list(response_types),
        "token_endpoint_auth_method": token_endpoint_auth_method,
    }
    if client_name:
        body["client_name"] = client_name

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout)
    try:
        try:
            response = await client.post(provider.registration_endpoint, json=body)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            raise OAuthError(
                f"Registration request to {provider.registration_endpoint!r} "
                "failed."
            ) from exc
        except ValueError as exc:
            raise OAuthError(
                f"Registration response from "
                f"{provider.registration_endpoint!r} was not valid JSON."
            ) from exc
    finally:
        if owns_client:
            await client.aclose()

    if not isinstance(payload, dict):
        raise OAuthError(
            f"Registration response from {provider.registration_endpoint!r} "
            "was not a JSON object."
        )
    client_id = payload.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        raise OAuthError(
            f"Registration response from {provider.registration_endpoint!r} "
            "is missing a non-empty 'client_id'."
        )

    client_secret_handle: Optional[SecretHandle] = None
    client_secret_value = payload.get("client_secret")
    if isinstance(client_secret_value, str) and client_secret_value:
        key_name = f"__oauth_client_secret__:{provider.issuer}:{client_id}"
        try:
            vault.set_secret(key_name, client_secret_value, domain=domain, session=session_id)
        finally:
            del client_secret_value
        client_secret_handle = vault.secret_handle(
            key_name, domain=domain, field_role="client_secret", session=session_id
        )
    # Ensure the payload we return metadata from never carries the secret
    # forward by accident, even transiently.
    payload.pop("client_secret", None)

    issued_at = payload.get("client_id_issued_at")
    secret_expires_at = payload.get("client_secret_expires_at")
    return ClientRegistration(
        client_id=client_id,
        client_secret_handle=client_secret_handle,
        client_id_issued_at=int(issued_at) if isinstance(issued_at, (int, float)) else None,
        client_secret_expires_at=(
            int(secret_expires_at) if isinstance(secret_expires_at, (int, float)) else None
        ),
    )


__all__ = [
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
]
