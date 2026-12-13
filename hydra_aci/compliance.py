"""
hydra_aci.compliance — robots.txt policy and rate-limiting primitives.

Classes
-------
RobotsPolicy
    Fetches, parses, and caches per-origin robots.txt files; answers
    ``allowed(url) -> bool`` using stdlib ``urllib.robotparser``.

RateLimiter
    Token-bucket limiter.  ``acquire(key)`` is an async coroutine that
    blocks until the caller may proceed at the configured rate.
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse
import urllib.robotparser
from typing import Dict, Optional

from .egress import EgressDenied, EgressPolicy, looks_like_rate_limit

logger = logging.getLogger("hydra_aci.compliance")


class RobotsPolicy:
    """Fetch and cache robots.txt files; answer whether a URL is allowed.

    Parameters
    ----------
    respect:
        When *False* every URL is allowed without a network fetch.
        Defaults to *True*.
    user_agent:
        The ``User-agent`` token used for ``can_fetch`` lookups.
        Defaults to ``"HydraACI"``.

    Examples
    --------
    >>> policy = RobotsPolicy()
    >>> allowed = await policy.allowed("https://example.com/page")
    """

    def __init__(
        self,
        respect: bool = True,
        user_agent: str = "HydraACI",
        egress_policy: Optional[EgressPolicy] = None,
    ) -> None:
        self._respect = respect
        self._user_agent = user_agent
        self._egress_policy = egress_policy or EgressPolicy()
        # origin (scheme + netloc) → RobotFileParser
        self._cache: Dict[str, urllib.robotparser.RobotFileParser] = {}
        # Lock per origin to avoid duplicate concurrent fetches
        self._origin_locks: Dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def allowed(self, url: str) -> bool:
        """Return *True* if the URL is allowed by robots.txt policy.

        Parameters
        ----------
        url:
            The fully-qualified URL to check.

        Returns
        -------
        bool
            *True* if crawling is permitted (or policy is disabled).
            *False* if robots.txt explicitly disallows the path.
        """
        if not self._respect:
            return True

        parsed = urllib.parse.urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        parser = await self._get_parser(origin)
        if parser is None:
            # Fetch failed — fail open (allow) per P4-1 spec
            return True

        result: bool = parser.can_fetch(self._user_agent, url)
        logger.debug("robots check %s → %s", url, "allowed" if result else "disallowed")
        return result

    def clear_cache(self) -> None:
        """Evict all cached robots.txt entries."""
        self._cache.clear()
        self._origin_locks.clear()
        logger.debug("robots.txt cache cleared")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_or_create_lock(self, origin: str) -> asyncio.Lock:
        """Return (creating if absent) the per-origin asyncio.Lock."""
        if origin not in self._origin_locks:
            self._origin_locks[origin] = asyncio.Lock()
        return self._origin_locks[origin]

    async def _get_parser(
        self, origin: str
    ) -> Optional[urllib.robotparser.RobotFileParser]:
        """Return a cached or freshly fetched RobotFileParser for *origin*.

        Returns *None* if the fetch fails.
        """
        if origin in self._cache:
            return self._cache[origin]

        lock = self._get_or_create_lock(origin)
        async with lock:
            # Double-checked locking: another coroutine may have populated
            # the cache while we were waiting for the lock.
            if origin in self._cache:
                return self._cache[origin]

            robots_url = f"{origin}/robots.txt"
            parser = await self._fetch_robots(robots_url)
            if parser is not None:
                self._cache[origin] = parser
            return parser

    async def _fetch_robots(
        self, robots_url: str
    ) -> Optional[urllib.robotparser.RobotFileParser]:
        """Fetch *robots_url* and return a parsed RobotFileParser, or None."""
        try:
            import httpx  # lazy import — already a project dep

            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=10.0,
            ) as client:
                response = await self._egress_policy.request(
                    client,
                    "GET",
                    robots_url,
                    prefer_get=True,
                )

            parser = urllib.robotparser.RobotFileParser()
            parser.set_url(robots_url)

            if response.status_code == 200:
                # Feed the raw text to the parser
                parser.parse(response.text.splitlines())
            elif response.status_code in (401, 403):
                if self._looks_like_rate_limit(response) or self._looks_like_cloudflare_challenge(response):
                    # Some APIs (observed: GitHub's api.github.com) answer an
                    # IP-exhausted request quota with a 401/403 instead of
                    # 429, on *every* path including /robots.txt -- including
                    # a transient rate limit hitting a shared-IP bench host.
                    # That is not the origin telling us "no crawlers allowed";
                    # it is telling us "not right now". Treating it as an
                    # authoritative "Disallow: /" would fail-closed on the
                    # entire origin for the rest of this process (robots
                    # results are cached per-origin) purely because of
                    # transient quota pressure unrelated to robots policy.
                    # Fall through to the same "fetch failed" fail-open path
                    # used for network errors below, and do NOT cache this
                    # non-result (see _get_parser: only a non-None parser is
                    # cached), so a later, non-rate-limited fetch can still
                    # discover a real robots.txt disallow.
                    logger.warning(
                        "robots.txt fetch for %s returned %s with rate-limit "
                        "signal headers (Retry-After / X-RateLimit-Remaining) "
                        "-- treating as a transient failure (fail open), not "
                        "an authoritative robots disallow-all",
                        robots_url,
                        response.status_code,
                    )
                    return None
                # Treat as disallow-all per robots.txt convention
                parser.parse(["User-agent: *", "Disallow: /"])
            else:
                # 404 or any other status → treat as allow-all
                parser.parse([])

            return parser

        except EgressDenied:
            # Do NOT disguise an SSRF/egress block as a robots.txt "Disallow: /"
            # (that produced a misleading "disallowed by robots policy" crash
            # with no hint about HYDRA_EGRESS_ALLOW_HOSTS). Re-raise so the
            # caller can report the real cause. Fail-closed behavior is
            # preserved: navigation still does not proceed to a blocked host.
            logger.warning("robots.txt fetch blocked by egress policy for %s", robots_url)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to fetch robots.txt from %s: %s — defaulting to allow",
                robots_url,
                exc,
            )
            return None

    #: API-33: ONE owner for "does this refusal mean 'not right now'".
    #: This rule used to be implemented here and consumed only here (how to
    #: interpret a robots.txt fetch), which left the general request path
    #: unable to tell a quota 403 from a wall 403 -- it answered an exhausted
    #: quota by pretending to be a browser. It now lives in ``egress``, the
    #: layer that decides what to DO about a refusal, and both consumers share
    #: it so they cannot drift.
    _looks_like_rate_limit = staticmethod(looks_like_rate_limit)

    @staticmethod
    def _looks_like_cloudflare_challenge(response) -> bool:
        """Return True if a 401/403 response is a Cloudflare anti-bot
        INTERSTITIAL (a "Just a moment…"/JS-challenge page) rather than an
        authoritative robots.txt disallow (P2.2). Symmetric with
        ``_looks_like_rate_limit``: a challenge on ``/robots.txt`` means "prove
        you're a browser", NOT "no crawlers allowed for this origin", so caching
        it as ``Disallow: /`` would fail-closed the whole origin for the process.
        Detected by header signals (``server: cloudflare`` + ``cf-mitigated`` /
        ``cf-ray`` on a 403) or the interstitial body markers. Signal-based, not
        tied to any single domain.

        Honest caveat: failing open here only lets the fetch ladder TRY the
        origin GET -- it does not defeat the challenge; an interactive/anti-bot
        origin will still 403 the content fetch. It just stops a robots.txt
        challenge from being mistaken for a policy disallow.
        """
        headers = getattr(response, "headers", None)
        try:
            if headers:
                server = str(headers.get("Server") or headers.get("server") or "").lower()
                cf_mitigated = headers.get("cf-mitigated") or headers.get("Cf-Mitigated")
                cf_ray = headers.get("cf-ray") or headers.get("CF-RAY")
                if "cloudflare" in server and (cf_mitigated or cf_ray):
                    return True
            body = str(getattr(response, "text", "") or "")[:4000].lower()
            markers = (
                "just a moment",
                "cf-browser-verification",
                "attention required! | cloudflare",
                "challenge-platform",
            )
            if any(m in body for m in markers):
                return True
        except Exception:  # noqa: BLE001 — never let detection crash the fetch
            return False
        return False
        return False


class RateLimiter:
    """Async token-bucket rate limiter.

    Each *key* (e.g. a domain name) has its own token bucket when
    *per_domain* is *True*; when *False* all callers share a single bucket
    keyed by the constant string ``"__global__"``.

    Parameters
    ----------
    rate_per_sec:
        Maximum sustained request rate (tokens per second).
        Defaults to ``1.0``.
    per_domain:
        When *True* (default) each distinct key has an independent bucket.
        When *False* all keys share one bucket.
    burst:
        Maximum number of tokens that may accumulate (i.e. the burst size).
        Defaults to ``1``.

    Examples
    --------
    >>> limiter = RateLimiter(rate_per_sec=2.0, per_domain=True)
    >>> await limiter.acquire("example.com")
    """

    _GLOBAL_KEY = "__global__"

    def __init__(
        self,
        rate_per_sec: float = 1.0,
        per_domain: bool = True,
        burst: int = 1,
    ) -> None:
        if rate_per_sec <= 0:
            raise ValueError("rate_per_sec must be positive")
        self._rate = rate_per_sec
        self._per_domain = per_domain
        self._burst = max(1, burst)
        # key → (tokens: float, last_refill_time: float)
        self._buckets: Dict[str, tuple[float, float]] = {}
        # key → asyncio.Lock (serialises bucket access per key)
        self._locks: Dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def acquire(self, key: str) -> None:
        """Block until a token is available for *key*.

        Parameters
        ----------
        key:
            An arbitrary string identifying the rate-limited resource
            (typically a domain name).  If *per_domain* is *False* the
            value is ignored and a shared bucket is used instead.
        """
        bucket_key = key if self._per_domain else self._GLOBAL_KEY
        lock = self._get_or_create_lock(bucket_key)

        async with lock:
            tokens, last_time = self._buckets.get(
                bucket_key, (float(self._burst), time.monotonic())
            )

            now = time.monotonic()
            # Refill tokens based on elapsed time
            elapsed = now - last_time
            tokens = min(float(self._burst), tokens + elapsed * self._rate)
            last_time = now

            if tokens >= 1.0:
                # Token available — consume and return immediately
                tokens -= 1.0
                self._buckets[bucket_key] = (tokens, last_time)
                logger.debug("rate_limiter acquire key=%r (immediate)", bucket_key)
                return

            # No token available — compute wait time and sleep outside the lock
            # so other keys are not blocked.
            wait = (1.0 - tokens) / self._rate
            self._buckets[bucket_key] = (tokens, last_time)

        # Sleep outside the lock so other acquire() calls for different keys
        # can proceed concurrently.
        logger.debug(
            "rate_limiter acquire key=%r sleeping %.3fs", bucket_key, wait
        )
        await asyncio.sleep(wait)

        # Re-enter to consume the token that should now be available.
        async with lock:
            tokens, last_time = self._buckets.get(
                bucket_key, (float(self._burst), time.monotonic())
            )
            now = time.monotonic()
            elapsed = now - last_time
            tokens = min(float(self._burst), tokens + elapsed * self._rate)
            last_time = now
            tokens = max(0.0, tokens - 1.0)
            self._buckets[bucket_key] = (tokens, last_time)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_or_create_lock(self, key: str) -> asyncio.Lock:
        """Return (creating if absent) the asyncio.Lock for *key*."""
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]
