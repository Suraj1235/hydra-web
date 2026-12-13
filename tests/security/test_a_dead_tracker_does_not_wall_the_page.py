"""A third-party beacon that does not resolve must not make the page unreachable.

MEASURED LIVE. `sdk.mount("https://the-internet.herokuapp.com/login")` raised
`BrowserNavigationError: Egress policy denied the request` -- while the page
itself is HTTP 200 and `EgressPolicy.evaluate` returns
`{'allowed': True, 'reason': 'allowed_public'}` for it. The URL actually refused:

    https://298279967.log.optimizely.com/event?a=298279967&...
    {'allowed': False, 'reason': 'dns_failure', 'resolved_addresses': [],
     'detail': 'DNS resolution failed: [Errno 11001] getaddrinfo failed'}

An Optimizely analytics beacon. The page fires it, local DNS cannot resolve it
(adblocking resolver, corporate DNS, or simply a dead tracker), and
`_drain_response_checks` re-raises the recorded denial, failing the WHOLE
navigation:

    denials = self._response_denials.get(page_id, [])
    if denials:
        raise denials.pop(0)

So any site carrying a tracker whose host does not resolve is unreachable. That
is a wall, and the vision is explicit that a wall is a DEFECT, never a carve-out.
Note the sub-request was ALREADY aborted (`route.abort("blockedbyclient")`), so
the page never talks to the tracker either way -- the only question is whether to
also kill the navigation.

⚠ THE SECURITY PROPERTY IS THE BOUND, AND IT DOES NOT MOVE. The distinction is
what the denial PROVES:

  * `BLOCKED_ADDRESS` / `BLOCKED_METADATA` / `TLS_DOWNGRADE` / `PEER_MISMATCH` /
    `CROSS_ORIGIN_MUTATION_REDIRECT` -- the host RESOLVED, to somewhere it must
    not go. That is the SSRF signal, and it stays fatal.
  * `DNS_FAILURE` / `INVALID_URL` -- the request never left the machine and no
    policy boundary was crossed. It says nothing about where the traffic would
    have gone. A dead tracker, not an attack.

Weakening the first group would be exactly the "never weaken a security guard to
pass a case" violation this project forbids, so every member of it is pinned
below.
"""

from __future__ import annotations

import pytest

from hydra_aci.egress import EgressDecision, EgressDenied, EgressPolicy, EgressReason
from hydra_aci.heads.head5_camouflage import BiometricCamouflage

_TRACKER = "https://298279967.log.optimizely.com/event?a=298279967"


def _camouflage() -> BiometricCamouflage:
    return BiometricCamouflage(egress_policy=EgressPolicy())


def _denial(reason: EgressReason, url: str = _TRACKER) -> EgressDenied:
    return EgressDenied(EgressDecision(False, reason, url, detail="measured"))


@pytest.mark.asyncio
async def test_a_tracker_that_does_not_resolve_does_not_fail_the_page() -> None:
    """THE DEFECT: an Optimizely beacon made a 200-serving page unreachable."""
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = [_denial(EgressReason.DNS_FAILURE)]

    await cam._drain_response_checks(page)  # must not raise


@pytest.mark.asyncio
async def test_a_malformed_subresource_url_does_not_fail_the_page() -> None:
    """Same class: nothing left the machine, no boundary was crossed."""
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = [_denial(EgressReason.INVALID_URL, "http://[")]

    await cam._drain_response_checks(page)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        EgressReason.BLOCKED_ADDRESS,
        EgressReason.BLOCKED_METADATA,
        EgressReason.TLS_DOWNGRADE,
        EgressReason.PEER_MISMATCH,
        EgressReason.CROSS_ORIGIN_MUTATION_REDIRECT,
        EgressReason.TOO_MANY_REDIRECTS,
    ],
)
async def test_a_real_ssrf_signal_is_still_fatal(reason: EgressReason) -> None:
    """THE BOUND. These mean the host RESOLVED to somewhere forbidden -- or the
    boundary itself was violated. Every one stays fatal."""
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = [_denial(reason, "http://169.254.169.254/")]

    with pytest.raises(EgressDenied):
        await cam._drain_response_checks(page)


@pytest.mark.asyncio
async def test_a_real_signal_still_raises_even_behind_a_dead_tracker() -> None:
    """Order must not decide safety: a benign denial recorded FIRST must not
    swallow a genuine SSRF denial recorded after it."""
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = [
        _denial(EgressReason.DNS_FAILURE),
        _denial(EgressReason.BLOCKED_METADATA, "http://169.254.169.254/"),
    ]

    with pytest.raises(EgressDenied) as caught:
        await cam._drain_response_checks(page)
    assert caught.value.decision.reason is EgressReason.BLOCKED_METADATA


@pytest.mark.asyncio
async def test_a_page_with_no_denials_is_unaffected() -> None:
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = []

    await cam._drain_response_checks(page)


# ---------------------------------------------------------------------------
# The SINKHOLE half. The first fix covered NXDOMAIN only.
#
# Pi-hole (default NULL mode), AdGuard Home (default), NextDNS and modern
# hosts-files do NOT answer NXDOMAIN for a blocked tracker -- they answer
# `0.0.0.0` / `::`. `egress.py:515-530` then classifies that as BLOCKED_ADDRESS,
# because the unspecified address is `is_private` as far as `ipaddress` is
# concerned -- so on any machine behind a sinkholing resolver EVERY page carrying
# a blocked tracker was still unreachable, exactly as before the first fix.
# MEASURED: 0.0.0.0 -> unspecified=True private=True; 127.0.0.1 -> unspecified=False.
#
# ⚠ THE DISTINCTION THAT KEEPS THIS SAFE: the unspecified address is not a
# destination any host can serve from -- it means "no address". A denial naming
# ONLY it therefore cannot be evidence that an internal service was reachable,
# which is the entire content of the SSRF signal. Loopback, private and
# link-local metadata all name real reachable destinations and stay fatal, and a
# MIXED set stays fatal because one real internal address is enough.
# ---------------------------------------------------------------------------


def _blocked(addresses: tuple[str, ...], url: str = _TRACKER) -> EgressDenied:
    return EgressDenied(
        EgressDecision(
            False,
            EgressReason.BLOCKED_ADDRESS,
            url,
            host="tracker.example.com",
            resolved_addresses=addresses,
            detail=(
                f"non-public address is not granted: {addresses[0]}"
                if addresses
                else "non-public address is not granted"
            ),
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sinkhole", [("0.0.0.0",), ("::",), ("0.0.0.0", "::")])
async def test_a_sinkholed_tracker_does_not_wall_the_page(sinkhole) -> None:
    """THE DEFECT'S SECOND HALF: an ad-blocking resolver's own answer."""
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = [_blocked(sinkhole)]

    await cam._drain_response_checks(page)  # must not raise


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "::1", "10.0.0.5", "192.168.1.9", "172.16.4.2", "169.254.169.254"],
)
async def test_a_real_internal_address_is_still_fatal(address) -> None:
    """THE BOUND. Every one of these names a destination that can actually serve
    -- that is the SSRF signal, and it does not move."""
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = [_blocked((address,), f"http://{address}/")]

    with pytest.raises(EgressDenied):
        await cam._drain_response_checks(page)


@pytest.mark.asyncio
async def test_a_mixed_answer_is_still_fatal() -> None:
    """One real internal address is enough. A sinkhole entry alongside it must
    not launder the denial -- that would be the pop(0) masking bug again."""
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = [_blocked(("0.0.0.0", "169.254.169.254"))]

    with pytest.raises(EgressDenied):
        await cam._drain_response_checks(page)


@pytest.mark.asyncio
async def test_a_blocked_address_with_no_addresses_recorded_is_still_fatal() -> None:
    """Absence of evidence is not evidence of a sinkhole. A BLOCKED_ADDRESS
    denial that recorded no addresses must fail closed."""
    cam = _camouflage()
    page = object()
    cam._response_denials[id(page)] = [_blocked(())]

    with pytest.raises(EgressDenied):
        await cam._drain_response_checks(page)
