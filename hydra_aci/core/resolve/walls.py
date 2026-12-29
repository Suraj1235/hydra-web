"""Walls and script shells: what a fetched page is when it is not the content.

Why (§12.6.1, ported from the first Hydra's fetch ladder): a wall is not
content, and a cheap rung that appears to succeed hides the rung that would
work. The old lessons are kept: a 200 can be a refusal (DataDome's 43
characters), a 401/403 with ``Retry-After`` is a rate limit, a shell can carry
a menu and footer, and a phrase alone is not a wall on a content-rich page.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

from ..schema import WallKind, constants

_CHALLENGE = (
    "just a moment", "checking your browser", "verify you are human", "verifying you are human",
    "are you a robot", "are you human", "press and hold", "unusual traffic", "pardon our interruption",
    "enable javascript and cookies to continue", "enable js and disable any ad blocker", "security check to continue",
    "complete the security check", "attention required", "solve the captcha", "complete the captcha",
    "verification required", "additional verification",
)
_REFUSAL = ("access denied", "you have been blocked", "your request has been blocked", "request unsuccessful",
            "you don't have permission to access", "403 forbidden", "not available in your region")
_FRAMEWORK = ("data-reactroot", "ng-version", "ng-app", "__next_data__", "data-v-app", "astro-island", "data-sveltekit")
_MOUNTS = ("root", "app", "__next", "__nuxt", "q-app", "svelte", "__layout", "react-root")
_LOADING = frozenset({"loading", "spinner", "spinner-border", "loader", "skeleton"})
_CONTAINERS = ("quote", "result", "item", "list", "table-body", "card", "data", "grid", "record", "row")
_EMPTY_ELEMENT = re.compile(r"<([a-zA-Z][\w-]*)\b[^>]*\b(?:id|class)\s*=\s*[\"']([^\"']*)[\"'][^>]*>\s*</\1\s*>", re.I)
_ATTR = re.compile(r"\b(?:id|class)\s*=\s*[\"']([^\"']*)[\"']", re.I)
_PASSWORD = re.compile(r"<input[^>]+type\s*=\s*[\"']?password", re.I)


@dataclass(frozen=True)
class Wall:
    kind: WallKind
    reason: str
    retry_after_s: float | None = None


def retry_after(headers: Mapping[str, str], *, now: float | None = None) -> float | None:
    """``Retry-After`` in seconds (delta form, or an HTTP date against ``now`` epoch seconds)."""

    value = next((v for k, v in headers.items() if k.lower() == "retry-after"), "").strip()
    if value.isdigit():
        return float(value)
    if value and now is not None:
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - now)
        except (TypeError, ValueError):
            return None
    return None


def detect_wall(status: int, headers: Mapping[str, str], *, visible_text: str = "", html: str = "",
                url: str = "") -> Wall | None:
    """The wall this response is, or ``None``."""

    lowered = {k.lower(): v for k, v in headers.items()}
    text = visible_text.lower()
    wait = retry_after(headers)
    challenged = any(p in text for p in _CHALLENGE)
    if lowered.get("cf-mitigated") == "challenge":
        return Wall(WallKind.INTERACTIVE_CHECK, "the server marked this a challenge", wait)
    if status == 429 or (status in (401, 403, 503) and "retry-after" in lowered and not challenged):
        return Wall(WallKind.RATE_LIMIT, f"HTTP {status} with a rate limit", wait)
    if status == 402:
        return Wall(WallKind.OTHER, "payment required (HTTP 402)")
    if status in (401, 403, 451, 503) and challenged:
        return Wall(WallKind.INTERACTIVE_CHECK, f"HTTP {status} check page")
    if status == 401:
        return Wall(WallKind.SIGN_IN, "HTTP 401")
    if status in (403, 451):
        return Wall(WallKind.REFUSAL, f"HTTP {status}")
    if not 200 <= status < 300 or len(visible_text) >= constants.WALL_VISIBLE_TEXT_FLOOR:
        return None
    if challenged:
        return Wall(WallKind.INTERACTIVE_CHECK, "a check page served with HTTP 200")
    if any(p in text for p in _REFUSAL):
        return Wall(WallKind.REFUSAL, "a refusal served with HTTP 200")
    signin_path = re.search(r"/(log[-_]?in|sign[-_]?in|auth)\b", url.lower())
    if _PASSWORD.search(html) and (signin_path or re.search(r"\b(sign in|log in) to\b|\bplease (sign|log) in\b", text)):
        return Wall(WallKind.SIGN_IN, "a sign-in form")
    return None


class _Main(HTMLParser):
    """Text inside ``<main>`` (or the main landmark)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.seen = False
        self.text: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self.skip += 1
        if tag == "main" or dict(attrs).get("role") == "main":
            self.depth += 1
            self.seen = True
        elif self.depth and tag == "main":
            self.depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        if tag == "main" and self.depth:
            self.depth -= 1

    def handle_data(self, data: str) -> None:
        if self.depth and not self.skip:
            self.text.append(data.strip())


def shell_reason(html: str, visible_text: str) -> str | None:
    """Why this HTML is a script shell (needs a browser), or ``None``."""

    visible = len(visible_text.strip())
    if visible < 25:
        return "almost no visible text"
    lowered = html.lower()
    for mount in _MOUNTS:
        if re.search(rf"<div[^>]*\bid\s*=\s*[\"']{mount}[\"'][^>]*>\s*</div>", lowered):
            return f"an empty #{mount} mount"
    framework = any(marker in lowered for marker in _FRAMEWORK)
    if framework and visible < 400:
        return "a framework page with little text"
    if visible < 400 and re.search(r"<noscript>[^<]*(enable|requires?)[^<]*javascript", lowered):
        return "asks for JavaScript"
    if visible < constants.WALL_VISIBLE_TEXT_FLOOR:
        tokens = {t for value in _ATTR.findall(lowered) for t in value.split()}
        if tokens & _LOADING and any(any(m in attr for m in _CONTAINERS) for _, attr in _EMPTY_ELEMENT.findall(lowered)):
            return "a loading placeholder with an empty container"
    if (framework or visible < constants.WALL_VISIBLE_TEXT_FLOOR) \
            and visible / max(1, len(html)) < constants.SPA_TEXT_TO_HTML_RATIO:
        return "text-to-markup ratio below the shell line"
    if "<script" in lowered:
        parser = _Main()
        parser.feed(html)
        if parser.seen and len("".join(parser.text)) < 25:
            return "an empty main landmark"
    return None
