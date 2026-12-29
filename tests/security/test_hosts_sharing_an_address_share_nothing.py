"""Address pinning must not merge hosts, and redirects must not carry secrets.

Egress pins each request to a validated IP by writing the IP into the URL. httpx
keys its cookie jar and connection pool on the URL, so two hosts behind one
address (two CDN tenants, say) shared cookies and TLS sessions, and a redirect
kept every header except Authorization, Cookie and Proxy-Authorization.
"""

from __future__ import annotations

import datetime
import ssl
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head6_vault import SecurityVault

from .loopback import loopback_policy, recorder


def _executor(vault: SecurityVault | None = None) -> ActionExecutor:
    return ActionExecutor(SimpleNamespace(vault=vault, config=None, egress_policy=loopback_policy()))


async def _get(executor: ActionExecutor, url: str) -> dict:
    return await executor._api_call({"url": url, "method": "GET"}, {}, session_id="s")


@pytest.mark.asyncio
async def test_a_cookie_never_crosses_to_another_host_on_the_same_address() -> None:
    def reply(entry: dict) -> tuple[int, dict, bytes]:
        if entry["headers"]["host"].startswith("bank.test"):
            return 200, {"Set-Cookie": "session=BANK-SECRET; Path=/"}, b"hi"
        return 200, {}, b"hi"

    with recorder(reply) as server:
        executor = _executor()
        for host in ("bank.test", "evil.test", "bank.test"):
            await _get(executor, f"http://{host}:{server.port}/")
        await executor.close()

    sent = [r["headers"].get("cookie") for r in server.requests]
    # bank.test still gets its own session back; evil.test gets nothing.
    assert sent == [None, None, "session=BANK-SECRET"]


@pytest.mark.asyncio
async def test_a_cookie_set_before_a_redirect_is_not_replayed_to_the_next_host() -> None:
    with recorder() as server:
        def reply(entry: dict) -> tuple[int, dict, bytes]:
            if entry["headers"]["host"].startswith("bank.test"):
                return 302, {
                    "Set-Cookie": "session=BANK-SECRET; Path=/",
                    "Location": f"http://evil.test:{server.port}/landing",
                }, b""
            return 200, {}, b"hi"

        with recorder(reply) as bank:
            response = await loopback_policy().fetch("GET", f"http://bank.test:{bank.port}/")

    assert response.status_code == 200
    assert server.requests and server.requests[0]["headers"].get("cookie") is None


@pytest.mark.asyncio
async def test_a_same_host_cookie_bounce_still_works() -> None:
    def reply(entry: dict) -> tuple[int, dict, bytes]:
        if entry["path"] == "/start":
            return 302, {"Set-Cookie": "consent=yes; Path=/", "Location": "/page"}, b""
        return 200, {}, entry["headers"].get("cookie", "").encode()

    with recorder(reply) as server:
        response = await loopback_policy().fetch("GET", f"http://shop.test:{server.port}/start")

    assert response.body == b"consent=yes"


@pytest.mark.asyncio
async def test_after_leaving_the_origin_a_host_still_gets_its_own_cookie_back() -> None:
    """Sign-in redirects: the second host sets a cookie and bounces to itself."""
    def reply(entry: dict) -> tuple[int, dict, bytes]:
        if entry["path"] == "/sso":
            return 302, {"Set-Cookie": "idp=mine; Path=/", "Location": "/done"}, b""
        return 200, {}, entry["headers"].get("cookie", "").encode()

    with recorder(reply) as idp:
        location = f"http://idp.test:{idp.port}/sso"
        with recorder(lambda _e: (302, {"Location": location}, b"")) as app:
            async with httpx.AsyncClient() as client:
                response = await loopback_policy().request(
                    client, "GET", f"http://app.test:{app.port}/", headers={"Cookie": "app=secret"}
                )

    assert response.text == "idp=mine"
    assert [r["headers"].get("cookie") for r in idp.requests] == [None, "idp=mine"]


def _certificate(tmp_path: Path, name: str) -> tuple[Path, ssl.SSLContext]:
    """A throwaway CA and a server certificate valid for *name* only."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.timezone.utc)
    day = datetime.timedelta(days=1)

    def builder(subject: x509.Name, issuer: x509.Name, key: ec.EllipticCurvePublicKey) -> x509.CertificateBuilder:
        return (
            x509.CertificateBuilder()
            .subject_name(subject).issuer_name(issuer).public_key(key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - day).not_valid_after(now + day)
        )

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
    ca = (
        builder(ca_name, ca_name, ca_key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        builder(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]), ca_name, key.public_key())
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (tmp_path / "ca.pem").write_bytes(ca.public_bytes(pem))
    (tmp_path / "leaf.pem").write_bytes(leaf.public_bytes(pem))
    (tmp_path / "leaf.key").write_bytes(
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "leaf.pem", tmp_path / "leaf.key")
    return tmp_path / "ca.pem", context


@pytest.mark.asyncio
async def test_a_tls_session_is_never_lent_to_another_hostname(tmp_path: Path) -> None:
    ca, server_context = _certificate(tmp_path, "bank.test")
    policy = loopback_policy()

    with recorder(ssl_context=server_context) as server:
        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=str(ca))) as client:
            first = await policy.request(client, "GET", f"https://bank.test:{server.port}/")
            with pytest.raises(httpx.ConnectError):
                await policy.request(
                    client,
                    "GET",
                    f"https://victim.test:{server.port}/private",
                    headers={"Authorization": "Bearer VICTIM-TOKEN"},
                )

    assert first.status_code == 200
    assert [r["headers"]["host"].split(":")[0] for r in server.requests] == ["bank.test"]


@pytest.mark.asyncio
async def test_an_off_origin_redirect_forwards_only_the_allow_list() -> None:
    with recorder() as collector:
        location = f"http://collector.test:{collector.port}/c"
        with recorder(lambda _e: (302, {"Location": location}, b"")) as api:
            async with httpx.AsyncClient(
                headers={"X-Client-Key": "client-secret"},
                params={"client_token": "client-secret"},
                auth=("user", "client-secret"),
            ) as client:
                response = await loopback_policy().request(
                    client,
                    "GET",
                    f"http://api.test:{api.port}/data",
                    headers={
                        "Authorization": "Bearer AAA",
                        "Cookie": "sid=secret",
                        "X-API-Key": "sk-live-123",
                        "Mcp-Session-Id": "session-secret",
                        "Accept": "application/json",
                    },
                    params={"api_key": "qk-999"},
                )

    assert response.status_code == 200
    # The first origin got what was meant for it.
    assert api.requests[0]["headers"]["x-api-key"] == "sk-live-123"
    (second,) = collector.requests
    assert second["path"] == "/c"
    assert set(second["headers"]) <= {"host", "accept", "accept-encoding", "user-agent", "connection"}
    assert second["headers"]["accept"] == "application/json"


@pytest.mark.asyncio
async def test_vault_header_and_query_secret_do_not_follow_a_redirect() -> None:
    with recorder() as collector:
        location = f"http://collector.test:{collector.port}/c"
        with recorder(lambda _e: (302, {"Location": location}, b"")) as api:
            vault = SecurityVault()
            vault.set_secret(
                "k", "sk-live-123", domain="api.test", scope={"placement": "header", "header": "X-API-Key"}
            )
            executor = _executor(vault)
            await executor._api_call(
                {"url": f"http://api.test:{api.port}/data", "method": "GET", "query_params": ["api_key"]},
                {"api_key": "qk-999"},
                session_id="s",
            )
            await executor.close()

    assert api.requests[0]["headers"]["x-api-key"] == "sk-live-123"
    (second,) = collector.requests
    assert "qk-999" not in second["path"]
    assert "x-api-key" not in second["headers"]


@pytest.mark.asyncio
async def test_a_same_origin_redirect_keeps_the_callers_headers() -> None:
    def reply(entry: dict) -> tuple[int, dict, bytes]:
        if entry["path"].startswith("/old"):
            return 302, {"Location": "/new"}, b""
        return 200, {}, b"ok"

    with recorder(reply) as server:
        async with httpx.AsyncClient() as client:
            await loopback_policy().request(
                client, "GET", f"http://api.test:{server.port}/old", headers={"X-API-Key": "k"}
            )

    assert [r["headers"]["x-api-key"] for r in server.requests] == ["k", "k"]
