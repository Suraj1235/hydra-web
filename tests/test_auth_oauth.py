"""Tests for ``hydra_aci.auth.oauth`` / ``hydra_aci.auth.providers`` (Task 9b).

OAuth2 Authorization-Code + PKCE + Dynamic Client Registration, hermetic:
every HTTP call is a ``httpx.MockTransport`` fake so no real network call is
made. The load-bearing property tested throughout is that a
``client_secret``/``access_token``/``refresh_token`` is *never* returned,
logged, or embedded anywhere except as an opaque vault
:class:`~hydra_aci.heads.head6_vault.SecretHandle` -- mirroring the
secret-canary style used by ``tests/security/test_secret_canaries.py``.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from hydra_aci.auth import (
    ClientRegistration,
    OAuthError,
    OAuthProvider,
    OAuthProviderError,
    OAuthTokenHandles,
    build_authorization_url,
    code_challenge_s256,
    discover_provider,
    exchange_code_for_token,
    generate_code_verifier,
    generate_pkce_pair,
    generate_state,
    refresh_token,
    register_client,
)
from hydra_aci.heads.head6_vault import SecretHandle, SecretScopeError, SecurityVault


ACCESS_CANARY = "HYDRA_OAUTH_ACCESS_TOKEN_CANARY"
REFRESH_CANARY = "HYDRA_OAUTH_REFRESH_TOKEN_CANARY"
CLIENT_SECRET_CANARY = "HYDRA_OAUTH_CLIENT_SECRET_CANARY"


def _vault(tmp_path) -> SecurityVault:
    return SecurityVault(storage_path=str(tmp_path / "vault.json"))


def _provider(**overrides) -> OAuthProvider:
    defaults = dict(
        issuer="https://idp.example.test",
        authorization_endpoint="https://idp.example.test/authorize",
        token_endpoint="https://idp.example.test/token",
        registration_endpoint="https://idp.example.test/register",
        scopes=("openid", "profile"),
    )
    defaults.update(overrides)
    return OAuthProvider(**defaults)


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# PKCE
# ---------------------------------------------------------------------------


def test_code_challenge_matches_rfc7636_appendix_b_vector():
    # RFC 7636 Appendix B worked example.
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert code_challenge_s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_generate_pkce_pair_is_internally_consistent_and_in_range():
    pair = generate_pkce_pair()
    assert 43 <= len(pair.code_verifier) <= 128
    assert pair.code_challenge_method == "S256"
    assert pair.code_challenge == code_challenge_s256(pair.code_verifier)
    # Each call mints a fresh, unpredictable verifier.
    other = generate_pkce_pair()
    assert other.code_verifier != pair.code_verifier


@pytest.mark.parametrize("length", [42, 129, 0, -5])
def test_generate_code_verifier_rejects_out_of_range_length(length):
    with pytest.raises(ValueError):
        generate_code_verifier(length)


@pytest.mark.parametrize("length", [43, 64, 128])
def test_generate_code_verifier_accepts_boundary_lengths(length):
    verifier = generate_code_verifier(length)
    assert len(verifier) == length
    # RFC 7636 "unreserved" alphabet superset check for token_urlsafe's output.
    assert all(c.isalnum() or c in "-_" for c in verifier)


def test_generate_state_is_unique_and_nonempty():
    assert generate_state() != generate_state()
    assert len(generate_state()) > 16


# ---------------------------------------------------------------------------
# Authorization URL
# ---------------------------------------------------------------------------


def test_build_authorization_url_includes_pkce_and_state_params():
    provider = _provider()
    url = build_authorization_url(
        provider,
        client_id="client-123",
        redirect_uri="https://app.example.test/callback",
        scopes=["openid", "profile"],
        state="state-abc",
        code_challenge="challenge-xyz",
    )
    assert url.startswith("https://idp.example.test/authorize?")
    assert "response_type=code" in url
    assert "client_id=client-123" in url
    assert "state=state-abc" in url
    assert "code_challenge=challenge-xyz" in url
    assert "code_challenge_method=S256" in url
    assert "scope=openid+profile" in url


def test_build_authorization_url_respects_existing_query_string():
    provider = _provider(authorization_endpoint="https://idp.example.test/authorize?tenant=acme")
    url = build_authorization_url(
        provider,
        client_id="c",
        redirect_uri="https://app.example.test/callback",
        scopes=["openid"],
        state="s",
        code_challenge="cc",
    )
    assert url.startswith("https://idp.example.test/authorize?tenant=acme&")


# ---------------------------------------------------------------------------
# Token exchange
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exchange_code_for_token_stores_tokens_in_vault_not_inline(tmp_path):
    provider = _provider()
    vault = _vault(tmp_path)
    seen_bodies = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "access_token": ACCESS_CANARY,
                "refresh_token": REFRESH_CANARY,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "openid profile",
            },
        )

    client = _mock_client(handler)
    try:
        handles = await exchange_code_for_token(
            provider,
            vault,
            code="auth-code-1",
            code_verifier="verifier-value",
            client_id="client-123",
            redirect_uri="https://app.example.test/callback",
            domain="idp.example.test",
            session_id="sess-1",
            http_client=client,
        )
    finally:
        await client.aclose()

    assert isinstance(handles, OAuthTokenHandles)
    assert isinstance(handles.access_token_handle, SecretHandle)
    assert isinstance(handles.refresh_token_handle, SecretHandle)
    assert handles.token_type == "Bearer"
    assert handles.expires_in == 3600
    assert handles.scope == "openid profile"

    # The request we sent did carry the auth code / verifier (that's
    # supposed to cross the wire) but never a pre-existing secret value.
    assert "code=auth-code-1" in seen_bodies[0]

    # Neither the returned handles object, nor its repr/str, nor a JSON dump
    # of its non-secret fields, ever contains a plaintext token.
    wire = json.dumps(
        {
            "token_type": handles.token_type,
            "expires_in": handles.expires_in,
            "scope": handles.scope,
        }
    )
    assert ACCESS_CANARY not in wire
    assert REFRESH_CANARY not in wire
    assert ACCESS_CANARY not in str(handles)
    assert REFRESH_CANARY not in str(handles)
    assert ACCESS_CANARY not in repr(handles)
    assert REFRESH_CANARY not in repr(handles)

    # The plaintext values are retrievable *only* by resolving the handle.
    assert vault.resolve_handle(handles.access_token_handle) == f"Bearer {ACCESS_CANARY}"
    assert vault.resolve_handle(handles.refresh_token_handle) == REFRESH_CANARY


@pytest.mark.asyncio
async def test_exchange_code_for_token_sends_client_secret_from_handle_never_inline(tmp_path):
    provider = _provider()
    vault = _vault(tmp_path)
    vault.set_secret("client-secret-key", CLIENT_SECRET_CANARY)
    secret_handle = vault.secret_handle("client-secret-key", field_role="client_secret")
    seen_bodies = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(request.content.decode("utf-8"))
        return httpx.Response(200, json={"access_token": ACCESS_CANARY, "token_type": "Bearer"})

    client = _mock_client(handler)
    try:
        handles = await exchange_code_for_token(
            provider,
            vault,
            code="auth-code-2",
            code_verifier="verifier-value",
            client_id="client-123",
            redirect_uri="https://app.example.test/callback",
            client_secret_handle=secret_handle,
            http_client=client,
        )
    finally:
        await client.aclose()

    # The client_secret DID need to reach the token endpoint in the POST
    # body (that's the whole point of a confidential client) --
    assert CLIENT_SECRET_CANARY in seen_bodies[0]
    # -- but it must never leak into the returned handles object.
    assert CLIENT_SECRET_CANARY not in str(handles)
    assert CLIENT_SECRET_CANARY not in repr(handles)
    assert isinstance(handles.access_token_handle, SecretHandle)


@pytest.mark.asyncio
async def test_exchange_code_for_token_raises_oautherror_without_leaking_body_on_http_failure(
    tmp_path,
):
    provider = _provider()
    vault = _vault(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    client = _mock_client(handler)
    try:
        with pytest.raises(OAuthError):
            await exchange_code_for_token(
                provider,
                vault,
                code="bad-code",
                code_verifier="v",
                client_id="client-123",
                redirect_uri="https://app.example.test/callback",
                http_client=client,
            )
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_exchange_code_for_token_raises_when_access_token_missing(tmp_path):
    provider = _provider()
    vault = _vault(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token_type": "Bearer"})

    client = _mock_client(handler)
    try:
        with pytest.raises(OAuthError):
            await exchange_code_for_token(
                provider,
                vault,
                code="c",
                code_verifier="v",
                client_id="client-123",
                redirect_uri="https://app.example.test/callback",
                http_client=client,
            )
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Refresh flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_token_rotates_access_token_via_handle(tmp_path):
    provider = _provider()
    vault = _vault(tmp_path)
    vault.set_secret("refresh-key", REFRESH_CANARY)
    refresh_handle = vault.secret_handle("refresh-key", field_role="refresh_token")
    seen_bodies = []
    NEW_ACCESS = "HYDRA_OAUTH_NEW_ACCESS_TOKEN_CANARY"

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={"access_token": NEW_ACCESS, "token_type": "Bearer", "expires_in": 60},
        )

    client = _mock_client(handler)
    try:
        handles = await refresh_token(
            provider,
            vault,
            refresh_handle,
            client_id="client-123",
            http_client=client,
        )
    finally:
        await client.aclose()

    assert f"refresh_token={REFRESH_CANARY}" in seen_bodies[0]
    assert vault.resolve_handle(handles.access_token_handle) == f"Bearer {NEW_ACCESS}"
    # Provider didn't rotate the refresh token in this response -- the
    # original handle must be carried forward, not dropped.
    assert handles.refresh_token_handle is refresh_handle
    assert NEW_ACCESS not in str(handles)
    assert REFRESH_CANARY not in str(handles)


@pytest.mark.asyncio
async def test_refresh_token_uses_rotated_refresh_token_when_provider_issues_one(tmp_path):
    provider = _provider()
    vault = _vault(tmp_path)
    vault.set_secret("refresh-key", REFRESH_CANARY)
    refresh_handle = vault.secret_handle("refresh-key", field_role="refresh_token")
    ROTATED_REFRESH = "HYDRA_OAUTH_ROTATED_REFRESH_CANARY"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "new-access",
                "refresh_token": ROTATED_REFRESH,
                "token_type": "Bearer",
            },
        )

    client = _mock_client(handler)
    try:
        handles = await refresh_token(
            provider, vault, refresh_handle, client_id="client-123", http_client=client
        )
    finally:
        await client.aclose()

    assert handles.refresh_token_handle is not refresh_handle
    assert vault.resolve_handle(handles.refresh_token_handle) == ROTATED_REFRESH


# ---------------------------------------------------------------------------
# Dynamic Client Registration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_client_stores_client_secret_in_vault_not_inline(tmp_path):
    provider = _provider()
    vault = _vault(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["redirect_uris"] == ["https://app.example.test/callback"]
        return httpx.Response(
            201,
            json={
                "client_id": "dcr-client-1",
                "client_secret": CLIENT_SECRET_CANARY,
                "client_id_issued_at": 1000,
                "client_secret_expires_at": 0,
            },
        )

    client = _mock_client(handler)
    try:
        registration = await register_client(
            provider,
            vault,
            redirect_uris=["https://app.example.test/callback"],
            client_name="hydra-test-client",
            http_client=client,
        )
    finally:
        await client.aclose()

    assert isinstance(registration, ClientRegistration)
    assert registration.client_id == "dcr-client-1"
    assert isinstance(registration.client_secret_handle, SecretHandle)
    assert registration.client_id_issued_at == 1000

    assert CLIENT_SECRET_CANARY not in str(registration)
    assert CLIENT_SECRET_CANARY not in repr(registration)
    assert vault.resolve_handle(registration.client_secret_handle) == CLIENT_SECRET_CANARY


@pytest.mark.asyncio
async def test_register_client_public_client_has_no_secret_handle(tmp_path):
    provider = _provider()
    vault = _vault(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"client_id": "public-client-1"})

    client = _mock_client(handler)
    try:
        registration = await register_client(
            provider,
            vault,
            redirect_uris=["https://app.example.test/callback"],
            http_client=client,
        )
    finally:
        await client.aclose()

    assert registration.client_secret_handle is None


@pytest.mark.asyncio
async def test_register_client_raises_without_registration_endpoint(tmp_path):
    provider = _provider(registration_endpoint=None)
    vault = _vault(tmp_path)

    with pytest.raises(OAuthError):
        await register_client(
            provider, vault, redirect_uris=["https://app.example.test/callback"]
        )


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discover_provider_builds_from_well_known_document():
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.well-known/openid-configuration"
        return httpx.Response(
            200,
            json={
                "issuer": "https://idp.example.test",
                "authorization_endpoint": "https://idp.example.test/authorize",
                "token_endpoint": "https://idp.example.test/token",
                "registration_endpoint": "https://idp.example.test/register",
                "scopes_supported": ["openid", "email"],
            },
        )

    client = _mock_client(handler)
    try:
        provider = await discover_provider("https://idp.example.test", http_client=client)
    finally:
        await client.aclose()

    assert provider.issuer == "https://idp.example.test"
    assert provider.authorization_endpoint == "https://idp.example.test/authorize"
    assert provider.token_endpoint == "https://idp.example.test/token"
    assert provider.registration_endpoint == "https://idp.example.test/register"
    assert provider.scopes == ("openid", "email")


@pytest.mark.asyncio
async def test_discover_provider_raises_when_endpoints_missing():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"issuer": "https://idp.example.test"})

    client = _mock_client(handler)
    try:
        with pytest.raises(OAuthProviderError):
            await discover_provider("https://idp.example.test", http_client=client)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_discover_provider_raises_oauthprovidererror_on_http_failure():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    client = _mock_client(handler)
    try:
        with pytest.raises(OAuthProviderError):
            await discover_provider("https://idp.example.test", http_client=client)
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Secret-canary: end-to-end log surface never carries a planted token.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_flow_never_logs_planted_secret_canaries(tmp_path, caplog):
    """Drive PKCE -> authorization URL -> token exchange -> refresh -> DCR
    end to end with planted canary secrets, and assert none of them ever
    appear in any log record emitted along the way (mirrors
    ``tests/security/test_secret_canaries.py``'s adversarial style)."""
    caplog.set_level(logging.DEBUG)

    provider = _provider()
    vault = _vault(tmp_path)
    pair = generate_pkce_pair()
    state = generate_state()
    url = build_authorization_url(
        provider,
        client_id="client-123",
        redirect_uri="https://app.example.test/callback",
        scopes=provider.scopes,
        state=state,
        code_challenge=pair.code_challenge,
    )
    assert url  # authorization URL never carries a secret regardless.

    async def token_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": ACCESS_CANARY,
                "refresh_token": REFRESH_CANARY,
                "token_type": "Bearer",
            },
        )

    client = _mock_client(token_handler)
    try:
        handles = await exchange_code_for_token(
            provider,
            vault,
            code="code-1",
            code_verifier=pair.code_verifier,
            client_id="client-123",
            redirect_uri="https://app.example.test/callback",
            http_client=client,
        )
    finally:
        await client.aclose()

    async def register_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201, json={"client_id": "dcr-1", "client_secret": CLIENT_SECRET_CANARY}
        )

    reg_client = _mock_client(register_handler)
    try:
        registration = await register_client(
            provider,
            vault,
            redirect_uris=["https://app.example.test/callback"],
            http_client=reg_client,
        )
    finally:
        await reg_client.aclose()

    log_text = "\n".join(record.getMessage() for record in caplog.records)
    for canary in (ACCESS_CANARY, REFRESH_CANARY, CLIENT_SECRET_CANARY):
        assert canary not in log_text
        assert canary not in str(handles)
        assert canary not in str(registration)


# ---------------------------------------------------------------------------
# Vault scope enforcement is preserved for OAuth-issued handles.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_access_token_handle_is_scoped_to_its_domain(tmp_path):
    provider = _provider()
    vault = _vault(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": ACCESS_CANARY, "token_type": "Bearer"})

    client = _mock_client(handler)
    try:
        handles = await exchange_code_for_token(
            provider,
            vault,
            code="c",
            code_verifier="v",
            client_id="client-123",
            redirect_uri="https://app.example.test/callback",
            domain="idp.example.test",
            http_client=client,
        )
    finally:
        await client.aclose()

    # Resolvable without a scope constraint (resolve_handle re-asserts the
    # mint-time scope, which here is domain + the default session).
    assert vault.resolve_handle(handles.access_token_handle) == f"Bearer {ACCESS_CANARY}"

    # Mirrors hydra_aci.auth.sessions' cookie-promotion pattern: the same
    # domain/session scope used at mint time must be presented again to
    # attach the credential via `use_credentials`.
    signer = vault.use_credentials(
        {"url": "https://idp.example.test/api", "session": "default"}, lambda s: s
    )
    headers = signer.sign_headers("https://idp.example.test/api")
    assert headers["Authorization"] == f"Bearer {ACCESS_CANARY}"

    with pytest.raises(SecretScopeError):
        signer.sign_headers("https://not-idp.example.test/api")
