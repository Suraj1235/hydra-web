"""One dead edge of a site is not a dead site, and six hops is not a loop.

Two reach defects on the structured (non-browser) egress path, which is every
read that is not a full browser: the fetch ladder's static rung, Scout, the
search backends, robots.

  A. ``_request_tracked`` pinned ``decision.resolved_addresses[0]`` and never
     looked at the rest of the set -- even though ``evaluate`` denies the WHOLE
     decision when ANY member of that set is non-public, so every member has
     already passed the identical check. Every browser and curl does Happy
     Eyeballs (RFC 8305) across the set. Measured on this host, index 0 is an
     AAAA for dual-stack targets (en.wikipedia.org, www.cloudflare.com,
     www.google.com), and ``_resolve_addresses`` asks ``getaddrinfo`` with
     flags=0 -- i.e. it does not request AI_ADDRCONFIG, so the OS is never asked
     to drop a family this host cannot use. On any deployment whose IPv6 route
     is broken (a container with an address but no transit, a CI runner, a
     corporate network), that made EVERY dual-stack site unreachable with a
     working A record sitting one index away.

  B. ``max_redirects`` defaulted to 5 and no caller anywhere overrode it.
     Browsers allow 20, httpx 20, curl 50. Six hops is ordinary: DOI resolvers,
     link shorteners, consent/geo/locale bounces, http->https->www->slash.

THE BOUNDS, pinned below as tests in their own right: every attempted address
still comes from the validated set and is still pinned (never the hostname);
only a CONNECT-phase failure may fail over, because a delivered request may
have landed; every redirect hop -- including the ones the old limit forbade --
is still independently revalidated; and the chain still terminates.
"""

from __future__ import annotations

from typing import Optional

import httpx
import pytest

from hydra_aci.egress import EgressDenied, EgressPolicy, EgressReason


V6_A = "2606:2800:220:1:248:1893:25c8:1946"
V6_B = "2600:1901:0:1::1"
V6_C = "2a00:1450:4001:81f::200e"
V4_A = "93.184.216.34"
V4_B = "151.101.1.140"


def _resolver(*addresses: str):
    async def resolve(_host: str, _port: int) -> list[str]:
        return list(addresses)

    return resolve


class FakeResponse:
    def __init__(self, status_code: int, location: Optional[str] = None) -> None:
        self.status_code = status_code
        self.headers = {"location": location} if location else {}
        self.content = b"ok"
        self.text = "ok"


class RecordingClient:
    """Records every wire URL, and fails the addresses it was told are dead."""

    def __init__(
        self,
        *,
        dead: tuple[str, ...] = (),
        status: int = 200,
        error: Optional[BaseException] = None,
    ) -> None:
        self.calls: list[str] = []
        self.kwargs: list[dict] = []
        self._dead = dead
        self._status = status
        self._error = error

    async def request(self, _method: str, url: str, **kwargs: object) -> FakeResponse:
        self.calls.append(url)
        self.kwargs.append(dict(kwargs))
        for address in self._dead:
            display = f"[{address}]" if ":" in address else address
            if f"//{display}/" in url or url.endswith(f"//{display}"):
                raise httpx.ConnectError(f"no route to {address}")
        if self._error is not None:
            raise self._error
        return FakeResponse(self._status)

    @property
    def hosts(self) -> list[str]:
        return [httpx.URL(url).host for url in self.calls]


# --------------------------------------------------------------------------
# FINDING A -- reach
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dead_first_address_fails_over_to_the_next_validated_one() -> None:
    """THE DEFECT. Address 0 refusing the connection ended the request, with a
    validated, reachable address sitting at index 1."""
    client = RecordingClient(dead=(V6_A,))
    policy = EgressPolicy(resolver=_resolver(V6_A, V4_A))

    response = await policy.request(client, "GET", "https://example.com/page")

    assert response.status_code == 200
    assert client.calls == [
        f"https://[{V6_A}]/page",
        f"https://{V4_A}/page",
    ]


@pytest.mark.asyncio
async def test_a_dead_edge_among_several_a_records_is_survived() -> None:
    """Non-determinism, not capability: whether the fetch worked depended on
    which of a site's equally-valid A records the resolver happened to list
    first."""
    client = RecordingClient(dead=(V4_A,))
    policy = EgressPolicy(resolver=_resolver(V4_A, V4_B))

    response = await policy.request(client, "GET", "https://example.com/")

    assert response.status_code == 200
    assert client.hosts == [V4_A, V4_B]


@pytest.mark.asyncio
async def test_failover_only_ever_uses_addresses_from_the_validated_set() -> None:
    """THE BOUND. Reach may never be bought with an unvalidated address, and the
    pin may never be dropped back to the hostname."""
    client = RecordingClient(dead=(V6_A, V4_A))
    policy = EgressPolicy(resolver=_resolver(V6_A, V4_A))

    with pytest.raises(httpx.ConnectError):
        await policy.request(client, "GET", "https://example.com/")

    assert client.calls, "the request must actually have been attempted"
    assert set(client.hosts) <= {V6_A, V4_A}
    assert not any("example.com" in url for url in client.calls)


@pytest.mark.asyncio
async def test_an_http_answer_never_causes_a_second_address() -> None:
    """THE BOUND. A 404 is an ANSWER. Re-asking a different edge for it would
    turn every missing page into N requests and could double-submit a write."""
    client = RecordingClient(status=404)
    policy = EgressPolicy(resolver=_resolver(V6_A, V4_A))

    response = await policy.request(client, "GET", "https://example.com/missing")

    assert response.status_code == 404
    assert client.hosts == [V6_A]


@pytest.mark.asyncio
async def test_a_delivered_request_that_fails_later_is_not_retried_elsewhere() -> None:
    """THE BOUND. A read timeout means the request WAS delivered -- for a POST
    it may have landed. Only the connect phase, where nothing was sent, is
    eligible for another address."""
    client = RecordingClient(error=httpx.ReadTimeout("stalled"))
    policy = EgressPolicy(resolver=_resolver(V6_A, V4_A))

    with pytest.raises(httpx.ReadTimeout):
        await policy.request(client, "POST", "https://example.com/orders")

    assert client.hosts == [V6_A]


@pytest.mark.asyncio
async def test_a_broken_stack_costs_one_timeout_not_one_per_address() -> None:
    """RFC 8305 s4. A site with three AAAA and one A on a host with no IPv6
    route must not pay three connect timeouts to reach the A record; the
    families interleave, so the SECOND attempt is already the other family."""
    client = RecordingClient(dead=(V6_A, V6_B, V6_C))
    policy = EgressPolicy(resolver=_resolver(V6_A, V6_B, V6_C, V4_A))

    response = await policy.request(client, "GET", "https://example.com/")

    assert response.status_code == 200
    assert client.hosts == [V6_A, V4_A]


@pytest.mark.asyncio
async def test_failover_keeps_the_logical_host_header_and_sni() -> None:
    """The pin is a wire-level detail. The second address must present exactly
    the same identity to the origin as the first, or failover would silently
    change what the server sees."""
    client = RecordingClient(dead=(V6_A,))
    policy = EgressPolicy(resolver=_resolver(V6_A, V4_A))

    await policy.request(client, "GET", "https://example.com/")

    hosts = [dict(call["headers"])["Host"] for call in client.kwargs]
    snis = [dict(call["extensions"])["sni_hostname"] for call in client.kwargs]
    assert hosts == ["example.com", "example.com"]
    assert snis == ["example.com", "example.com"]


@pytest.mark.asyncio
async def test_failover_is_bounded() -> None:
    """Termination, again: a target with a long address list must not turn one
    fetch into an unbounded series of connect timeouts."""
    client = RecordingClient(dead=(V4_A, V4_B, V6_A, V6_B, V6_C))
    policy = EgressPolicy(resolver=_resolver(V4_A, V4_B, V6_A, V6_B, V6_C))

    with pytest.raises(httpx.ConnectError):
        await policy.request(client, "GET", "https://example.com/")

    assert len(client.calls) <= 3, f"too many attempts: {client.calls}"


# --------------------------------------------------------------------------
# FINDING B -- redirects
# --------------------------------------------------------------------------


class ChainingClient:
    """Redirects *hops* times, then answers 200. Distinct paths, same origin."""

    def __init__(self, hops: int, *, final: Optional[str] = None) -> None:
        self.hops = hops
        self.calls: list[str] = []
        self._final = final

    async def request(self, _method: str, url: str, **_kwargs: object) -> FakeResponse:
        self.calls.append(url)
        seen = len(self.calls)
        if seen <= self.hops:
            if seen == self.hops and self._final is not None:
                return FakeResponse(302, self._final)
            return FakeResponse(302, f"https://example.com/hop{seen}")
        return FakeResponse(200)


@pytest.mark.asyncio
async def test_an_ordinary_six_hop_chain_completes() -> None:
    """THE DEFECT. Six hops is ordinary -- a DOI resolver, a shortener, a
    consent bounce, http->https->www->trailing-slash -- and five was a refusal
    no browser, no curl and not even httpx itself would have issued."""
    client = ChainingClient(hops=6)
    policy = EgressPolicy(resolver=_resolver(V4_A))

    response = await policy.request(client, "GET", "https://example.com/doi")

    assert response.status_code == 200
    assert len(client.calls) == 7


@pytest.mark.asyncio
async def test_the_chain_still_terminates() -> None:
    """THE BOUND. The limit exists to guarantee termination and still does."""
    client = ChainingClient(hops=50)
    policy = EgressPolicy(resolver=_resolver(V4_A))

    with pytest.raises(EgressDenied) as exc_info:
        await policy.request(client, "GET", "https://example.com/loop")

    assert exc_info.value.decision.reason is EgressReason.TOO_MANY_REDIRECTS
    assert len(client.calls) <= 21


@pytest.mark.asyncio
async def test_a_hop_past_the_old_limit_is_still_validated() -> None:
    """THE BOUND, and the whole reason raising the limit is safe: every hop is
    independently ``require()``d. A hop that only exists because the limit rose
    is a validated hop -- an SSRF target at hop 7 is refused exactly as one at
    hop 1 was."""
    client = ChainingClient(hops=7, final="https://127.0.0.1/admin")
    policy = EgressPolicy(resolver=_resolver(V4_A))

    with pytest.raises(EgressDenied) as exc_info:
        await policy.request(client, "GET", "https://example.com/start")

    assert exc_info.value.decision.reason is EgressReason.BLOCKED_ADDRESS
    assert len(client.calls) == 7, "the loopback hop must never be requested"
