"""Strict URL reading shared by the egress layer, the commit gate and the proxy.

Why one strict reader: when the check reads a URL one way and the sender reads it
another (dot segments, backslashes, userinfo, odd encodings), the check is
bypassed. Anything ambiguous is refused, never repaired. The old egress
normalised ``/items/..`` into ``/``, which turns one resource into another; this
reader refuses it instead (§16.2, report 05 §6 "path argument ``..``").
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, unquote, urlsplit

MAX_URL_CHARS = 8192
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_HOST = re.compile(r"^[a-z0-9_]([a-z0-9_-]{0,62}[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]{0,62}[a-z0-9_])?)*$")
_UNRESERVED = "-._~"


class UnsafeUrl(ValueError):
    """A URL Hydra will not check or send."""


@dataclass(frozen=True)
class Url:
    scheme: str
    host: str  # lower-case IDNA ASCII; IPv6 without brackets
    port: int  # effective port
    path: str  # as sent, "/" when empty
    query: str = ""

    @property
    def netloc(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port == _DEFAULT_PORTS[self.scheme] else f"{host}:{self.port}"

    @property
    def origin(self) -> str:
        return f"{self.scheme}://{self.netloc}"

    def __str__(self) -> str:
        return f"{self.origin}{self.path}" + (f"?{self.query}" if self.query else "")

    def query_pairs(self) -> list[tuple[str, str]]:
        return parse_qsl(self.query, keep_blank_values=True)


def _decoded_segments(path: str) -> list[str]:
    """Path segments after percent-decoding, split again on any slash they hid."""

    parts: list[str] = []
    for raw in path.split("/"):
        decoded = raw
        for _ in range(3):  # %252e%252e reaches "." on a second decode
            again = unquote(decoded)
            if again == decoded:
                break
            decoded = again
        parts.extend(re.split(r"[/\\]", decoded))
    return parts


def parse_url(value: str, *, schemes: tuple[str, ...] = ("http", "https")) -> Url:
    """Read ``value`` strictly or raise :class:`UnsafeUrl`."""

    if not isinstance(value, str) or not value or len(value) > MAX_URL_CHARS:
        raise UnsafeUrl("a URL must be a non-empty string of at most 8192 characters")
    if value != value.strip() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise UnsafeUrl("a URL must not contain control characters or surrounding spaces")
    if "\\" in value:
        raise UnsafeUrl("a URL must not contain backslashes")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as error:
        raise UnsafeUrl(f"malformed URL: {error}") from error
    scheme = parts.scheme.lower()
    if scheme not in schemes:
        raise UnsafeUrl(f"scheme {scheme or '(none)'!r} is not allowed")
    if "@" in parts.netloc:
        raise UnsafeUrl("credentials in URLs are not allowed")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise UnsafeUrl("a URL needs a host")
    if "%" in host:
        raise UnsafeUrl("percent-encoded or zoned hosts are not allowed")
    if ":" in host:
        try:
            host = str(ipaddress.IPv6Address(host))
        except ValueError as error:
            raise UnsafeUrl("malformed IPv6 host") from error
    else:
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError as error:
            raise UnsafeUrl("the host is not a valid IDNA name") from error
        if not _HOST.match(host):
            raise UnsafeUrl(f"invalid host {host!r}")
        if re.fullmatch(r"(0x[0-9a-f]+|\d+)(\.(0x[0-9a-f]+|\d+))*", host):
            # "2130706433", "127.1" or "0x7f.1": resolvers read these as IPv4.
            try:
                ipaddress.IPv4Address(host)
            except ValueError as error:
                raise UnsafeUrl("only dotted-quad IPv4 addresses are allowed") from error
    if port is None:
        port = _DEFAULT_PORTS.get(scheme, 0)
    if not 0 < port < 65536:
        raise UnsafeUrl("invalid port")
    path = parts.path or "/"
    if not path.startswith("/"):
        raise UnsafeUrl("the path must start with /")
    if any(segment in (".", "..") for segment in _decoded_segments(path)):
        raise UnsafeUrl("dot segments would name a different resource")
    path = quote(path, safe="/%:@!$&'()*+,;=" + _UNRESERVED)
    query = quote(parts.query, safe="/?%:@!$&'()*+,;=[]" + _UNRESERVED)
    return Url(scheme, host, port, path, query)


def same_path(left: str, right: str) -> bool:
    """RFC 3986 equivalence: percent-encoded unreserved characters are decoded."""

    def normal(path: str) -> str:
        def fold(match: re.Match[str]) -> str:
            char = chr(int(match.group(1), 16))
            return char if char.isascii() and (char.isalnum() or char in _UNRESERVED) else match.group(0).upper()

        return re.sub(r"%([0-9A-Fa-f]{2})", fold, path)

    return normal(left) == normal(right)
