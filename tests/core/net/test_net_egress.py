"""The egress layer: addresses, pinning, redirects, limits, writes and identity."""

from __future__ import annotations

import base64
import gzip
import re
import tracemalloc
import zlib
from collections.abc import Callable
from typing import Any

import httpcore
import pytest
from net_support import LocalServer, Reply
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hydra_aci.core.net import AgentIdentity, AllowList, HttpEgress, parse_retry_after
from hydra_aci.core.ports import EgressError, EgressRefused, ExpectedRequest, FetchRequest, Purpose
from hydra_aci.core.safety import CommitGate, GuardedRequest, TaintLedger, Vault
from hydra_aci.core.schema import IdentityMode
from hydra_aci.core.testing import FakeClock

pytestmark = pytest.mark.asyncio

FAST = {IdentityMode.AGENT: 0.0, IdentityMode.PERSON_SESSION: 0.0}


def _egress(*servers: LocalServer, **options: Any) -> HttpEgress:
    options.setdefault("allow", AllowList.of(*(f"{s.host}:{s.port}" for s in servers)))
    options.setdefault("min_interval_s", FAST)
    return HttpEgress(**options)


# --- addresses (SAF-13, SAF-14) ------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost/", "http://[::1]/", "http://10.0.0.1/", "http://169.254.169.254/latest/",
    "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::7f00:1]/", "http://[2002:7f00:1::]/", "http://2130706433/",
    "http://0x7f.1/", "http://metadata.google.internal/", "http://168.63.129.16/", "ftp://example.com/",
    "http://user:pw@example.com/", "file:///etc/passwd", "http://example.com\\@127.0.0.1/",
])
async def test_private_metadata_and_malformed_targets_are_refused(url: str) -> None:
    """SAF-13: http/https only, every address public, metadata refused."""

    async with HttpEgress() as egress:
        with pytest.raises(EgressRefused):
            await egress.fetch(FetchRequest(url=url))


async def test_metadata_addresses_cannot_be_granted() -> None:
    """SAF-13: no allow-list entry opens an instance metadata service."""

    async with HttpEgress(allow=AllowList.of("169.254.0.0/16", "168.63.129.16", "169.254.169.254")) as egress:
        for url in ("http://169.254.169.254/", "http://168.63.129.16/", "http://[::ffff:169.254.169.254]/"):
            with pytest.raises(EgressRefused):
                await egress.fetch(FetchRequest(url=url))


async def test_environment_variables_grant_nothing(serve: Callable[..., LocalServer], monkeypatch: pytest.MonkeyPatch) -> None:
    """The private allow-list is explicit; the old env override has no effect."""

    server = serve({"/": Reply()})
    monkeypatch.setenv("HYDRA_EGRESS_ALLOW_HOSTS", "127.0.0.1")
    async with HttpEgress() as egress:
        with pytest.raises(EgressRefused):
            await egress.fetch(FetchRequest(url=server.url()))
    assert server.seen == []


async def test_an_allowed_endpoint_grants_that_port_only(serve: Callable[..., LocalServer]) -> None:
    granted, internal = serve({"/": Reply()}), serve({"/": Reply()})
    async with _egress(granted) as egress:
        assert (await egress.fetch(FetchRequest(url=granted.url()))).status == 200
        with pytest.raises(EgressRefused):
            await egress.fetch(FetchRequest(url=internal.url()))
    assert internal.seen == []


async def test_a_name_resolving_to_any_private_address_is_refused() -> None:
    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34", "10.0.0.5"]

    async with HttpEgress(resolver=resolver) as egress:
        with pytest.raises(EgressRefused, match="10.0.0.5"):
            await egress.fetch(FetchRequest(url="http://mixed.example/"))


async def test_the_connection_goes_to_the_checked_address_only() -> None:
    """SAF-14: one resolution per connection, so a rebinding answer is never used."""

    answers = [["93.184.216.34"], ["127.0.0.1"]]
    calls: list[str] = []

    async def resolver(host: str, port: int) -> list[str]:
        calls.append(host)
        return answers[min(len(calls) - 1, 1)]

    connected: list[str] = []

    class Recorder(httpcore.AnyIOBackend):
        async def connect_tcp(self, host: str, port: int, **kwargs: Any) -> Any:
            connected.append(host)
            raise httpcore.ConnectError("recorded")

    async with HttpEgress(resolver=resolver) as egress:
        transport = egress._transport(IdentityMode.AGENT)
        transport._pool._network_backend._inner = Recorder()  # type: ignore[attr-defined]
        with pytest.raises(EgressError):
            await egress.fetch(FetchRequest(url="http://rebind.example/"))
    assert calls == ["rebind.example"]
    assert connected == ["93.184.216.34"]


async def test_two_hosts_on_one_address_share_no_cookie_and_no_tls_session(
        serve: Callable[..., LocalServer], tls: Callable[..., Any]) -> None:
    """Report 05: the pinned-IP client leaked a cookie and skipped a certificate check."""

    server_context, client_context = tls("a.test")
    server = serve({"/": Reply(headers=[("Set-Cookie", "session=a-secret-cookie; Path=/")])}, ssl_context=server_context)

    async def resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    async with HttpEgress(resolver=resolver, allow=AllowList.of("a.test", "b.test"), ssl_context=client_context,
                          min_interval_s=FAST) as egress:
        first = await egress.fetch(FetchRequest(url=server.url(host="a.test", scheme="https")))
        assert first.status == 200
        assert "set-cookie" not in first.headers
        with pytest.raises(EgressError):
            await egress.fetch(FetchRequest(url=server.url(host="b.test", scheme="https")))
        await egress.fetch(FetchRequest(url=server.url(host="a.test", scheme="https")))
    assert [s.headers["host"].split(":")[0] for s in server.seen] == ["a.test", "a.test"]
    assert all("cookie" not in s.headers for s in server.seen)  # cookies never outlive a redirect chain


# --- redirects (SAF-15) ----------------------------------------------------------


async def test_a_cross_origin_redirect_carries_no_key_token_or_cookie(serve: Callable[..., LocalServer]) -> None:
    other = serve({"/landing": Reply()})
    first = serve({"/start": lambda seen: Reply(302, [("Location", other.url("/landing")),
                                                        ("Set-Cookie", "sid=abc; Path=/")], b"")})
    vault = Vault()
    token = vault.store("api", "tok-12345678", origin=first.url(), scheme="Bearer")
    async with _egress(first, other, vault=vault) as egress:
        response = await egress.fetch(FetchRequest(
            url=first.url("/start?api_key=k-999999999"), headers={"X-API-Key": "k-999999999", "Accept": "text/html"},
            credential=token, identity=IdentityMode.PERSON_SESSION))
    assert response.redirects == (other.url("/landing"),)
    assert first.seen[0].headers["authorization"] == "Bearer tok-12345678"
    landed = other.seen[0]
    assert not {"authorization", "x-api-key", "cookie"} & set(landed.headers)
    assert "api_key" not in landed.path
    assert landed.headers["accept"] == "text/html"


@pytest.mark.parametrize("location", ["http://127.0.0.9/internal", "file:///etc/passwd", "/account/delete",
                                      "/a/%2e%2e/b", "gopher://x/"])
async def test_a_redirect_cannot_reach_inside_or_change_state(serve: Callable[..., LocalServer], location: str) -> None:
    server = serve({"/go": Reply(302, [("Location", location)], b""), "/account/delete": Reply()})
    async with _egress(server) as egress:
        with pytest.raises(EgressRefused):
            await egress.fetch(FetchRequest(url=server.url("/go")))
    assert [s.path for s in server.seen] == ["/go"]


async def test_https_never_redirects_to_http(serve: Callable[..., LocalServer], tls: Callable[..., Any]) -> None:
    server_context, client_context = tls("127.0.0.1")
    plain = serve({"/": Reply()})
    secure = serve({"/go": Reply(301, [("Location", plain.url())], b"")}, ssl_context=server_context)
    async with _egress(plain, secure, ssl_context=client_context) as egress:
        with pytest.raises(EgressRefused, match="https to http"):
            await egress.fetch(FetchRequest(url=secure.url("/go", scheme="https")))
    assert plain.seen == []


async def test_an_approved_write_is_not_redirected_to_another_origin(serve: Callable[..., LocalServer]) -> None:
    other = serve({"/pay": Reply()})
    shop = serve({"/pay": Reply(307, [("Location", other.url("/pay"))], b"")})
    gate = CommitGate()
    gate.expect("intent_1", [ExpectedRequest("POST", shop.url("/pay"), {"$.total": 12})])
    async with _egress(shop, other, gate=gate) as egress:
        with pytest.raises(EgressRefused, match="another origin"):
            await egress.fetch(FetchRequest(url=shop.url("/pay"), method="POST", body=b'{"total": 12}',
                                            headers={"Content-Type": "application/json"},
                                            intent_id="intent_1", purpose=Purpose.WRITE))
    assert other.seen == []


async def test_redirects_stop_at_the_limit(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/loop": Reply(302, [("Location", "/loop")], b"")})
    async with _egress(server) as egress:
        with pytest.raises(EgressRefused, match="redirects"):
            await egress.fetch(FetchRequest(url=server.url("/loop"), max_redirects=3))
    assert len(server.seen) == 4


@pytest.mark.parametrize("path", ["/api/items/..", "/api/items/%2E%2E/all", "/api/items/.%2e", "/api/a%2F..%2Fb",
                                  "/api/%252e%252e/x"])
async def test_dot_segments_are_refused_before_send(serve: Callable[..., LocalServer], path: str) -> None:
    server = serve()
    async with _egress(server) as egress:
        with pytest.raises(EgressRefused, match="dot segments"):
            await egress.fetch(FetchRequest(url=server.url(path), method="DELETE"))
    assert server.seen == []


# --- limits (SAF-16, SAF-20) ------------------------------------------------------


async def test_the_byte_cap_truncates_and_says_so(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/big": Reply(body=b"x" * 5000)})
    async with _egress(server) as egress:
        response = await egress.fetch(FetchRequest(url=server.url("/big"), max_bytes=1000))
        whole = await egress.fetch(FetchRequest(url=server.url("/big"), max_bytes=5000))
    assert (len(response.body), response.truncated) == (1000, True)
    assert (len(whole.body), whole.truncated) == (5000, False)


async def test_a_compression_bomb_stays_under_the_cap(serve: Callable[..., LocalServer]) -> None:
    """Report 05: 204 kB of gzip allocated up to 149 MB under a 1 MB cap."""

    compressor = zlib.compressobj(9, zlib.DEFLATED, 31)
    block = b"\0" * (1 << 20)
    bomb = b"".join(compressor.compress(block) for _ in range(200)) + compressor.flush()
    server = serve({"/bomb": Reply(headers=[("Content-Encoding", "gzip")], body=bomb)})
    async with _egress(server) as egress:
        tracemalloc.start()
        try:
            response = await egress.fetch(FetchRequest(url=server.url("/bomb"), max_bytes=1 << 20))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert response.truncated and len(response.body) == 1 << 20
    assert peak < 16 * (1 << 20), peak


async def test_gzip_and_deflate_decode_and_other_encodings_are_refused(serve: Callable[..., LocalServer]) -> None:
    raw = zlib.compressobj(6, zlib.DEFLATED, -15)
    server = serve({
        "/gz": Reply(headers=[("Content-Encoding", "gzip")], body=gzip.compress(b"one") + gzip.compress(b" two")),
        "/zl": Reply(headers=[("Content-Encoding", "deflate")], body=zlib.compress(b"three")),
        "/raw": Reply(headers=[("Content-Encoding", "deflate")], body=raw.compress(b"four") + raw.flush()),
        "/br": Reply(headers=[("Content-Encoding", "br")], body=b"\x0b\x02\x80hi\x03"),
    })
    async with _egress(server) as egress:
        texts = [(await egress.fetch(FetchRequest(url=server.url(p)))).body for p in ("/gz", "/zl", "/raw")]
        with pytest.raises(EgressError, match="encoding"):
            await egress.fetch(FetchRequest(url=server.url("/br")))
    assert texts == [b"one two", b"three", b"four"]
    assert server.seen[0].headers["accept-encoding"] == "gzip, deflate"


async def test_a_trickling_host_hits_the_total_bound(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/slow": Reply(body=b"y" * 2000, trickle=0.1)})
    async with _egress(server) as egress:
        with pytest.raises(EgressError, match="exceeded"):
            await egress.fetch(FetchRequest(url=server.url("/slow"), timeout_s=0.5))


@pytest.mark.parametrize(("header", "expected"), [("120", 120), ("soon, maybe", 60), ("", 60)])
async def test_retry_after_is_honoured_in_full_and_garbage_does_not_crash(
        serve: Callable[..., LocalServer], header: str, expected: int) -> None:
    """Report 05: 120 s was retried after 10 s; garbage raised ValueError."""

    server = serve({"/": Reply(429, [("Retry-After", header)], b"slow down")})
    clock = FakeClock()
    async with _egress(server, clock=clock) as egress:
        first = await egress.fetch(FetchRequest(url=server.url()))
        clock.advance(expected - 1)
        second = await egress.fetch(FetchRequest(url=server.url()))
        clock.advance(2)
        third = await egress.fetch(FetchRequest(url=server.url()))
    assert (first.status, second.status, third.status) == (429, 429, 429)
    assert second.headers == {"retry-after": "1", "x-hydra-not-sent": "cooldown"}
    assert len(server.seen) == 2  # nothing was sent while the site asked for quiet


async def test_retry_after_accepts_http_dates() -> None:
    clock = FakeClock()
    when = clock.now().replace(microsecond=0)
    later = when.strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert parse_retry_after(later, when) == 0.0
    assert parse_retry_after("Thu, 01 Jan 2099 00:00:00 GMT", when) == 86_400.0
    assert parse_retry_after("-5", when) is None


async def test_one_request_a_second_per_host_for_the_agent(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/": Reply()})
    clock = FakeClock()
    start = clock.monotonic()
    async with HttpEgress(allow=AllowList.of("127.0.0.1"), clock=clock) as egress:
        for _ in range(3):
            await egress.fetch(FetchRequest(url=server.url()))
    assert clock.monotonic() - start >= 2.0


async def test_the_shared_rate_limiter_is_asked_and_penalised(serve: Callable[..., LocalServer]) -> None:
    calls: list[tuple[str, Any]] = []

    class Limiter:
        async def acquire(self, site: str, identity: IdentityMode, *, page_load: bool = False) -> float:
            calls.append(("acquire", site))
            return 0.0

        def penalize(self, site: str, identity: IdentityMode, retry_after_s: float | None = None) -> float:
            calls.append(("penalize", retry_after_s))
            return retry_after_s or 0

    server = serve({"/": Reply(503, [("Retry-After", "7")])})
    async with _egress(server, limiter=Limiter()) as egress:
        await egress.fetch(FetchRequest(url=server.url()))
    assert calls == [("acquire", f"127.0.0.1:{server.port}"), ("penalize", 7.0)]


# --- writes (SAF-37, BUILD decision 9) ------------------------------------------


@pytest.mark.parametrize(("method", "path", "headers", "body"), [
    ("POST", "/transfer", {}, b"amount=9000"),
    ("DELETE", "/items/1", {}, None),
    ("GET", "/account/delete", {}, None),
    ("GET", "/index.php?action=delete&id=4", {}, None),
    ("GET", "/data", {"PAYMENT-SIGNATURE": "eyJ4NDAyVmVyc2lvbiI6Mn0"}, None),
    ("POST", "/graphql", {"Content-Type": "application/json"}, b'{"query": "mutation { pay }"}'),
    ("POST", "/graphql", {"Content-Type": "application/json"}, b'{"query": "{a}", "Query": "mutation { pay }"}'),
    ("POST", "/api/search", {"Content-Type": "application/json"}, b'{"q": "x"}'),
])
async def test_nothing_state_changing_leaves_without_approval(
        serve: Callable[..., LocalServer], method: str, path: str, headers: dict[str, str], body: bytes | None) -> None:
    server = serve()
    async with _egress(server) as egress:
        with pytest.raises(EgressRefused):
            await egress.fetch(FetchRequest(url=server.url(path), method=method, headers=headers, body=body,
                                            intent_id="intent_forged", purpose=Purpose.WRITE))
    assert server.seen == []


async def test_a_graphql_query_is_a_read(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/graphql": Reply(body=b"{}")})
    async with _egress(server) as egress:
        response = await egress.fetch(FetchRequest(url=server.url("/graphql"), method="POST",
                                                   headers={"Content-Type": "application/json"},
                                                   body=b'{"query": "query Q { flights { price } }"}'))
    assert response.status == 200


async def test_an_approved_write_leaves_once_and_only_as_approved(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/transfer": Reply(body=b"done")})
    gate = CommitGate()
    gate.expect("intent_7", [GuardedRequest("POST", server.url("/transfer"), {"$.payee": "Ana", "$.amount": 40})])
    send = FetchRequest(url=server.url("/transfer"), method="POST", body=b"payee=Ana&amount=40.00",
                        headers={"Content-Type": "application/x-www-form-urlencoded"}, intent_id="intent_7",
                        purpose=Purpose.WRITE)
    async with _egress(server, gate=gate) as egress:
        with pytest.raises(EgressRefused, match="amount differs"):
            await egress.fetch(FetchRequest(**{**send.__dict__, "body": b"payee=Ana&amount=9000"}))
        with pytest.raises(EgressRefused, match="purpose=write"):
            await egress.fetch(FetchRequest(**{**send.__dict__, "purpose": Purpose.READ}))
        with pytest.raises(EgressRefused):
            await egress.fetch(FetchRequest(**{**send.__dict__, "intent_id": "intent_8"}))
        assert (await egress.fetch(send)).body == b"done"  # refusals used nothing up
        with pytest.raises(EgressRefused, match="already sent"):
            await egress.fetch(send)
    assert [s.body for s in server.seen] == [b"payee=Ana&amount=40.00"]


async def test_private_values_do_not_leave_their_site(serve: Callable[..., LocalServer]) -> None:
    bank, collector = serve({"/": Reply()}), serve({"/c": Reply()}, host="127.0.0.2")
    taint = TaintLedger()
    taint.mark_private(["CH93 0076 2011 6238 5295 7"], bank.url())
    encoded = base64.b64encode(b"CH93 0076 2011 6238 5295 7").decode()
    async with _egress(bank, collector, taint=taint) as egress:
        for query in ("CH9300762011623852957", "CH93%200076%202011%206238%205295%207", encoded):
            with pytest.raises(EgressRefused, match="private values"):
                await egress.fetch(FetchRequest(url=collector.url(f"/c?d={query}")))
        await egress.fetch(FetchRequest(url=bank.url("/?iban=CH9300762011623852957")))  # same site is fine
    assert collector.seen == []


# --- identity, tokens and headers (SAF-08, SAF-09, SAF-18, SAF-21, SAF-60) ------


async def test_the_fetcher_names_hydra_and_refuses_disguises(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/": Reply(403, body=b"no bots")})
    async with _egress(server) as egress:
        response = await egress.fetch(FetchRequest(url=server.url()))
        for header in ("User-Agent", "Authorization", "Cookie", "Signature-Agent", "Host", "X-Forwarded-For"):
            with pytest.raises(EgressRefused):
                await egress.fetch(FetchRequest(url=server.url(), headers={header: "Mozilla/5.0"}))
    assert response.status == 403  # a refusal is the answer, never retried in disguise
    assert [s.headers["user-agent"] for s in server.seen] == [egress.user_agent]
    assert egress.user_agent.startswith("Hydra/") and "Mozilla" not in egress.user_agent
    with pytest.raises(ValueError):
        HttpEgress(user_agent="Mozilla/5.0 (X11; Linux x86_64)")


def _verified(seen_headers: dict[str, str], method: str, url: str, identity: AgentIdentity) -> bool:
    signature_input = seen_headers["signature-input"]
    label, params = signature_input.split("=", 1)
    components = re.findall(r'"[^"]+"(?:;key="[^"]+")?', params.split(")")[0])
    values = {'"@authority"': url.split("//")[1].split("/")[0], '"@method"': method,
              '"@path"': "/" + url.split("//")[1].split("/", 1)[1].split("?")[0]}
    base = "".join(f"{c}: {values.get(c, seen_headers['signature-agent'].split('=', 1)[1])}\n" for c in components)
    base += f'"@signature-params": {params}'
    raw = base64.b64decode(seen_headers["signature"].split(":")[1])
    identity._key.public_key().verify(raw, base.encode())
    return label == "sig1" and len(components) == 4


async def test_agent_requests_are_signed_and_the_persons_session_never_is(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/data": Reply()})
    identity = AgentIdentity(Ed25519PrivateKey.generate(), directory_url="https://id.example/.well-known/http-message-signatures-directory")
    async with _egress(server, identity=identity) as egress:
        await egress.fetch(FetchRequest(url=server.url("/data?x=1")))
        await egress.fetch(FetchRequest(url=server.url("/data"), identity=IdentityMode.PERSON_SESSION))
    async with _egress(server) as unsigned:
        await unsigned.fetch(FetchRequest(url=server.url("/data")))
    agent, person, plain = server.seen
    assert _verified(agent.headers, "GET", server.url("/data?x=1"), identity)
    assert not {"signature", "signature-input", "signature-agent"} & (set(person.headers) | set(plain.headers))


async def test_a_token_goes_only_to_the_resource_it_was_issued_for(serve: Callable[..., LocalServer]) -> None:
    api, other = serve({"/v1/me": Reply(), "/admin": Reply()}), serve({"/v1/me": Reply()})
    vault = Vault()
    handle = vault.store("cal", "tok-abcdefgh", origin=api.url(), path_prefix="/v1")
    async with _egress(api, other, vault=vault) as egress:
        await egress.fetch(FetchRequest(url=api.url("/v1/me"), credential=handle, identity=IdentityMode.PERSON_SESSION))
        for url, identity in ((other.url("/v1/me"), IdentityMode.PERSON_SESSION),
                              (api.url("/admin"), IdentityMode.PERSON_SESSION),
                              (api.url("/v1/me"), IdentityMode.AGENT)):
            with pytest.raises(EgressRefused):
                await egress.fetch(FetchRequest(url=url, credential=handle, identity=identity))
    assert [s.headers.get("authorization") for s in api.seen] == ["Bearer tok-abcdefgh"]
    assert other.seen == []


async def test_a_token_is_never_sent_over_plain_http_to_a_remote_host() -> None:
    vault = Vault()
    handle = vault.store("t", "tok-abcdefgh", origin="http://api.example/")

    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    async with HttpEgress(vault=vault, resolver=resolver) as egress:
        with pytest.raises(EgressRefused, match="plain http"):
            await egress.fetch(FetchRequest(url="http://api.example/", credential=handle,
                                            identity=IdentityMode.PERSON_SESSION))


@pytest.mark.parametrize(("path", "headers"), [
    ("/x", {"X-HTTP-Method-Override": "DELETE"}),
    ("/graphql?query=mutation%7Bpay%7D", {}),
    ("/items/delete/42", {}),
])
async def test_a_get_cannot_smuggle_a_change(serve: Callable[..., LocalServer], path: str,
                                             headers: dict[str, str]) -> None:
    server = serve()
    async with _egress(server) as egress:
        with pytest.raises(EgressRefused):
            await egress.fetch(FetchRequest(url=server.url(path), headers=headers))
    assert server.seen == []


async def test_spaces_in_a_redirect_are_encoded_not_refused(serve: Callable[..., LocalServer]) -> None:
    server = serve({"/go": Reply(302, [("Location", "/new york")], b""), "/new%20york": Reply(body=b"NY")})
    async with _egress(server) as egress:
        assert (await egress.fetch(FetchRequest(url=server.url("/go")))).body == b"NY"


async def test_an_approved_write_is_not_redirected_into_a_delete(serve: Callable[..., LocalServer]) -> None:
    shop = serve({"/order": Reply(307, [("Location", "/account/delete")], b""), "/account/delete": Reply()})
    gate = CommitGate()
    gate.expect("intent_1", [ExpectedRequest("POST", shop.url("/order"), {"$.n": 1})])
    async with _egress(shop, gate=gate) as egress:
        with pytest.raises(EgressRefused):
            await egress.fetch(FetchRequest(url=shop.url("/order"), method="POST", body=b'{"n": 1}',
                                            headers={"Content-Type": "application/json"},
                                            intent_id="intent_1", purpose=Purpose.WRITE))
    assert [s.path for s in shop.seen] == ["/order"]
