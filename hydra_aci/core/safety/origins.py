"""Per-task read and write origin sets, and which URLs a model may use (§16.7).

Why: data flows only from read origins into writes on write origins, and both
sets come from the plan's commands and the person's words, never from page
text (the design Chrome's agent also reached). A URL the model produced is used
only if it came from the goal, a search result or a link a site actually served,
so private data cannot be packed into an invented address.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urljoin, urldefrag

from publicsuffixlist import PublicSuffixList

from ..schema import Approval, Capability, normalize_origin, registrable_domain
from .urls import UnsafeUrl, parse_url

__all__ = ["OriginSets", "UrlProvenance", "capability_origins", "goal_links"]

_URL = re.compile(r"https?://[^\s<>\"'`)\]}]+", re.I)
_DOMAIN = re.compile(r"(?<![\w@.-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24})(?![\w-]|\.[a-z0-9])", re.I)
_PSL = PublicSuffixList(accept_unknown=False)


def capability_origins(capability: Capability) -> frozenset[str]:
    """Where a command sends requests (or, for page commands, its site)."""

    found = set(capability.request_origins()) | {normalize_origin(o) for o in capability.provenance.origins}
    if not found:
        host = capability.site
        try:
            ipaddress.ip_address(host.rsplit(":", 1)[0].strip("[]"))
            local = True
        except ValueError:
            local = host.split(":")[0] == "localhost"
        names = [host] if local or ":" in host else [host, f"www.{host}"]
        found = {normalize_origin(f"{scheme}://{name}") for name in names
                 for scheme in (("http", "https") if local or ":" in host else ("https",))}
    return frozenset(found)


def goal_links(goal: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(full URLs, bare site names) that the person's words contain."""

    urls = tuple(m.group().rstrip(".,;:!?") for m in _URL.finditer(goal))
    remainder = _URL.sub(" ", goal)
    domains = tuple(m.group(1).lower() for m in _DOMAIN.finditer(remainder) if _PSL.privatesuffix(m.group(1).lower()))
    return urls, domains


def _goal_origins(goal: str) -> set[str]:
    urls, domains = goal_links(goal)
    found: set[str] = set()
    for url in urls:
        try:
            found.add(parse_url(url).origin)
        except UnsafeUrl:
            continue
    for domain in domains:
        found |= {f"https://{domain}", f"https://www.{domain.removeprefix('www.')}"}
    return found


@dataclass(frozen=True)
class OriginSets:
    """The origins one task may read and write (immutable; changes make a new one)."""

    read: frozenset[str] = frozenset()
    write: frozenset[str] = frozenset()

    @classmethod
    def from_plan(cls, capabilities: Iterable[Capability], *, goal: str = "") -> OriginSets:
        read: set[str] = set(_goal_origins(goal))
        write: set[str] = set()
        for capability in capabilities:
            origins = capability_origins(capability)
            read |= origins
            if capability.side_effect.is_write:
                write |= origins
        return cls(frozenset(read), frozenset(write))

    def replanned(self, capabilities: Iterable[Capability]) -> tuple[OriginSets, frozenset[str]]:
        """After the plan check accepted new steps: reads grow; new write origins
        are returned for the person and are not added."""

        wanted = OriginSets.from_plan(capabilities)
        return OriginSets(self.read | wanted.read, self.write), wanted.write - self.write

    def approve_write(self, origin: str, approval: Approval) -> OriginSets:
        """Add one write origin the person approved on a card for that site."""

        normalized = normalize_origin(origin)
        if registrable_domain(normalized) != registrable_domain(approval.intent.operation.site):
            raise ValueError("the approval is for another site")
        return OriginSets(self.read | {normalized}, self.write | {normalized})


class UrlProvenance:
    """URLs a model may name: the goal's, search results and links sites served."""

    def __init__(self, goal: str = "") -> None:
        urls, domains = goal_links(goal)
        self._allowed: set[str] = set()
        self._roots = {registrable_domain(d) for d in domains}
        self.add(urls)

    def add(self, urls: Iterable[str]) -> None:
        for url in urls:
            normalized = self._normal(url)
            if normalized:
                self._allowed.add(normalized)

    def add_links(self, page_url: str, hrefs: Iterable[str]) -> None:
        """Links the page served (resolved against it), and the page itself."""

        self.add([page_url, *(urljoin(page_url, h) for h in hrefs)])

    def allows(self, url: str) -> bool:
        normalized = self._normal(url)
        if normalized is None:
            return False
        if normalized in self._allowed:
            return True
        parsed = parse_url(normalized)
        return parsed.path == "/" and not parsed.query and registrable_domain(normalized) in self._roots

    @staticmethod
    def _normal(url: str) -> str | None:
        try:
            return str(parse_url(urldefrag(url.strip())[0]))
        except (UnsafeUrl, ValueError):
            return None
