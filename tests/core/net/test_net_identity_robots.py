"""Web Bot Auth test vectors, the persisted key, robots rules and crawl mode."""

from __future__ import annotations

import base64
import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from net_support import LocalServer, Reply

from hydra_aci.core.net import AgentIdentity, AllowList, HttpEgress, RobotsRules, guarded_client, AddressGuard
from hydra_aci.core.ports import EgressRefused, FetchRequest
from hydra_aci.core.schema import IdentityMode

pytestmark = pytest.mark.asyncio

# RFC 9421 Appendix B.1.4 test key and draft-ietf-webbotauth-httpsig-protocol-01 E.2 vectors.
SEED = base64.b64decode("n4Ni+HpISpVObnQMW0wOhCKROaIKqKtW/2ZYb2p9KcU=")
PUBLIC_X = "JrQLj5P_89iXES9-vFgrIy29clF9CC_oPPsw3c5D0bs"
THUMBPRINT = "poqkLGiymh_W0uP6PZFw-dvez3QJT5SolqXBCW38r0U"
AGENT = "https://signature-agent.test"


def _identity(**options: object) -> AgentIdentity:
    identity = AgentIdentity.from_seed(SEED, directory_url=AGENT, **options)
    assert (identity.jwk["x"], identity.keyid) == (PUBLIC_X, THUMBPRINT)
    return identity


async def test_signature_matches_the_draft_vector_in_dictionary_form() -> None:
    """SAF-18: E.2.1, byte for byte (Ed25519 is deterministic)."""

    identity = _identity()
    identity.ttl_s = 4889289600 - 1735689600
    headers = identity.sign("GET", "https://example.com/path", label="sig2", now=1735689600,
                            components=('"@authority"', '"signature-agent";key="sig2"'),
                            nonce="n9p433xm+NJ3ph3upfBIGmsuwHw387YV7Q/F+6BSpGCVjYCqQw6rznNA8PVVLySrAWsv0hQtFioQb6E1YsauiA==")
    assert headers["Signature-Agent"] == 'sig2="https://signature-agent.test"'
    assert headers["Signature"] == ("sig2=:CGokAoY/FrPpyuzTe1Fb2kLTAH9Idw6qSFd1+D77r1firsMRCxeuLu5e6O+ek3zQgDMA"
                                    "zjiXtLVfqE00xnABCQ==:")


async def test_signature_matches_the_draft_vector_in_legacy_string_form() -> None:
    identity = _identity(agent_format="string")
    headers = identity.sign("GET", "https://example.com/path", label="sig2", now=1735689600,
                            components=('"@authority"', '"signature-agent"'),
                            nonce="e8N7S2MFd/qrd6T2R3tdfAuuANngKI7LFtKYI/vowzk4lAZYadIX6wW25MwG7DCT9RUKAJ0qVkU0mEeLElW1qg==")
    assert headers["Signature-Agent"] == f'"{AGENT}"'
    assert headers["Signature"] == ("sig2=:jdq0SqOwHdyHr9+r5jw3iYZH6aNGKijYp/EstF4RQTQdi5N5YYKrD+mCT1HA1nZDsi6n"
                                    "JKuHxUi/5Syp3rLWBA==:")


async def test_directory_proof_matches_the_draft_vector() -> None:
    identity = _identity()
    identity.directory_url = "https://signature-agent.test/.well-known/http-message-signatures-directory"
    body, headers = identity.directory(now=1735689600, expires_in_s=4889289600 - 1735689600)
    assert headers["Content-Digest"] == "sha-256=:CADMT2aBdV/rqQr/NIru64ERQkCobVvllA4V0fLFDu0=:"
    assert headers["Signature"] == ("binding=:l6P8R67tm3kujAxbHWio7ll01qrEZ0dKD/WWlGhNYEmTnFZM8Wt0VQ9zqGfvo7T/"
                                    "UMkBxsigzChM1Gpz7gOVBg==:")
    assert b'"d"' not in body


async def test_the_default_signature_covers_method_and_path() -> None:
    headers = _identity().sign("POST", "https://shop.example/cart?x=1")
    assert headers["Signature-Input"].startswith('sig1=("@authority" "@method" "@path" "signature-agent";key="sig1")')
    assert _identity().headers_for(IdentityMode.PERSON_SESSION, "GET", "https://x.example/") == {}
    assert AgentIdentity.from_seed(SEED).sign("GET", "https://x.example/") == {}  # no directory, no signature


async def test_the_key_persists_and_is_private(tmp_path: Path) -> None:
    """SAF-19: the first Hydra's identity changed on every start."""

    path = tmp_path / "keys" / "agent.key"
    first = AgentIdentity.load_or_create(path, directory_url=AGENT)
    second = AgentIdentity.load_or_create(path)
    assert first.keyid == second.keyid and first.public_key_info().public_key == second.jwk["x"]
    assert list(path.parent.iterdir()) == [path]
    if sys.platform != "win32":  # Windows has no owner-only mode bits
        assert oct(os.stat(path).st_mode & 0o777) == "0o600"
        os.chmod(path, 0o644)
        with pytest.raises(PermissionError):
            AgentIdentity.load_or_create(path)
        os.chmod(path, 0o600)
    path.write_bytes(b"short")
    with pytest.raises(ValueError):
        AgentIdentity.load_or_create(path)


async def test_a_non_https_directory_is_refused() -> None:
    with pytest.raises(ValueError):
        AgentIdentity.from_seed(SEED, directory_url="http://id.example/keys")


# --- robots (SAF-22) -----------------------------------------------------------


async def test_longest_rule_wins_with_wildcards_and_end_anchor() -> None:
    rules = RobotsRules.parse("""
    User-agent: *
    Disallow: /

    User-agent: Hydra
    User-agent: other
    Disallow: /private/
    Allow: /private/help$
    Disallow: /*.pdf$
    Disallow: /caf%C3%A9
    Content-Usage: train-ai=n
    Content-Usage: /news/ ai-use=n
    """)
    assert rules.allows("/") and rules.allows("/robots.txt")
    assert not rules.allows("/private/data") and rules.allows("/private/help")
    assert not rules.allows("/private/help/more") and not rules.allows("/files/a.pdf")
    assert rules.allows("/files/a.pdf?x") and not rules.allows("/café")
    assert rules.usage_for("/news/1") == {"train-ai": False, "ai-use": False}
    assert rules.usage_for("/about") == {"train-ai": False}
    assert RobotsRules.parse("User-agent: *\nDisallow: /x").allows("/y")


async def test_crawl_mode_obeys_robots_and_ai_preferences_a_task_does_not(serve: Callable[..., LocalServer]) -> None:
    robots = b"User-agent: hydra\nDisallow: /no/\n"
    server = serve({"/robots.txt": Reply(body=robots), "/no/page": Reply(), "/yes": Reply(),
                    "/declines": Reply(headers=[("Content-Usage", "ai-use=n")])})
    allow = AllowList.of(f"127.0.0.1:{server.port}")
    fast = {IdentityMode.AGENT: 0.0}
    async with HttpEgress(allow=allow, crawl=True, min_interval_s=fast) as crawler:
        assert (await crawler.fetch(FetchRequest(url=server.url("/yes")))).status == 200
        with pytest.raises(EgressRefused, match="robots"):
            await crawler.fetch(FetchRequest(url=server.url("/no/page")))
        with pytest.raises(EgressRefused, match="AI use"):
            await crawler.fetch(FetchRequest(url=server.url("/declines")))
    assert [s.path for s in server.seen].count("/robots.txt") == 1  # cached
    async with HttpEgress(allow=allow, min_interval_s=fast) as task:
        assert (await task.fetch(FetchRequest(url=server.url("/no/page")))).status == 200


@pytest.mark.parametrize(("status", "crawlable"), [(404, True), (503, False), (429, False)])
async def test_unreachable_robots_means_disallow(serve: Callable[..., LocalServer], status: int,
                                                 crawlable: bool) -> None:
    server = serve({"/robots.txt": Reply(status, [("Retry-After", "0")] if status == 429 else []), "/a": Reply()})
    async with HttpEgress(allow=AllowList.of("127.0.0.1"), crawl=True,
                          min_interval_s={IdentityMode.AGENT: 0.0}) as crawler:
        if crawlable:
            assert (await crawler.fetch(FetchRequest(url=server.url("/a")))).status == 200
        else:
            with pytest.raises(EgressRefused, match="robots"):
                await crawler.fetch(FetchRequest(url=server.url("/a")))


async def test_the_client_for_protocol_libraries_pins_too(serve: Callable[..., LocalServer]) -> None:
    """Report 05: SSE and MCP transports reached loopback past the guard."""

    internal = serve({"/sse": Reply(headers=[("Content-Type", "text/event-stream")], body=b"data: x\n\n")})
    async with guarded_client(AddressGuard()) as client:
        with pytest.raises(EgressRefused):
            await client.get(internal.url("/sse"), headers={"Accept": "text/event-stream"})
        with pytest.raises(EgressRefused):
            async with client.stream("POST", internal.url("/mcp"), json={}):
                pass
    assert internal.connections == 0
    async with guarded_client(AddressGuard(AllowList.of(f"127.0.0.1:{internal.port}"))) as client:
        assert (await client.get(internal.url("/sse"))).text == "data: x\n\n"
