"""Not knowing where we connected is not the same as knowing we must not.

`_verify_browser_response` (`head5_camouflage.py:2102`) has FOUR branches that all
raise `EgressIndeterminate`, which subclasses `EgressDenied` and surfaces to the
caller as "Egress policy denied the request" -> `BrowserNavigationError`:

    response is None                      -> "no peer-verifiable response"
    server_addr not callable              -> "backend does not expose the peer"
    server_addr() raised                  -> "peer address lookup failed"
    address_info carries no ipAddress     -> "omitted the connected peer address"

None of those observed a forbidden destination. They observed **nothing**.

REPRODUCED ORGANICALLY: a Playwright route that FULFILLS a request (a served body
with no real connection) makes `server_addr()` report no address, and the
navigation fails with `EgressIndeterminate: browser response omitted the
connected peer address`. Playwright's own signature is
`async def server_addr(self) -> Optional[RemoteAddr]` -- **None is a documented
normal return**, for responses with no `remoteIPAddress`: cache-served and
service-worker-served documents. Every PWA serves its main document that way.
The code's own comment records having seen a raw `KeyError: 'Response.server_addr'`
in the wild, so the lookup-failed branch is not hypothetical either.

⚠ THE POSITIVE FINDING IS THE SECURITY PROPERTY, AND IT DOES NOT MOVE.
`EgressPolicy.verify_peer` raises when a peer IS reported and IS
private/loopback/link-local/metadata/reserved -- that is the browser having been
steered somewhere it must not go, and it stays fatal. Its own docstring already
draws exactly this line for a neighbouring case: a public CDN edge that differs
from the pre-resolved address "is a false positive, not a security finding".
An ABSENT peer carries strictly less information than a differing public one, so
refusing it while tolerating that would be incoherent.

This mirrors what the background peer-verification drain in the same file already
does: it downgrades every background check failure to a log rather than failing
the page.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.egress import EgressDecision, EgressDenied, EgressPolicy, EgressReason
from hydra_aci.heads.head5_camouflage import BiometricCamouflage

_DECISION = EgressDecision(
    True,
    EgressReason.ALLOWED_PUBLIC,
    "https://example.com/doc",
    host="example.com",
    resolved_addresses=("93.184.216.34",),
)


def _cam() -> BiometricCamouflage:
    return BiometricCamouflage(egress_policy=EgressPolicy())


class _NoServerAddr:
    """A backend that does not expose the peer at all."""


def _response_with(addr):
    async def server_addr():
        return addr

    return SimpleNamespace(server_addr=server_addr)


def _response_raising(exc: Exception):
    async def server_addr():
        raise exc

    return SimpleNamespace(server_addr=server_addr)


@pytest.mark.asyncio
async def test_a_response_with_no_peer_address_is_not_a_refusal() -> None:
    """THE DEFECT, in the shape a cache-served or SW-served document produces."""
    await _cam()._verify_browser_response(_response_with({}), _DECISION)


@pytest.mark.asyncio
async def test_a_backend_that_cannot_report_a_peer_is_not_a_refusal() -> None:
    await _cam()._verify_browser_response(_NoServerAddr(), _DECISION)


@pytest.mark.asyncio
async def test_a_peer_lookup_that_raises_is_not_a_refusal() -> None:
    """The recorded wild case: `KeyError: 'Response.server_addr'`."""
    await _cam()._verify_browser_response(_response_raising(KeyError("Response.server_addr")), _DECISION)


@pytest.mark.asyncio
async def test_no_response_object_is_not_a_refusal() -> None:
    """Some backends and mocks return no response; the navigate path already
    documents that an unknown status is never treated as a failure."""
    await _cam()._verify_browser_response(None, _DECISION)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer",
    ["169.254.169.254", "127.0.0.1", "10.0.0.5", "192.168.1.9", "::1"],
)
async def test_a_peer_that_is_actually_forbidden_still_raises(peer) -> None:
    """THE BOUND. A REPORTED peer that is private/loopback/link-local/metadata is
    the browser having been steered somewhere it must not go. Unchanged."""
    with pytest.raises(EgressDenied):
        await _cam()._verify_browser_response(
            _response_with({"ipAddress": peer}), _DECISION
        )


@pytest.mark.asyncio
async def test_a_public_peer_is_still_accepted() -> None:
    """The ordinary case, including a CDN edge that differs from the pre-resolved
    address -- already tolerated by `verify_peer` and pinned here."""
    await _cam()._verify_browser_response(
        _response_with({"ipAddress": "23.22.130.173"}), _DECISION
    )
