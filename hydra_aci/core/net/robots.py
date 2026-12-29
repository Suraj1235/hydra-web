"""RFC 9309 robots rules and IETF AI-use preferences for bulk crawl (SAF-22).

Why its own parser: ``urllib.robotparser`` has no ``*``/``$`` wildcards and no
longest-match rule. Readings: 4xx means no rules; 429, 5xx or a network error
means disallow everything (RFC 9309 §2.3.1.4); the file is cached at most 24
hours. ``Content-Usage`` rules (draft-ietf-aipref-attach-05) apply by longest
path, and ``ai-use=n`` keeps a path out of the crawl. A task the person asked for
is not a crawl and does not consult this.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

__all__ = ["AGENT_TOKEN", "RobotsCache", "RobotsRules", "parse_content_usage"]

AGENT_TOKEN = "hydra"
MAX_PARSE_BYTES = 500 * 1024
CACHE_S = 24 * 3600.0
ERROR_CACHE_S = 600.0
_UNRESERVED = "-._~"


def _normalise(path: str) -> str:
    """Percent-encode non-ASCII, upper-case escapes, decode unreserved ones."""

    encoded = quote(path, safe="".join(map(chr, range(0x21, 0x7F))))

    def fold(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char.isascii() and (char.isalnum() or char in _UNRESERVED) else match.group(0).upper()

    return re.sub(r"%([0-9A-Fa-f]{2})", fold, encoded)


def parse_content_usage(value: str) -> dict[str, bool]:
    """``ai-use=n, train-ai=y`` as ``{"ai-use": False, "train-ai": True}``."""

    out: dict[str, bool] = {}
    for item in value.split(","):
        key, separator, setting = item.strip().partition("=")
        setting = setting.split(";", 1)[0].strip().lower()
        if separator and setting in ("y", "n"):
            key = key.strip()
            out[key] = setting == "y" and out.get(key, True)
    return out


def _regex(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = ".*".join(re.escape(part) for part in pattern[: -1 if anchored else None].split("*"))
    return re.compile(body + ("$" if anchored else ""))


@dataclass(frozen=True)
class _Rule:
    pattern: str
    allow: bool
    regex: re.Pattern[str]


@dataclass(frozen=True)
class RobotsRules:
    rules: tuple[_Rule, ...] = ()
    usage: tuple[tuple[str, re.Pattern[str], tuple[tuple[str, bool], ...]], ...] = ()
    disallow_all: bool = False

    @classmethod
    def parse(cls, text: str, agent: str = AGENT_TOKEN) -> RobotsRules:
        groups: list[tuple[list[str], list[tuple[str, str]]]] = []
        agents: list[str] = []
        records: list[tuple[str, str]] = []
        for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            line = raw.split("#", 1)[0].strip()
            key, separator, value = line.partition(":")
            if not separator:
                continue
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if records or not agents:
                    agents, records = [], []
                    groups.append((agents, records))
                agents.append(value.split("/", 1)[0].strip().lower())
            elif key in ("allow", "disallow", "content-usage") and agents:
                records.append((key, value))
        chosen = [r for names, r in groups if agent.lower() in names]
        if not chosen:
            chosen = [r for names, r in groups if "*" in names]
        rules: list[_Rule] = []
        usage: list[tuple[str, re.Pattern[str], tuple[tuple[str, bool], ...]]] = []
        for records in chosen:
            for key, value in records:
                if key == "content-usage":
                    path, rest = "/", value
                    if value.startswith("/"):
                        path, _, rest = value.replace("\t", " ").partition(" ")
                    path = _normalise(path)
                    usage.append((path, _regex(path), tuple(parse_content_usage(rest.strip()).items())))
                elif value:
                    pattern = _normalise(value)
                    rules.append(_Rule(pattern, key == "allow", _regex(pattern)))
        return cls(tuple(rules), tuple(usage))

    def allows(self, path: str) -> bool:
        path = _normalise(path or "/")
        if path == "/robots.txt":
            return True
        if self.disallow_all:
            return False
        best: _Rule | None = None
        for rule in self.rules:
            if rule.regex.match(path) and (best is None or len(rule.pattern) > len(best.pattern)
                                           or (len(rule.pattern) == len(best.pattern) and rule.allow)):
                best = rule
        return best is None or best.allow

    def usage_for(self, path: str) -> dict[str, bool]:
        path = _normalise(path or "/")
        best: dict[str, tuple[int, bool]] = {}
        for pattern, regex, values in self.usage:
            if not regex.match(path):
                continue
            for category, allowed in values:
                length, current = best.get(category, (-1, True))
                if len(pattern) > length:
                    best[category] = (len(pattern), allowed)
                elif len(pattern) == length:
                    best[category] = (length, allowed and current)
        return {category: allowed for category, (_, allowed) in best.items()}


class RobotsCache:
    """Rules per origin, fetched through egress."""

    def __init__(self, fetch: Callable[[str], Awaitable[tuple[int, bytes]]], *, clock: Any) -> None:
        self._fetch = fetch
        self._clock = clock
        self._rules: dict[str, tuple[float, RobotsRules]] = {}

    async def rules(self, origin: str) -> RobotsRules:
        now = self._clock.monotonic()
        cached = self._rules.get(origin)
        if cached and cached[0] > now:
            return cached[1]
        lifetime = ERROR_CACHE_S
        try:
            status, body = await self._fetch(origin)
        except Exception:  # noqa: BLE001 - unreachable means disallow all
            status, body = 0, b""
        if 200 <= status < 300:
            rules = RobotsRules.parse(body[:MAX_PARSE_BYTES].decode("utf-8", errors="replace"))
            lifetime = CACHE_S
        elif 400 <= status < 500 and status != 429:
            rules, lifetime = RobotsRules(), CACHE_S
        else:
            rules = RobotsRules(disallow_all=True)
        self._rules[origin] = (now + lifetime, rules)
        return rules

    async def allowed(self, url: str) -> bool:
        """Crawling ``url`` is allowed and its content may be used."""

        parts = urlsplit(url)
        rules = await self.rules(f"{parts.scheme}://{parts.netloc}")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        return rules.allows(path) and rules.usage_for(path).get("ai-use", True)
