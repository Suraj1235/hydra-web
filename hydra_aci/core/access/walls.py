"""The seam check: is an answer content, or a wall, and which wall (§14.8, §16.8.1; EXE-96).

Why one check for every route: the first Hydra accepted a site's report of its
own refusal as the page, six different ways, and starved the route behind it
that would have worked. Status, vendor headers, the amount of visible text,
challenge markers and sign-in forms are read together, and page text is read
only to classify; nothing in it is followed.

Signals come from vendor documentation (Cloudflare ``cf-mitigated``, AWS WAF
``x-amzn-waf-action``, Vercel ``x-vercel-mitigated``), from open-source block
detectors (crawl4ai) and from the testbed's walls. The phrase lists are not
calibrated on captured live traffic, which §14.8 asks for; every finding names
the signal that fired so calibration has something to count. Unlike a scraper,
a false positive is not cheap here (it asks the person to pass a check), so text
and markup markers count only on a short page or an error status.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from html.parser import HTMLParser
from urllib.parse import urlsplit

from ..ports import FetchResponse
from ..schema import PageState, WallKind, constants
from .limits import parse_rate_headers
from .quotes import Quote, parse_quote

__all__ = ["Check", "Wall", "WallClass", "inspect", "inspect_response", "is_shell", "visible_text"]

_FLOOR = constants.WALL_VISIBLE_TEXT_FLOOR
_MAX_SCAN = 400_000


class Check(StrEnum):
    """What it takes to get past (§16.8.1 item 4)."""

    NONE = "none"  # nothing to pass: a refusal, a rate limit, a price
    SELF_CLEARING = "self_clearing"  # a real browser passes it by waiting
    SIGN_IN = "sign_in"  # a sign-in or a one-time code: the person's account
    PERSON = "person"  # only a person can pass it


class WallClass(StrEnum):
    """The classes study C.14 reports (§16.8.5); the mapping is ours."""

    EDGE_INTERSTITIAL = "edge_interstitial"
    INTERACTIVE_CHECK = "interactive_check"
    SIGN_IN = "sign_in"
    RATE_OR_REPUTATION = "rate_or_reputation"
    REGIONAL = "regional"


@dataclass(frozen=True)
class Wall:
    kind: WallKind
    check: Check
    signal: str  # what fired
    reason: str  # one plain sentence
    vendor: str | None = None
    retry_after_s: float | None = None
    regional: bool = False
    quote: Quote | None = None

    @property
    def study_class(self) -> WallClass | None:
        if self.quote is not None:
            return None
        if self.regional:
            return WallClass.REGIONAL
        if self.check is Check.SELF_CLEARING:
            return WallClass.EDGE_INTERSTITIAL
        if self.kind is WallKind.SIGN_IN:
            return WallClass.SIGN_IN
        if self.kind is WallKind.INTERACTIVE_CHECK:
            return WallClass.INTERACTIVE_CHECK
        return WallClass.RATE_OR_REPUTATION

    def stayed(self) -> Wall:
        """A self-clearing check that did not clear in its budget is one for the person."""

        if self.check is not Check.SELF_CLEARING:
            return self
        return replace(self, check=Check.PERSON, signal=f"{self.signal}+stayed",
                       reason="a check that did not clear by waiting")


def _words(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.I)


_SELF_CLEARING = _words(r"checking (?:your browser|if the site connection is secure)|this check is automatic|"
                        r"verifying your browser|please wait while (?:we verify|your request is being verified)|"
                        r"ddos protection by|enable javascript and cookies to continue")
_SELF_CLEARING_TITLE = _words(r"^just a moment\b")
_SELF_CLEARING_MARKUP = _words(r"_cf_chl_opt|KPSDK\.scriptStart")
_PERSON = _words(r"press (?:and|&) hold|i(?:'m| am) not a robot|are you (?:a )?(?:robot|human)\b|"
                 r"verify(?:ing)? (?:that )?you(?:'re| are) (?:a )?human|confirm (?:that )?you(?:'re| are) (?:a )?human|"
                 r"select all (?:images|squares|pictures)|(?:solve|complete) the captcha|complete the security check|"
                 r"security check to continue|unusual traffic from your (?:computer )?network|"
                 r"pardon our interruption|enter the characters you see")
_WIDGET = _words(r"g-recaptcha|recaptcha/(?:api|enterprise)\.js|h-captcha|hcaptcha\.com/1/api|cf-turnstile|"
                 r"challenges\.cloudflare\.com/turnstile|arkoselabs|funcaptcha|px-captcha|captcha\.px-cdn\.net|"
                 r"captcha-delivery\.com|awswaf\.com/[^\"'\s]*captcha|geetest")
# Only an instruction to type a code, or a code field: a settings page may mention two-factor codes.
_CODE = _words(r"(?:enter|type) (?:the|your) (?:\d[- ]?digit )?(?:(?:verification|security|one[- ]time|"
               r"authentication) )?(?:code|passcode)\b|"
               r"we (?:just )?(?:sent|texted|emailed)(?: you)? (?:a|the) (?:\d[- ]?digit )?code\b")
_SIGN_IN = _words(r"\b(?:sign|log)[ -]?in\b|\bsign[ -]?on\b|\banmelden\b|\bconnexion\b|iniciar sesi")
_LOGIN_PATH = _words(r"/(?:log[-_]?in|sign[-_]?in|sign[-_]?on|auth|sso|session/new)(?:[/.]|$)")
_RATE = _words(r"too many requests|rate[- ]limit(?:ed| exceeded| reached)?\b|request limit (?:exceeded|reached)|"
               r"please slow down")
# Said on a success status, only a tiny page with these words is a limiter (docs pages list error names).
_RATE_STRONG = _words(r"too many requests|you(?: are|'re|'ve been| have been) (?:being )?rate[- ]limited|"
                      r"rate limit exceeded")
_TINY = 300
_REGIONAL = _words(r"not available (?:in|from) your (?:region|country|location|area)|"
                   r"unavailable (?:in your (?:region|country)|for legal reasons)|geo[- ]?(?:blocked|restricted)")
_REFUSAL = _words(r"access (?:to this (?:page|resource) (?:has been |is )?)?denied|you have been blocked|"
                  r"your request (?:has been|was) blocked|request blocked|request unsuccessful|incapsula incident|"
                  r"_Incapsula_Resource|you don'?t have permission to access|403 forbidden|blocked by network security|"
                  r"sucuri website firewall|reference\s*#\s*\d+\.[0-9a-f]+\.\d+\.[0-9a-f]+|error 10(?:06|07|08|20)\b|"
                  r"automated (?:access|queries) (?:to|is|are) (?:not allowed|prohibited)")
_PASSWORD_INPUT = _words(r"<input[^>]+type\s*=\s*[\"']?password")
_CODE_INPUT = _words(r"autocomplete\s*=\s*[\"']?one-time-code")
_NEW_PASSWORD = _words(r"autocomplete\s*=\s*[\"']?new-password")
_FRAMEWORK = ("data-reactroot", "ng-version", "ng-app", "__next_data__", "data-v-app", "astro-island",
              "data-sveltekit")
_EMPTY_MOUNT = _words(r"<div[^>]*\bid\s*=\s*[\"'](?:root|app|__next|__nuxt|svelte|react-root)[\"'][^>]*>\s*</div>")


class _Visible(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.title: list[str] = []
        self._skip = 0
        self._title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "template", "svg"):
            self._skip += 1
        self._title = self._title or tag == "title"

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "template", "svg"):
            self._skip = max(0, self._skip - 1)
        if tag == "title":
            self._title = False

    def handle_data(self, data: str) -> None:
        if self._title:
            self.title.append(data)
        elif not self._skip:
            self.text.append(data)


def visible_text(html: str) -> tuple[str, str]:
    """``(title, text)`` as a client without script would see the page."""

    parser = _Visible()
    parser.feed(html[:_MAX_SCAN])
    parser.close()
    return " ".join("".join(parser.title).split()), " ".join(" ".join(parser.text).split())


def is_shell(html: str, text: str) -> bool:
    """A script shell without content: not a wall, but plain HTTP cannot read it (§12.6.1)."""

    if len(text) >= _FLOOR or "<script" not in html.lower():
        return False
    lower = html.lower()
    framework = any(marker in lower for marker in _FRAMEWORK) or bool(_EMPTY_MOUNT.search(html))
    return framework or len(text) < len(html) * constants.SPA_TEXT_TO_HTML_RATIO


def _vendor(headers: Mapping[str, str], markup: str) -> str | None:
    lower = markup.lower()
    for vendor, found in (
        ("cloudflare", "cf-mitigated" in headers or "_cf_chl" in lower or "cf-turnstile" in lower
         or "challenges.cloudflare.com" in lower),
        ("aws_waf", "x-amzn-waf-action" in headers or "awswaf.com" in lower),
        ("vercel", "x-vercel-mitigated" in headers),
        ("datadome", "x-datadome" in headers or "captcha-delivery.com" in lower),
        ("perimeterx", "px-captcha" in lower or "captcha.px-cdn.net" in lower),
        ("imperva", "incapsula" in lower),
        ("kasada", "kpsdk" in lower),
        ("akamai", headers.get("server", "").lower().startswith("akamaighost")),
        ("recaptcha", "recaptcha" in lower),
        ("hcaptcha", "hcaptcha" in lower or "h-captcha" in lower),
        ("arkose", "arkoselabs" in lower or "funcaptcha" in lower),
    ):
        if found:
            return vendor
    return None


def inspect(status: int | None, headers: Mapping[str, str], *, now: datetime, title: str = "", text: str = "",
            html: str = "", url: str = "", requested_url: str = "", fields: Sequence[Mapping[str, str]] = (),
            page_state: PageState | None = None, body: bytes = b"") -> Wall | None:
    """The wall this answer is, or None when it may be treated as content.

    ``fields`` are form controls' attributes (from a snapshot) and ``html`` the
    markup (from a plain read); either shows a password or one-time-code field.
    """

    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    markup = html[:_MAX_SCAN]
    attrs = " ".join(f"{k}={v}" for f in fields for k, v in f.items())
    marks = f"{markup} {attrs}" if attrs else markup
    short = len(text) < _FLOOR
    rate = parse_rate_headers(lower, now)
    vendor = _vendor(lower, marks)

    def wall(kind: WallKind, check: Check, signal: str, reason: str, **extra: object) -> Wall:
        return Wall(kind, check, signal, reason, vendor=vendor, **extra)  # type: ignore[arg-type]

    # 1. Headers a vendor sets only on a challenge.
    if lower.get("cf-mitigated", "").strip().lower() == "challenge":
        return wall(WallKind.INTERACTIVE_CHECK, Check.SELF_CLEARING, "cf-mitigated", "an edge challenge page")
    waf = lower.get("x-amzn-waf-action", "").strip().lower()
    if waf in ("challenge", "captcha"):
        check = Check.SELF_CLEARING if waf == "challenge" else Check.PERSON
        return wall(WallKind.INTERACTIVE_CHECK, check, f"x-amzn-waf-action={waf}", f"an AWS WAF {waf}")
    vercel = lower.get("x-vercel-mitigated", "").strip().lower()
    if vercel == "challenge":
        return wall(WallKind.INTERACTIVE_CHECK, Check.SELF_CLEARING, "x-vercel-mitigated", "an edge challenge page")
    if vercel == "deny":
        return wall(WallKind.REFUSAL, Check.NONE, "x-vercel-mitigated", "the edge refused the request")

    # 2. Rate limits and prices say what they are by status.
    if status == 429:
        return wall(WallKind.RATE_LIMIT, Check.NONE, "status 429", "the site asks to slow down",
                    retry_after_s=rate.wait_s)
    if status == 402:
        return wall(WallKind.OTHER, Check.NONE, "status 402", "the site asks for payment",
                    quote=parse_quote(url or requested_url, lower, body))
    if status in (404, 410):
        return None

    requested_path = urlsplit(requested_url).path if requested_url else ""
    to_login = bool(requested_url) and bool(url) and bool(_LOGIN_PATH.search(urlsplit(url).path)) \
        and not _LOGIN_PATH.search(requested_path)
    error = status is not None and (status >= 400 or status == 202)
    if not (short or error or to_login or page_state is PageState.LOGIN):
        return None  # enough content and no error: not a wall

    spoken = f"{title}\n{text[:20_000]}"
    challenge = (bool(_SELF_CLEARING_TITLE.search(title.strip())) or bool(_SELF_CLEARING.search(spoken))
                 or bool(_SELF_CLEARING_MARKUP.search(marks)))
    person = _PERSON.search(spoken)
    if status in (401, 403, 503) and "retry-after" in lower and not (challenge or person or _WIDGET.search(marks)):
        return wall(WallKind.RATE_LIMIT, Check.NONE, f"status {status} with Retry-After",
                    "the site asks to slow down", retry_after_s=rate.wait_s)
    if status == 403 and rate.exhausted:
        return wall(WallKind.RATE_LIMIT, Check.NONE, "status 403, quota used up", "the request quota is used up",
                    retry_after_s=rate.wait_s)
    if status is not None and status >= 500 and status != 503:
        return None  # the site failed, which is not a wall

    # 3. Challenge pages: an interstitial first (a real browser may pass it), then person checks.
    if challenge:
        return wall(WallKind.INTERACTIVE_CHECK, Check.SELF_CLEARING, "interstitial text", "an automatic check page")
    if person:
        return wall(WallKind.INTERACTIVE_CHECK, Check.PERSON, f"text {person.group(0).lower()!r}",
                    "a check that only a person can pass")
    if short and (_CODE_INPUT.search(marks) or "autocomplete=one-time-code" in attrs or _CODE.search(spoken)):
        return wall(WallKind.INTERACTIVE_CHECK, Check.SIGN_IN, "one-time code",
                    "a one-time code for the person's account")
    password = bool(_PASSWORD_INPUT.search(markup)) or any(f.get("type", "").lower() == "password" for f in fields)
    registering = bool(_NEW_PASSWORD.search(marks)) or "autocomplete=new-password" in attrs
    phrase = bool(_SIGN_IN.search(title) or _SIGN_IN.search(text[:3_000]))
    on_login_page = bool(_LOGIN_PATH.search(urlsplit(url or requested_url).path))
    form = password and not registering and (to_login or (short and (phrase or on_login_page)))
    if page_state is PageState.LOGIN or form or (to_login and short and phrase):
        return wall(WallKind.SIGN_IN, Check.SIGN_IN, "sign-in form", "a sign-in form")
    widget = _WIDGET.search(marks)
    if widget and (short or error):
        return wall(WallKind.INTERACTIVE_CHECK, Check.PERSON, f"widget {widget.group(0).lower()!r}",
                    "a check that only a person can pass")

    # 4. Refusals and late rate limits.
    limited = (_RATE.search(spoken) and (status == 403 or (status == 503 and short))) \
        or (not error and len(text) < _TINY and _RATE_STRONG.search(spoken))
    if limited:
        return wall(WallKind.RATE_LIMIT, Check.NONE, "rate-limit text", "the site asks to slow down",
                    retry_after_s=rate.wait_s)
    if status == 451 or (_REGIONAL.search(spoken) and (short or error)):
        return wall(WallKind.REFUSAL, Check.NONE, "regional refusal", "the site refuses this region", regional=True)
    if status == 401:
        return wall(WallKind.SIGN_IN, Check.SIGN_IN, "status 401", "the site asks to sign in")
    if status == 403:
        return wall(WallKind.REFUSAL, Check.NONE, "status 403", "the site refused the request")
    refusal = _REFUSAL.search(spoken) or _REFUSAL.search(markup)
    if refusal and (short or error):
        return wall(WallKind.REFUSAL, Check.NONE, f"text {refusal.group(0).lower()!r}", "the site refused the request")
    if status == 503:
        return None  # maintenance
    if page_state is PageState.WALL and short:
        return wall(WallKind.INTERACTIVE_CHECK, Check.PERSON, "page runtime", "a check or block page")
    return None


def inspect_response(response: FetchResponse, requested_url: str, *, now: datetime) -> Wall | None:
    """The seam check on a plain HTTP answer. Structured data is judged by status, not by its words."""

    content_type = next((v for k, v in response.headers.items() if k.lower() == "content-type"), "").lower()
    head = response.body[:200].lstrip().lower()
    title = text = html = ""
    if "html" in content_type or head.startswith((b"<!doctype html", b"<html")):
        html = response.text()
        title, text = visible_text(html)
    elif response.status >= 400:
        text = response.text()[:20_000]
    return inspect(response.status, response.headers, now=now, title=title, text=text, html=html,
                   url=response.url, requested_url=requested_url, body=response.body)
