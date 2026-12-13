"""Head 3 -- the network sniffer: a site's private API inferred from its own client.

Responsible for
---------------
* Attaching to a Playwright page or browser context and pairing every observed
  request with its response (``attach`` / ``attach_context`` ->
  ``_handle_request`` / ``_handle_response``), into a bounded
  ``deque(maxlen=max_calls)`` guarded by one ``asyncio.Lock``.
* Accumulating a per-endpoint schema across REPEATED observations
  (``_EndpointAccumulator``): a field present in every sample is required, a
  field present in only some is widened to optional (``"type?"`` for scalars,
  ``{"__optional": True, "__schema": ...}`` for objects).
* Templatising concrete ids out of observed paths BEFORE the ``(method, path)``
  dedup key is computed (``/items/482`` -> ``/items/{item_id}``), so one logical
  endpoint collapses to one reusable capability whose id is an ordinary input
  parameter rather than being baked into ``meta.url`` forever.
* Filtering the traffic down to what could plausibly be a capability
  (``_is_actionable_endpoint``) and emitting ``api_call`` tool descriptors
  (``to_api_tools``) and canonical capability IR (``compile_capabilities``).
* Scrubbing every sensitive header value to ``"[SCRUBBED]"`` at CAPTURE time.

Deliberately NOT
----------------
* It does not drive the browser. It only listens; something else must make the
  page do the work whose traffic is worth observing.
* It does not call any endpoint it discovers, and it does not rank, budget or
  name the resulting catalog -- Head 4 does that.
* It does not retain credentials. ``extract_credentials`` and
  ``store_credentials_in_vault`` are no-ops unless ``config.authorized_use`` is
  true, and even when enabled they cannot recover a secret (see the invariant).
* ``_is_actionable_endpoint`` is a DENYLIST on purpose, never an allowlist. The
  tempting generic rule -- drop anything whose response was not JSON -- would
  have dropped the single real endpoint in the measured LinkedIn sample, which
  serves an HTML fragment. A spurious tool costs token budget; a dropped real
  tool costs capability. When unsure, keep it.

The invariant a maintainer would otherwise break
------------------------------------------------
Scrubbing happens at CAPTURE, in ``_handle_request``/``_handle_response`` via
``_scrub_headers`` -- not at read time. So ``extract_credentials()`` returns the
literal string ``"[SCRUBBED]"`` for every sensitive header even when
``authorized_use=True``: the flag gates whether the method RUNS, never whether
real values exist to return. The method is a structural signal (which header
NAMES were present), and ``store_credentials_in_vault`` therefore writes
placeholders into Head 6. Anyone "fixing" the flag without moving the scrub
point will conclude the vault path is working when it is storing nothing.

MASTERGUIDE drift
-----------------
MASTERGUIDE section 10 says the recognisers cover "UUIDs, Mongo ObjectIds, and
numeric segments" -- accurate for ``_looks_session_specific``. It does not
mention the actionability denylist, which is what decides whether a sniffed
endpoint becomes a tool at all.
"""

import json
import logging
import inspect
import re
import urllib.parse
from collections import deque
from typing import Any, Dict, List, Optional, Set, Tuple
import asyncio

from ..capabilities import normalize_output_schema, tools_to_capabilities

logger = logging.getLogger("hydra_aci.heads.head3")

REDACTED_BODY = "[REDACTED]"


# ---------------------------------------------------------------------------
# Path templatization -- route params vs session-specific values
# ---------------------------------------------------------------------------
#
# Observed URLs bake concrete resource identifiers into the path
# (``/items/482``, ``/users/6f2c.../orders``). Left as-is, every distinct id
# produces a *different* (method, path) key, so the same logical endpoint
# never gets deduplicated or its schema accumulated across samples, and the
# compiled tool's ``meta.url`` is permanently pinned to whichever id happened
# to be observed first -- useless once that session's data is gone. These
# segments are templatized into named placeholders (``/items/{item_id}``) so
# the endpoint collapses to one reusable capability whose ``input_schema``
# exposes the id as an ordinary parameter (mirrors how H1's OpenAPI parser
# already surfaces declared ``in: path`` parameters -- see
# ``head1_scout.py``'s ``path_params`` handling).

_UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_OBJECT_ID_SEGMENT_RE = re.compile(r"^[0-9a-fA-F]{24}$")
_DIGITS_SEGMENT_RE = re.compile(r"^\d+$")
_IDENTIFIER_SEGMENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


def _looks_session_specific(segment: str) -> bool:
    """True when a path segment looks like a concrete resource id rather
    than a stable route component (e.g. numeric ids, UUIDs, Mongo ObjectIds).
    """
    if not segment:
        return False
    return bool(
        _DIGITS_SEGMENT_RE.match(segment)
        or _UUID_SEGMENT_RE.match(segment)
        or _OBJECT_ID_SEGMENT_RE.match(segment)
    )


def _singularize(word: str) -> str:
    """Best-effort singularization for naming a path param after its parent
    segment (``"items"`` -> ``"item"``). Not linguistically exhaustive --
    just enough to produce readable, stable parameter names."""
    if len(word) > 3 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 1 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _templatize_path(path: str) -> Tuple[str, List[str]]:
    """Replace session-specific path segments with named placeholders.

    Returns ``(templated_path, path_param_names)``. ``templated_path`` uses
    ``{name}`` placeholders (the same convention ``ActionExecutor._apply_path_arguments``
    already substitutes at execution time for H1's OpenAPI-derived tools).
    """
    if not path:
        return path, []
    segments = path.split("/")
    templated: List[str] = []
    param_names: List[str] = []
    used_names: Set[str] = set()
    for idx, segment in enumerate(segments):
        if not _looks_session_specific(segment):
            templated.append(segment)
            continue
        prev = segments[idx - 1] if idx > 0 else ""
        if prev and _IDENTIFIER_SEGMENT_RE.match(prev):
            base = _singularize(prev.replace("-", "_")) + "_id"
        else:
            base = "id"
        name = base
        suffix = 2
        while name in used_names:
            name = f"{base}{suffix}"
            suffix += 1
        used_names.add(name)
        param_names.append(name)
        templated.append("{" + name + "}")
    return "/".join(templated), param_names


# --------------------------------------------------------------------------
# Actionability filter for sniffed traffic
# --------------------------------------------------------------------------
# A sniffed XHR is not automatically a capability. Measured on a live LinkedIn
# job-search mount: 76 endpoints sniffed, exactly ONE useful
# (/jobs-guest/jobs/api/jobPosting/...). The rest were static JS/CSS bundles,
# image-CDN HEADs and trackers -- and offering them had three real costs:
# a 45-junk-vs-16-real tool menu, Head 4 dropping 11 tools at its token budget to
# fit the noise, and `route_plan.primary` selecting a telemetry POST as the primary
# capability for a job-search goal.
#
# A DENYLIST, not an allowlist: the tempting generic rule (drop anything whose
# response was non-json) would also drop that one real endpoint, which serves an
# HTML fragment. A spurious tool costs token budget; a dropped real tool costs
# capability. When unsure, keep it.
#
# Kept vendor-agnostic on purpose -- these are shapes, not sites. The static-host
# PREFIX rule is what removes the ~55 `static.licdn.com/aero-v1/...` bundles without
# naming LinkedIn anywhere, and it generalises to every `static./cdn./assets.` host.
_STATIC_HOST_PREFIXES = (
    "static.", "cdn.", "cdn-", "assets.", "asset.", "media.", "img.", "images.",
    "fonts.", "static-", "s.",
)
# Third-party analytics/ad platforms: a request here is never a site capability.
_TRACKER_HOSTS = (
    "google-analytics.com", "googletagmanager.com", "doubleclick.net",
    "demdex.net", "segment.io", "segment.com", "mixpanel.com", "amplitude.com",
    "sentry.io", "datadoghq.com", "newrelic.com", "nr-data.net", "hotjar.com",
    "facebook.com/tr", "bat.bing.com", "clarity.ms", "optimizely.com",
    "branch.io", "adsrvr.org", "scorecardresearch.com",
)
# Telemetry/instrumentation path vocabulary. Deliberately excludes bare "/events"
# and "/log" -- those are plausible real resources (an events listing, a log
# viewer), and dropping a real API is the costlier mistake.
_TELEMETRY_PATH_MARKERS = (
    "/track", "/tracking", "/collect", "/beacon", "/telemetry", "/analytics",
    "/metrics", "/ingraphs", "/pixel", "/gsi/status", "/csp-report", "/rum",
    "/gtm.js", "/logging", "/diagnostics", "/heartbeat",
)
# "/ping" was here and is deliberately NOT: it is genuinely ambiguous (liveness probe
# vs. an innocent path), and the rule above this file's own principle -- when unsure,
# keep it -- applies to me as much as to a site. It also broke a real existing test
# that used /ping incidentally, which is the cheap version of the same warning.
# Static payloads: a bundle or an image is content, never a callable capability.
_STATIC_PATH_SUFFIXES = (
    ".js", ".mjs", ".css", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".webp", ".avif", ".ico", ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".webm",
)


def _is_actionable_endpoint(method: str, url: str) -> bool:
    """False when a sniffed request cannot be a useful capability.

    Never raises: an unparseable URL is kept, because silently dropping a real
    endpoint is the expensive direction.
    """
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.netloc or "").lower()
        path = (parsed.path or "").lower()
    except Exception:  # pragma: no cover - defensive
        return True

    # HEAD carries no body by definition, so it cannot return data. Every HEAD in
    # the LinkedIn sample was an image-CDN or asset preflight.
    if method.upper() == "HEAD":
        return False
    bare_host = host.split(":")[0]
    if any(bare_host.startswith(p) for p in _STATIC_HOST_PREFIXES):
        return False
    host_and_path = f"{bare_host}{path}"
    if any(t in host_and_path for t in _TRACKER_HOSTS):
        return False
    if any(m in path for m in _TELEMETRY_PATH_MARKERS):
        return False
    if path.endswith(_STATIC_PATH_SUFFIXES):
        return False
    return True


def _confidence_from_sample_count(sample_count: int) -> float:
    """Map the number of independent observations of an endpoint to a
    confidence score. A single sample is a plausible-but-unconfirmed shape;
    each additional sample that merges cleanly raises confidence, saturating
    well below 1.0 -- inference from live traffic is never a guarantee."""
    if sample_count <= 0:
        return 0.5
    return min(0.95, 0.55 + 0.1 * (sample_count - 1))


# ---------------------------------------------------------------------------
# Schema merging helpers
# ---------------------------------------------------------------------------

def _merge_type(t1: Any, t2: Any) -> Any:
    """Merge two inferred type tokens.  Returns the 'widest' consistent type.

    Rules
    -----
    - Identical types → keep as-is.
    - Both dicts → recurse field-by-field (union of keys).
    - Both lists → merge element schemas.
    - One is None / "NoneType" → return the non-None type (nullable widening).
    - Otherwise (type conflict) → return "any".
    """
    if t1 == t2:
        return t1
    # Handle nullable widening
    if t1 in (None, "NoneType"):
        return t2
    if t2 in (None, "NoneType"):
        return t1
    if isinstance(t1, dict) and isinstance(t2, dict):
        return _merge_dict_schemas(t1, t2)
    if isinstance(t1, list) and isinstance(t2, list):
        if not t1:
            return t2
        if not t2:
            return t1
        return [_merge_type(t1[0], t2[0])]
    # Type conflict → widen to "any"
    return "any"


def _merge_dict_schemas(s1: Dict[str, Any], s2: Dict[str, Any]) -> Dict[str, Any]:
    """Union of two dict schemas; keys present in only one side are marked optional."""
    merged: Dict[str, Any] = {}
    all_keys: Set[str] = set(s1) | set(s2)
    for k in all_keys:
        if k in s1 and k in s2:
            merged[k] = _merge_type(s1[k], s2[k])
        elif k in s1:
            # Present in s1 only → optional field
            merged[k] = _wrap_optional(s1[k])
        else:
            merged[k] = _wrap_optional(s2[k])
    return merged


def _wrap_optional(schema: Any) -> Any:
    """Mark a schema node as optional (may be absent in some samples).

    We represent this as ``{"__optional": True, "__schema": <schema>}`` when
    the inner schema is itself a dict, or as a plain string ``"<type>?"`` for
    scalar type tokens.  Callers that don't understand the ``__optional`` key
    just see a dict — still valid JSON-Schema-compatible data.
    """
    if isinstance(schema, str):
        return schema + "?" if not schema.endswith("?") else schema
    if isinstance(schema, dict):
        return {"__optional": True, "__schema": schema}
    if isinstance(schema, list):
        return {"__optional": True, "__schema": schema}
    return schema


def _infer_schema_single(data: Any) -> Any:
    """Infer a type schema from a *single* JSON value (recursive)."""
    if isinstance(data, dict):
        return {k: _infer_schema_single(v) for k, v in data.items()}
    if isinstance(data, list):
        if not data:
            return []
        # Merge schemas of all list elements for richer array inference
        schema = _infer_schema_single(data[0])
        for item in data[1:]:
            schema = _merge_type(schema, _infer_schema_single(item))
        return [schema]
    return type(data).__name__


def _parse_post_data(post_data: Optional[str]) -> Optional[Any]:
    """Parse JSON post_data string; return None on failure."""
    if not post_data:
        return None
    try:
        return json.loads(post_data)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Per-endpoint schema accumulator
# ---------------------------------------------------------------------------

class _EndpointAccumulator:
    """Accumulates inferred schemas for a single (method, path) endpoint.

    On each new observation the request-body and response-body schemas are
    merged with previously seen schemas so that:

    * Fields observed in every sample are marked required.
    * Fields observed in only *some* samples are marked optional.
    * Array element schemas are widened across all observed items.
    """

    __slots__ = ("method", "path", "request_schema", "response_schema", "sample_count",
                 "request_samples", "response_samples")

    def __init__(self, method: str, path: str):
        self.method = method
        self.path = path
        self.request_schema: Optional[Any] = None
        self.response_schema: Optional[Any] = None
        self.sample_count: int = 0
        # Keep raw sample schemas for optional-field detection
        self.request_samples: List[Any] = []
        self.response_samples: List[Any] = []

    def add_observation(
        self,
        request_schema: Optional[Any],
        response_schema: Optional[Any],
    ) -> None:
        self.sample_count += 1

        if request_schema is not None:
            self.request_samples.append(request_schema)
            if self.request_schema is None:
                self.request_schema = request_schema
            else:
                self.request_schema = _merge_type(self.request_schema, request_schema)

        if response_schema is not None:
            self.response_samples.append(response_schema)
            if self.response_schema is None:
                self.response_schema = response_schema
            else:
                self.response_schema = _merge_type(self.response_schema, response_schema)

    def required_request_fields(self) -> Set[str]:
        """Return set of request body field names seen in ALL samples."""
        if not self.request_samples:
            return set()
        if len(self.request_samples) == 1:
            s = self.request_samples[0]
            return set(s.keys()) if isinstance(s, dict) else set()
        # Fields present in every sample
        common: Optional[Set[str]] = None
        for s in self.request_samples:
            if not isinstance(s, dict):
                return set()
            keys = set(s.keys())
            common = keys if common is None else common & keys
        return common or set()


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------

class NetworkSniffer:
    """Head 3 — API-schema inference from live XHR/fetch traffic.

    This head intercepts network requests and responses made by the browser
    and infers OpenAI-compatible tool schemas from the observed API surface.
    All sensitive headers (Authorization, Cookie, etc.) are scrubbed with the
    placeholder "[SCRUBBED]" before being stored; raw credential values are
    NEVER retained in memory.

    Credential capture is DISABLED by default.  To enable the opt-in capture
    path (``extract_credentials`` / ``store_credentials_in_vault``) the caller
    must supply a ``HydraConfig`` instance with ``authorized_use=True``.
    Without that flag both methods are no-ops and emit a warning.  This
    behaviour is governed by the Hydra Acceptable-Use Policy (AUP).

    Multi-sample inference
    ----------------------
    Each time a response is paired with a request the (method, path) key is
    looked up in ``_accumulators``.  Schemas from the new observation are
    merged with previously seen schemas using a union strategy: fields that
    appear in every sample are required; fields seen in only some samples are
    marked optional (``"type?"`` for scalars, ``{"__optional": True,
    "__schema": ...}`` for objects).  This mirrors the mitmproxy2swagger /
    Akto approach of building a richer schema with repeated traffic.
    """

    def __init__(self, max_calls: int = 1000, config=None):
        """Initialise the sniffer.

        Parameters
        ----------
        max_calls:
            Upper bound on the number of intercepted calls kept in memory.
            Uses a ``collections.deque(maxlen=max_calls)`` for O(1) eviction.
        config:
            Optional ``HydraConfig`` instance.  When *None* credential capture
            is treated as disabled (``authorized_use`` defaults to ``False``).
        """
        self.max_calls = max_calls
        self._config = config
        # O(1) bounded buffer (replaces list + pop(0))
        self.intercepted_calls: deque = deque(maxlen=max_calls)
        # Per-endpoint accumulated schemas: key → (method, path)
        self._accumulators: Dict[Tuple[str, str], _EndpointAccumulator] = {}
        # Async lock to guard both the deque and the accumulator dict
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Playwright event hooks
    # ------------------------------------------------------------------

    def attach(self, page):
        """Attaches request and response sniffer listeners.

        Per plan.md Section 2A.4 (Playwright: "Install BrowserContext.route
        egress guards before creating the first page ... Replace H3's
        URL/method stack pairing with context request, response,
        requestfinished, and requestfailed events correlated through the
        actual request object"), when *page* exposes a genuine Playwright
        ``BrowserContext`` this transparently upgrades to a context-wide
        subscription via :meth:`attach_context` -- so traffic from every
        page, popup, and new tab sharing that context is observed, not just
        this one ``page``. The upgrade is verified with an ``isinstance``
        check against the real Playwright type (never plain duck-typing),
        so a bare test double or ``unittest.mock.Mock`` (whose attribute
        access auto-vivifies a truthy, callable-looking ``.context.on``)
        never triggers it -- this keeps every existing page-scoped test and
        caller byte-for-byte unchanged; only a real browser session is
        upgraded.
        """
        context = getattr(page, "context", None)
        if self._is_real_browser_context(context):
            self.attach_context(context)
            return
        logger.info("Head 3: Attaching Network Sniffer to page...")
        self._consume_listener_result(page.on("request", self._handle_request))
        self._consume_listener_result(page.on("response", self._handle_response))

    def attach_context(self, context):
        """Attach at ``BrowserContext`` level for context-wide capture.

        Real Playwright ``BrowserContext`` objects emit ``"request"``/
        ``"response"`` events for every page (including popups and new tabs)
        created under them, carrying the identical event shape as the
        page-level events -- so the same handlers can be reused unchanged.
        This is the explicit primitive; :meth:`attach` calls it automatically
        once it confirms *context* is a real Playwright context.
        """
        logger.info("Head 3: Attaching Network Sniffer to browser context (context-wide capture)...")
        self._consume_listener_result(context.on("request", self._handle_request))
        self._consume_listener_result(context.on("response", self._handle_response))

    @staticmethod
    def _is_real_browser_context(context: Any) -> bool:
        """True only for a genuine ``playwright.async_api.BrowserContext``.

        Deliberately an ``isinstance`` check (never duck-typing on
        ``hasattr(context, "on")``): ``unittest.mock.Mock``/``MagicMock``
        auto-vivify any attribute access, so a bare mocked ``page`` would
        otherwise look exactly like it has a usable context and silently
        change which object every existing mock-based sniffer test asserts
        listeners were registered on. The Playwright import is local/lazy so
        importing this module never pulls in Playwright for a structured-
        only (API/MCP) task that never touches a browser.
        """
        if context is None:
            return False
        try:
            from playwright.async_api import BrowserContext as _PlaywrightBrowserContext
        except Exception:
            return False
        return isinstance(context, _PlaywrightBrowserContext)

    @staticmethod
    def _consume_listener_result(result: Any) -> None:
        """Consume awaitable listener-registration results from async test doubles."""
        if not inspect.isawaitable(result):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            async def consume() -> None:
                await result

            asyncio.run(consume())
        else:
            asyncio.ensure_future(result, loop=loop)

    async def _handle_request(self, request):
        """Logs and filters outgoing XHR/fetch calls."""
        if request.resource_type in ["xhr", "fetch"]:
            # Playwright's ``request.post_data`` decodes the body as utf-8 with
            # NO error handling, so a BINARY POST body (protobuf / gzip /
            # telemetry -- common on heavy anti-bot pages) raises
            # UnicodeDecodeError. A binary body is never an inferable JSON
            # schema, so treat a decode failure (or any read error) as "no
            # textual body" instead of letting it crash the request handler --
            # which dropped the whole request from the sniff and spammed the
            # event loop with UnicodeDecodeError tracebacks.
            try:
                post_data = request.post_data
            except Exception:  # noqa: BLE001 - UnicodeDecodeError on binary bodies; never crash sniffing
                post_data = None
            parsed_url = urllib.parse.urlparse(request.url)

            headers = dict(request.headers)
            scrubbed_headers = self._scrub_headers(headers)
            parsed_body = _parse_post_data(post_data)
            request_body_schema = (
                _infer_schema_single(parsed_body)
                if parsed_body is not None
                else None
            )

            call_info = {
                "url": request.url,
                "path": parsed_url.path,
                "method": request.method,
                "headers": scrubbed_headers,
                "post_data": REDACTED_BODY if post_data else None,
                "request_body_schema": request_body_schema,
                "response": None,
                # Internal-only: the actual Playwright request object, kept
                # solely so _handle_response can correlate by identity (see
                # its docstring). Never exposed externally -- stripped by
                # get_endpoints() and never read by to_api_tools().
                "_request_obj": request,
            }

            async with self._lock:
                # Deduplication: skip only if THIS EXACT request object was
                # already recorded (e.g. a page/context attached twice
                # delivering the same underlying browser request event
                # through two listener registrations). Matching by identity
                # -- not by (url, method, pending) text -- is required once
                # attach_context() observes multiple pages/popups at once
                # (plan.md Section 2A.4): two DIFFERENT pages issuing the
                # identical (method, url) concurrently are two distinct real
                # requests, not duplicates, and must both be recorded.
                is_duplicate = any(
                    c.get("_request_obj") is request for c in self.intercepted_calls
                )
                if not is_duplicate:
                    self.intercepted_calls.append(call_info)
                    logger.debug(
                        "Head 3: Intercepted request %s %s",
                        request.method,
                        request.url,
                    )

    def _match_pending_call(
        self, request: Any, response: Any
    ) -> Optional[Dict[str, Any]]:
        """Find the pending ``call_info`` entry *response* belongs to.

        Two passes, in order:

        1. Identity correlation: a call recorded via ``_handle_request``
           carries the exact request object on ``_request_obj``
           (``call["_request_obj"] is request``). This is authoritative and
           tried first -- required once :meth:`attach_context` observes
           multiple pages sharing one ``BrowserContext`` concurrently
           (plan.md Section 2A.4): two different pages/popups issuing the
           identical (method, url) at the same time is then an ordinary
           occurrence, and text matching alone cannot tell them apart.
        2. Legacy fallback: the original "most-recent pending call with the
           same (url, method)" text match, used only when no call's
           recorded request object matches -- e.g. calls injected directly
           into ``intercepted_calls`` by tests, or a *response.request*
           double that is not the identical object handed to
           ``_handle_request`` (both shapes exercised by pre-existing
           tests). Preserves that behavior unchanged.
        """
        for call in reversed(list(self.intercepted_calls)):
            if call.get("response") is None and call.get("_request_obj") is request:
                return call
        for call in reversed(list(self.intercepted_calls)):
            if (
                call.get("response") is None
                and call.get("url") == response.url
                and call.get("method") == response.request.method
            ):
                return call
        return None

    async def _handle_response(self, response):
        """Pairs responses with intercepted calls and infers schemas.

        See :meth:`_match_pending_call` for the matching strategy.
        """
        request = response.request
        if request.resource_type not in ["xhr", "fetch"]:
            return

        async with self._lock:
            call = self._match_pending_call(request, response)
            if call is None:
                return

            try:
                content_type = response.headers.get("content-type", "")
                if "application/json" in content_type:
                    body = await response.json()
                    scrubbed_headers = self._scrub_headers(
                        dict(response.headers)
                    )
                    response_schema = self.infer_schema(body)
                    call["response"] = {
                        "status": response.status,
                        "body_schema": response_schema,
                        "headers": scrubbed_headers,
                    }
                    logger.info(
                        "Head 3: Intercepted and parsed JSON response for %s",
                        response.url,
                    )
                else:
                    call["response"] = {
                        "status": response.status,
                        "body_schema": "non-json",
                        "headers": self._scrub_headers(
                            dict(response.headers)
                        ),
                    }
                    response_schema = None

                # ---- multi-sample accumulation -----------------
                method = call["method"].upper()
                path = call["path"]
                key: Tuple[str, str] = (method, path)

                # Infer REQUEST body schema from post_data
                req_schema: Optional[Any] = None
                if method in ("POST", "PUT", "PATCH"):
                    req_schema = call.get("request_body_schema")
                    if req_schema is None:
                        parsed_body = _parse_post_data(call.get("post_data"))
                        if parsed_body is not None:
                            req_schema = _infer_schema_single(parsed_body)

                resp_schema_val = (
                    call["response"].get("body_schema")
                    if isinstance(call.get("response"), dict)
                    else None
                )
                if resp_schema_val == "non-json":
                    resp_schema_val = None

                if key not in self._accumulators:
                    self._accumulators[key] = _EndpointAccumulator(
                        method, path
                    )
                self._accumulators[key].add_observation(
                    req_schema, resp_schema_val
                )

            except Exception as e:
                logger.debug(
                    "Could not parse response JSON for %s: %s",
                    response.url,
                    e,
                )
                call["response"] = {
                    "status": response.status,
                    "error": "parse_failed",
                }

    # ------------------------------------------------------------------
    # Header scrubbing
    # ------------------------------------------------------------------

    SENSITIVE_KEYS: Set[str] = {
        "authorization",
        "cookie",
        "x-api-key",
        "set-cookie",
        "token",
        "session",
    }

    def _scrub_headers(self, headers: Dict[str, str]) -> Dict[str, str]:
        """Scrubs sensitive headers."""
        return {
            k: ("[SCRUBBED]" if k.lower() in self.SENSITIVE_KEYS else v)
            for k, v in headers.items()
        }

    # ------------------------------------------------------------------
    # Authorization gating
    # ------------------------------------------------------------------

    def _is_authorized(self) -> bool:
        """Return True when the owning config has authorized_use enabled."""
        if self._config is None:
            return False
        return bool(getattr(self._config, "authorized_use", False))

    def extract_credentials(self) -> Dict[str, Dict[str, str]]:
        """Attempt to extract sensitive header values from intercepted calls.

        .. warning::
            Because all headers are scrubbed with the ``[SCRUBBED]`` placeholder
            at capture time (see :py:meth:`_scrub_headers`), the values returned
            here will be ``"[SCRUBBED]"`` — not the original credential strings.
            This method is therefore only useful as a structural signal (which
            header names were present), not for recovering actual credentials.

        This method is a **no-op by default**.  Credential capture is governed
        by the Hydra Acceptable-Use Policy (AUP).  Unless the owning
        ``HydraConfig`` has ``authorized_use=True`` this method logs a warning
        and returns an empty result.
        """
        if not self._is_authorized():
            logger.warning(
                "Head 3: extract_credentials() called but credential capture is "
                "disabled. Set authorized_use=True in HydraConfig (requires "
                "HYDRA_AUTHORIZED_USE=1 and acceptance of the AUP) to enable "
                "this path."
            )
            return {"session_id_headers": {}}

        session_id_headers: Dict[str, str] = {}
        for call in self.intercepted_calls:
            raw_headers: Optional[Dict[str, str]] = None
            if call.get("headers"):
                raw_headers = call["headers"]
            if raw_headers is None:
                resp = call.get("response")
                if isinstance(resp, dict) and "headers" in resp:
                    raw_headers = resp["headers"]
            if raw_headers is None:
                continue
            for k, v in raw_headers.items():
                if k.lower() in self.SENSITIVE_KEYS:
                    session_id_headers[k] = v
        return {"session_id_headers": session_id_headers}

    def store_credentials_in_vault(self, session_id: str, vault) -> None:
        """Forward extracted sensitive headers to the Vault for secure storage.

        This method is a **no-op by default**.  Unless the owning
        ``HydraConfig`` has ``authorized_use=True``, ``vault.set_secret`` will
        NOT be called and a warning will be logged indicating that credential
        capture is disabled and governed by the Hydra AUP.
        """
        if not self._is_authorized():
            logger.warning(
                "Head 3: store_credentials_in_vault() called but credential "
                "capture is disabled. Set authorized_use=True in HydraConfig "
                "(requires HYDRA_AUTHORIZED_USE=1 and acceptance of the AUP) "
                "to enable this path. vault.set_secret will NOT be called."
            )
            return
        creds = self.extract_credentials()
        for header_name, value in creds.get("session_id_headers", {}).items():
            vault.set_secret(f"{session_id}_header_{header_name}", value)

    # ------------------------------------------------------------------
    # Schema inference (public API)
    # ------------------------------------------------------------------

    def infer_schema(self, data: Any) -> Any:
        """Recursively infer type schemas from a JSON payload.

        For lists, schemas are merged across **all** elements (not just
        ``data[0]``) so that heterogeneous arrays produce a widened schema.
        See :py:func:`_infer_schema_single` for the merging logic.
        """
        return _infer_schema_single(data)

    def merge_schemas(self, s1: Any, s2: Any) -> Any:
        """Merge two previously inferred schemas (public helper).

        Useful for callers that accumulate schemas externally.
        """
        return _merge_type(s1, s2)

    # ------------------------------------------------------------------
    # Accumulator-aware endpoint views
    # ------------------------------------------------------------------

    def get_endpoints(self) -> List[Dict[str, Any]]:
        """Returns all documented endpoints from sniffed traffic."""
        endpoints: List[Dict[str, Any]] = []
        for call in self.intercepted_calls:
            safe_call = dict(call)
            # Internal-only correlation handle (see _handle_request); never
            # expose the raw Playwright request object externally.
            safe_call.pop("_request_obj", None)
            if safe_call.get("post_data"):
                safe_call["post_data"] = REDACTED_BODY
            if "request_body_schema" not in safe_call:
                parsed_body = _parse_post_data(call.get("post_data"))
                if parsed_body is not None:
                    safe_call["request_body_schema"] = _infer_schema_single(parsed_body)
            response = safe_call.get("response")
            if isinstance(response, dict):
                safe_call["response"] = dict(response)
            endpoints.append(safe_call)
        return endpoints

    def get_accumulated_schema(
        self, method: str, path: str
    ) -> Optional[Dict[str, Any]]:
        """Return the merged request/response schema for (method, path).

        Returns a dict with keys ``request_schema``, ``response_schema``,
        ``sample_count``, and ``required_request_fields``, or *None* if the
        endpoint has not been observed.
        """
        key = (method.upper(), path)
        acc = self._accumulators.get(key)
        if acc is None:
            return None
        return {
            "request_schema": acc.request_schema,
            "response_schema": acc.response_schema,
            "sample_count": acc.sample_count,
            "required_request_fields": list(acc.required_request_fields()),
        }

    def get_all_accumulated_schemas(self) -> Dict[str, Dict[str, Any]]:
        """Return merged schemas for every observed endpoint.

        Keys are ``"METHOD:path"`` strings.
        """
        result: Dict[str, Dict[str, Any]] = {}
        for (method, path), acc in self._accumulators.items():
            result[f"{method}:{path}"] = {
                "request_schema": acc.request_schema,
                "response_schema": acc.response_schema,
                "sample_count": acc.sample_count,
                "required_request_fields": list(acc.required_request_fields()),
            }
        return result

    # ------------------------------------------------------------------
    # Tool-schema generation (fixes REQUEST vs RESPONSE bug)
    # ------------------------------------------------------------------

    def to_api_tools(self) -> List[Dict[str, Any]]:
        """Convert intercepted calls into api_call tool schemas for Head 4.

        Bug fixed (kept from the original P3 fix)
        ------------------------------------------
        Request body parameters are read from ``post_data`` (never from the
        response body) -- the response schema is surfaced separately as both
        ``meta.response_schema`` (legacy sketch) and a top-level
        ``output_schema`` (JSON Schema, via :func:`normalize_output_schema`)
        and never mixed into the input parameters.

        Route params vs session-specific values
        ----------------------------------------
        Concrete resource identifiers embedded in the path (numeric ids,
        UUIDs, Mongo ObjectIds) are templatized into named placeholders
        (``/items/{item_id}``) via :func:`_templatize_path` *before* the
        (method, path) dedup key is computed. This means:

        * The same logical endpoint observed with different literal ids
          collapses into one reusable capability instead of one-per-id.
        * The id becomes an ordinary (required) input parameter rather than
          being permanently baked into ``meta.url``.
        * Request/response schemas and sample counts are merged across every
          :class:`_EndpointAccumulator` entry whose templatized path matches,
          so confidence reflects the *endpoint's* total observation count,
          not just whichever literal-id call happened to be seen first.
        """
        # Group accumulators (keyed by raw, literal path) by their
        # templatized (method, path) so samples for /items/1, /items/2, ...
        # all contribute to the same endpoint.
        template_groups: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
        for acc_method, raw_path in self._accumulators:
            templated_path, _ = _templatize_path(raw_path)
            template_groups.setdefault((acc_method, templated_path), []).append(
                (acc_method, raw_path)
            )

        tools: List[Dict[str, Any]] = []
        seen: set = set()

        for call in self.intercepted_calls:
            resp = call.get("response")
            if not resp:
                continue

            url = call.get("url", "")
            method = call.get("method", "GET").upper()
            if not _is_actionable_endpoint(method, url):
                continue
            raw_path = call.get("path", urllib.parse.urlparse(url).path)
            templated_path, path_param_names = _templatize_path(raw_path)

            key = f"{method}:{templated_path}"
            if key in seen:
                continue
            seen.add(key)

            parsed = urllib.parse.urlparse(url)
            properties: Dict[str, Any] = {}
            required: List[str] = []

            # --- Path parameters (session-specific segments templatized) --
            for param_name in path_param_names:
                properties[param_name] = {
                    "type": "string",
                    "description": f"Path parameter {param_name}",
                }
                required.append(param_name)

            # --- Auth-shaped header names (Task 8: fix header_params always
            # being [] so a probe-promoted capability can declare it needs
            # bound auth). Only NAMES are ever surfaced here -- values are
            # scrubbed to "[SCRUBBED]" at capture time (_scrub_headers) and
            # never retained; binding a real credential to one of these names
            # is the caller's job (see hydra_aci.probe's H6 opaque-handle
            # seam), never this method's.
            header_param_names: List[str] = []
            for other_call in self.intercepted_calls:
                if other_call.get("method", "GET").upper() != method:
                    continue
                other_path = other_call.get(
                    "path", urllib.parse.urlparse(other_call.get("url", "")).path
                )
                if _templatize_path(other_path)[0] != templated_path:
                    continue
                for header_name in auth_header_names(other_call.get("headers")):
                    if header_name not in header_param_names:
                        header_param_names.append(header_name)

            # --- Query parameters -------------------------------------------
            # Union query param names across every observed call that maps to
            # this templated endpoint (different resource ids may have been
            # queried with different filters); keep first-seen defaults.
            query_param_names: List[str] = []
            query_defaults: Dict[str, Any] = {}
            for other_call in self.intercepted_calls:
                if other_call.get("method", "GET").upper() != method:
                    continue
                other_path = other_call.get(
                    "path", urllib.parse.urlparse(other_call.get("url", "")).path
                )
                if _templatize_path(other_path)[0] != templated_path:
                    continue
                other_parsed = urllib.parse.urlparse(other_call.get("url", ""))
                other_query = urllib.parse.parse_qs(other_parsed.query, keep_blank_values=True)
                for param_name, values in other_query.items():
                    if param_name in query_param_names:
                        continue
                    query_param_names.append(param_name)
                    query_defaults[param_name] = values[0] if len(values) == 1 else values
            for param_name in query_param_names:
                properties[param_name] = {
                    "type": "string",
                    "description": f"Query parameter {param_name}",
                }

            # --- Request/response schema: merged across every accumulator --
            # that belongs to this templated endpoint (see template_groups).
            group_keys = template_groups.get((method, templated_path)) or [(method, raw_path)]
            merged_request_schema: Optional[Any] = None
            merged_response_schema: Optional[Any] = None
            merged_required: Optional[Set[str]] = None
            sample_count = 0
            for group_key in group_keys:
                acc = self._accumulators.get(group_key)
                if acc is None:
                    continue
                sample_count += acc.sample_count
                if acc.request_schema is not None:
                    merged_request_schema = (
                        acc.request_schema
                        if merged_request_schema is None
                        else _merge_type(merged_request_schema, acc.request_schema)
                    )
                    req_fields = acc.required_request_fields()
                    merged_required = (
                        req_fields if merged_required is None else merged_required & req_fields
                    )
                if acc.response_schema is not None:
                    merged_response_schema = (
                        acc.response_schema
                        if merged_response_schema is None
                        else _merge_type(merged_response_schema, acc.response_schema)
                    )

            # Fallback for calls injected directly into intercepted_calls
            # without ever populating an accumulator.
            if merged_request_schema is None:
                if call.get("request_body_schema") is not None:
                    merged_request_schema = call.get("request_body_schema")
                elif method in ("POST", "PUT", "PATCH"):
                    parsed_body = _parse_post_data(call.get("post_data"))
                    if parsed_body is not None:
                        merged_request_schema = _infer_schema_single(parsed_body)
                if isinstance(merged_request_schema, dict):
                    merged_required = set(merged_request_schema.keys())
            if merged_response_schema is None and isinstance(resp, dict):
                raw_resp_schema = resp.get("body_schema")
                if raw_resp_schema != "non-json":
                    merged_response_schema = raw_resp_schema
            if merged_required is None:
                merged_required = set()
            if sample_count <= 0:
                sample_count = 1

            body_param_names: List[str] = []
            if isinstance(merged_request_schema, dict):
                for field_name, field_schema in merged_request_schema.items():
                    # Determine JSON-schema type string
                    if isinstance(field_schema, str):
                        raw = field_schema.rstrip("?")
                        type_str = (
                            "string" if raw in ("str", "string")
                            else "integer" if raw == "int"
                            else "number" if raw in ("float", "number")
                            else "boolean" if raw in ("bool", "boolean")
                            else "object" if raw == "dict"
                            else "array" if raw in ("list", "array")
                            else raw
                        )
                        is_optional = field_schema.endswith("?")
                    elif isinstance(field_schema, dict) and field_schema.get("__optional"):
                        type_str = "object"
                        is_optional = True
                    elif isinstance(field_schema, dict):
                        type_str = "object"
                        is_optional = field_name not in merged_required
                    elif isinstance(field_schema, list):
                        type_str = "array"
                        is_optional = field_name not in merged_required
                    else:
                        type_str = "string"
                        is_optional = field_name not in merged_required

                    prop_entry: Dict[str, Any] = {
                        "type": type_str,
                        "description": f"Request body field {field_name}",
                    }
                    if not is_optional:
                        required.append(field_name)
                    properties[field_name] = prop_entry
                    body_param_names.append(field_name)

            output_schema = normalize_output_schema(merged_response_schema)
            clean_url = urllib.parse.urlunparse(
                parsed._replace(path=templated_path, query="", fragment="")
            )

            tool_name = (
                f"api_{method.lower()}"
                f"{templated_path.replace('/', '_').replace('-', '_').replace('{', '').replace('}', '').strip('_')}"
            )[:64]

            tool: Dict[str, Any] = {
                "name": tool_name,
                "description": f"API endpoint: {method} {templated_path}",
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
                "confidence": _confidence_from_sample_count(sample_count),
                "meta": {
                    "action": "api_call",
                    "source_head": "H3",
                    "source_type": "observed_xhr",
                    "method": method,
                    "url": clean_url,
                    "query_params": query_param_names,
                    "query_defaults": query_defaults,
                    "path_params": path_param_names,
                    "header_params": header_param_names,
                    "auth_required": bool(header_param_names),
                    "auth_handle": None,
                    "body_params": body_param_names,
                    "response_schema": merged_response_schema,
                    "sample_count": sample_count,
                },
            }
            if output_schema is not None:
                tool["output_schema"] = output_schema
            tools.append(tool)

        return tools

    def compile_capabilities(
        self,
        namespace: str,
        fallback_chain: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Compile sniffer tool descriptors into Hydra's canonical capability IR."""
        api_tools = self.to_api_tools()
        return tools_to_capabilities(
            api_tools or [],
            namespace=namespace,
            fallback_chain=fallback_chain,
        )


def auth_header_names(headers: Optional[Dict[str, str]]) -> List[str]:
    """Return the auth-shaped header *names* present in ``headers``.

    A name is considered auth-shaped when its lowercased form is one of
    :data:`NetworkSniffer.SENSITIVE_KEYS` (``authorization``, ``cookie``,
    ``x-api-key``, ...). Only original-case *names* are returned, sorted for
    determinism -- values are scrubbed to ``"[SCRUBBED]"`` at capture time
    (:meth:`NetworkSniffer._scrub_headers`) and are never inspected or
    returned here. Binding a real credential to one of these names (as an H6
    opaque handle, never inlined) is the caller's responsibility -- see
    ``hydra_aci.probe``'s promotion-candidate auth seam.
    """
    if not headers:
        return []
    return sorted(
        {name for name in headers if str(name).lower() in NetworkSniffer.SENSITIVE_KEYS}
    )

# --- PUBLIC SURFACE ---------------------------------------------------------
#
# THE 100, item 80. `verifier.py` imported `_infer_schema_single` from here, so
# this head could not rename its own helper without breaking the verifier. See
# `head4_schema`'s surface block for why this is an alias rather than a rename.
infer_schema_single = _infer_schema_single

__all__ = [
    "NetworkSniffer",
    "_EndpointAccumulator",
    "infer_schema_single",
]
