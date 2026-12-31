"""On an IPv6-only network, Hydra blocked the entire web.

MEASURED (2026-08-03), mid-campaign, when this machine's network switched to
DNS64/NAT64:

    github.com -> 64:ff9b::14cf:4952
    EgressPolicy.evaluate -> allowed=False, BLOCKED_ADDRESS,
                             "non-public address is not granted"

...while a plain httpx GET of the same URL returned 200. Every live scenario
started failing with "Egress policy denied the request" at step 0, which read
exactly like a code regression and was not one.

`64:ff9b::/96` is the WELL-KNOWN PREFIX (RFC 6052): an IPv6 address whose low 32
bits are a real IPv4 address, used by DNS64/NAT64 so an IPv6-only client can
reach IPv4 hosts. `14cf:4952` is `20.207.73.82` -- a public address.

Python's `ipaddress` marks that whole prefix `is_reserved`, and
`_is_public_address` requires `not is_reserved`. So every IPv4 host on the
internet became unreachable. NAT64 is standard on mobile carriers and several
clouds, so this is not an exotic configuration.

The SSRF guarantee is preserved exactly, because the decision is delegated to the
address the packet actually reaches: a NAT64 address wrapping 127.0.0.1 or 10.0.0.5
is still refused, for the same reason the bare form is.
"""
from __future__ import annotations

import ipaddress

import pytest

from hydra_aci.core.netpolicy import _is_public_address


def _nat64(ipv4: str, prefix: str = "64:ff9b::") -> ipaddress.IPv6Address:
    packed = int(ipaddress.IPv4Address(ipv4))
    base = int(ipaddress.IPv6Address(prefix))
    return ipaddress.IPv6Address(base | packed)


@pytest.mark.parametrize(
    "public_v4",
    ["20.207.73.82", "1.1.1.1", "93.184.216.34", "142.250.190.78"],
)
def test_a_nat64_address_wrapping_a_public_ipv4_is_public(public_v4):
    address = _nat64(public_v4)
    assert address.is_reserved, "anchor: python classifies the prefix as reserved"
    assert _is_public_address(address) is True, (
        f"{address} carries public {public_v4}; refusing it makes every IPv4 host "
        "on the internet unreachable from an IPv6-only network"
    )


@pytest.mark.parametrize(
    "private_v4",
    ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "0.0.0.0"],
)
def test_a_nat64_address_wrapping_a_private_ipv4_is_still_refused(private_v4):
    """The SSRF guarantee must survive: wrapping does not launder an address."""
    assert _is_public_address(_nat64(private_v4)) is False, (
        f"NAT64-wrapped {private_v4} was treated as public -- the wrapper became "
        "an SSRF bypass"
    )


def test_the_rfc8215_local_use_prefix_is_handled_too():
    """64:ff9b:1::/48 is the local-use NAT64 prefix (RFC 8215)."""
    assert _is_public_address(_nat64("1.1.1.1", "64:ff9b:1::")) is True
    assert _is_public_address(_nat64("127.0.0.1", "64:ff9b:1::")) is False


@pytest.mark.parametrize(
    "address,expected",
    [
        ("2606:4700:4700::1111", True),    # ordinary public IPv6
        ("::1", False),                    # loopback
        ("fe80::1", False),                # link-local
        ("fc00::1", False),                # unique-local
        ("2001:db8::1", False),            # documentation (reserved)
        ("8.8.8.8", True),                 # ordinary public IPv4
        ("10.0.0.1", False),
        ("169.254.169.254", False),        # cloud metadata
    ],
)
def test_every_other_address_class_is_unchanged(address, expected):
    assert _is_public_address(ipaddress.ip_address(address)) is expected
