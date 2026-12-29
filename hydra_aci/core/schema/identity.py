"""Origins and site keys (§11.10.1).

Why: a site is its registrable domain under the public suffix list, so
``m.example.com`` and ``www.example.com`` share commands, while origins stay
where security needs them. Hosts without a registrable domain (IP literals,
``localhost``, single labels) keep their port, so two local test sites on two
ports are two sites (our rule).

Alternate hosts on a *different* registrable domain are joined only when both
sides declare each other. A one-sided link is not enough: any page could name a
bank as its alternate or canonical and capture the bank's command keys.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit

from publicsuffixlist import PublicSuffixList
from pydantic import AfterValidator, StringConstraints

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


@lru_cache(maxsize=1)
def _psl() -> PublicSuffixList:
    return PublicSuffixList()


def normalize_origin(value: str) -> str:
    """``scheme://host[:port]`` with no credentials, path, query or fragment."""

    parts = urlsplit(str(value or "").strip())
    if not parts.scheme or not parts.hostname:
        raise ValueError(f"an origin needs a scheme and host: {value!r}")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError("an origin must not contain credentials, path, query or fragment")
    scheme = parts.scheme.lower()
    host = _ascii_host(parts.hostname)
    authority = f"[{host}]" if ":" in host else host
    if parts.port is not None and parts.port != _DEFAULT_PORTS.get(scheme):
        authority += f":{parts.port}"
    return f"{scheme}://{authority}"


def origin_of(url: str) -> str:
    """The origin of an absolute URL."""

    parts = urlsplit(url)
    if not parts.scheme or not parts.hostname:
        raise ValueError(f"not an absolute URL: {url!r}")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port = f":{parts.port}" if parts.port is not None else ""
    return normalize_origin(f"{parts.scheme}://{host}{port}")


def _ascii_host(host: str) -> str:
    host = host.strip().rstrip(".").lower()
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def _split_host(url_or_host: str) -> tuple[str, int | None, str]:
    raw = url_or_host.strip()
    scheme = ""
    if "://" not in raw:
        raw = "//" + raw
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if not parts.hostname:
        raise ValueError(f"no host in {url_or_host!r}")
    port = parts.port
    if port is not None and port == _DEFAULT_PORTS.get(scheme):
        port = None
    return _ascii_host(parts.hostname), port, scheme


def registrable_domain(url_or_host: str) -> str:
    """The registrable domain, or ``host[:port]`` for hosts that have none."""

    host, port, _ = _split_host(url_or_host)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        text = f"[{address}]" if address.version == 6 else str(address)
        return f"{text}:{port}" if port else text
    if "." not in host or host.endswith((".local", ".localhost", ".internal", ".test")):
        return f"{host}:{port}" if port else host
    return _psl().privatesuffix(host) or host


DeclarationKind = Literal["alternate_media", "canonical"]


@dataclass(frozen=True)
class SiteDeclaration:
    """A ``rel=alternate media=...`` or ``rel=canonical`` link from one page to another.

    ``hreflang`` alternates (other countries' sites, with other accounts) and
    feed alternates are deliberately not representable.
    """

    kind: DeclarationKind
    from_url: str
    to_url: str


def alias_map(declarations: Iterable[SiteDeclaration]) -> dict[str, str]:
    """Map secondary registrable domains to their primary site key.

    Two domains join only when **each declares the other** (the standard
    desktop-alternate plus mobile-canonical pair), so one site cannot take over
    another's identity. The canonical target is primary; else the smaller name.
    """

    links: set[tuple[str, str]] = set()
    canonical: set[tuple[str, str]] = set()
    for item in declarations:
        source, target = registrable_domain(item.from_url), registrable_domain(item.to_url)
        if source == target:
            continue
        links.add((source, target))
        if item.kind == "canonical":
            canonical.add((source, target))
    mapping: dict[str, str] = {}
    for source, target in sorted(links):
        if (target, source) not in links:
            continue
        a, b = sorted((source, target))
        primary = b if (a, b) in canonical and (b, a) not in canonical else a
        secondary = a if primary == b else b
        mapping.setdefault(secondary, primary)

    def root(key: str) -> str:
        seen = {key}
        while key in mapping and mapping[key] not in seen:
            key = mapping[key]
            seen.add(key)
        return key

    return {secondary: root(secondary) for secondary in mapping if root(secondary) != secondary}


def site_key(url_or_host: str, aliases: Mapping[str, str] | None = None) -> str:
    """The site key of a URL or host, following declared alternates."""

    key = registrable_domain(url_or_host)
    return (aliases or {}).get(key, key)


_NAME_RUN = re.compile(r"[A-Z][\w'&-]*(?: +[A-Z][\w'&-]*)*")


def site_names(goal: str, sites: Iterable[str]) -> dict[str, str]:
    """What the person calls each site: the capitalised words just before its address ("" when unnamed)."""

    names: dict[str, str] = {}
    for site in sites:
        at = goal.find(site)
        before = re.sub(r"https?://\S*$", "", goal[:at]) if at >= 0 else ""
        found = _NAME_RUN.findall(re.split(r"https?://\S+", before)[-1][-40:])
        names[site] = found[-1] if found else ""
    return names


def _check_site(value: str) -> str:
    if not re.fullmatch(r"[^\s/|\\?#@]{1,253}", value):
        raise ValueError(f"not a site key: {value!r}")
    return value


SiteKey = Annotated[str, AfterValidator(_check_site)]
"""A registrable domain (or host[:port], or an app id)."""

Origin = Annotated[str, StringConstraints(max_length=2048), AfterValidator(normalize_origin)]
