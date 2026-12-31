"""The commit guard at the HTTP layer (§12.1.4, §16.6.3, §16.7; report 05 P9, P10).

Why at HTTP: side effects surface in requests, whatever button, script or tool
caused them. A state-changing request leaves only if it matches an intent the
person approved: origin, method, path, bound fields, total, currency and expiry,
with nothing added, and each approved request is sent once. Everything else is
held, and the holder says why so the pause card can show it.

Rules that are not obvious:

* A GET that looks like an action (``?action=delete``, ``/unsubscribe``) is held
  like a write (:func:`~.effects.get_action`).
* A GraphQL query POST to a GraphQL endpoint is a read by specification; a
  mutation or persisted query is not.
* A validated read that posts (a search form) arms a :class:`ReadRequest`; only
  its listed ``vary`` paths may differ.
* Default deny: without an armed intent nothing state-changing passes.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit

from ..netpolicy import is_person_only_url
from ..ports import Clock, ExpectedRequest, GateDecision, OutgoingRequest
from ..schema import constants, json_path_values, parse_json_path, redact_text, url_matches
from .effects import get_action
from .payload import (Unreadable, graphql_operations, graphql_request_operations, leaves, media_type, number,
                      read_body, show_path)
from .payments import carries_payment
from .provenance import TaintLedger
from .urls import UnsafeUrl, Url, parse_url, same_path

__all__ = ["CommitGate", "GuardedRequest", "Held", "Match", "ReadRequest", "carries", "field_kind",
           "is_antiforgery_field", "is_antiforgery_name", "tolerated_param"]

_SAFE = frozenset({"GET", "HEAD", "OPTIONS"})
_LOCAL_SCHEMES = ("data:", "blob:", "about:")
_OVERRIDE_HEADERS = frozenset({"x-http-method-override", "x-http-method", "x-method-override"})
_ANTIFORGERY = re.compile(
    r"^(_?csrf(_?token)?|_?xsrf(_?token)?|x-?csrf-?token|_token|authenticity_token|__requestverificationtoken|"
    r"__viewstate|__viewstategenerator|__eventvalidation|csrfmiddlewaretoken|form_key|form_token|form_build_id|"
    r"_wpnonce|nonce)$",
    re.I,
)
# Cache busters: tolerated only as extra parameters, never in place of approved ones.
_VOLATILE_PARAMS = frozenset({"_", "_t", "_ts", "cachebust", "cachebuster"})
_GRAPHQL_PARAMS = frozenset({"query", "mutation", "operationname", "variables", "extensions", "id", "doc_id",
                             "documentid", "queryid", "hash", "sha256hash"})
_CURRENCY_NAMES = frozenset({"currency", "currency_code", "pricecurrency", "cur"})
_KINDS: tuple[tuple[str, frozenset[str]], ...] = (
    ("a recurring charge", frozenset(
        "recurring recurrence subscription subscribe autorenew autorenewal renew renewal interval frequency "
        "trial installment installments".split())),
    ("an add-on", frozenset(
        "insurance insure protection warranty donation donate tip gratuity gift addon addons upgrade priority "
        "premium bundle extra extras".split())),
    ("a consent", frozenset(
        "newsletter marketing consent optin share sharing terms agree promo promotions thirdparty sms".split())),
    ("a fee", frozenset("fee fees surcharge handling tax taxes".split())),
    ("a currency choice", frozenset("currency dcc".split())),
)


def _words(name: str) -> list[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    words = [w for w in re.split(r"[^a-z0-9]+", spaced.lower()) if w]
    joined = [a + b for a, b in zip(words, words[1:])]  # "auto_renew", "opt_in", "add_on"
    return words + joined


def is_antiforgery_name(name: str) -> bool:
    """A field a site adds to its own form against forgery: new on every read, never the person's."""

    return bool(_ANTIFORGERY.match(name))


def field_kind(name: str) -> str | None:
    """What an unapproved field would add ("a recurring charge", "an add-on", ...)."""

    words = set(_words(name))
    return next((kind for kind, members in _KINDS if words & members), None)


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "none")
    return bool(value)


@dataclass(frozen=True)
class GuardedRequest(ExpectedRequest):
    """An approved write with the limits the guard enforces beyond the port's fields.

    ``body_fields`` are the values the person saw; ``constants`` are other fields
    the form sends unchanged (hidden inputs). An add-on, recurring charge or
    consent can never be a constant: it must be bound, so the card shows it.
    """

    constants: Mapping[str, Any] = field(default_factory=dict)
    total_path: str | None = None
    max_total: float | None = None
    currency: str | None = None
    expires_at: datetime | None = None
    allow_payment: bool = False  # an approved 402 quote


@dataclass(frozen=True)
class ReadRequest(ExpectedRequest):
    """A POST (or action-like GET) a validated read may send, repeatedly."""

    vary: tuple[str, ...] = ()  # JSON paths whose values may be anything
    expires_at: datetime | None = None


@dataclass(frozen=True)
class Held:
    request: OutgoingRequest
    reason: str
    intent_id: str | None = None  # the intent it came closest to
    at: datetime | None = None


@dataclass(frozen=True)
class Match:
    decision: GateDecision
    kind: Literal["safe", "graphql_query", "read", "write", "held"]
    intent_id: str | None = None


class _Mismatch(Exception):
    pass


@dataclass
class _Armed:
    spec: ExpectedRequest
    method: str
    url: Url | None  # None for a read pattern with wildcards
    expected: dict[tuple[str | int, ...], Any]
    vary: tuple[tuple[str | int, ...], ...]
    expires_at: datetime
    used: bool = False


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


def _sent_key(method: str, url: Url) -> tuple[str, str, str]:
    return method, url.origin, unquote(url.path)


def _path_key(path: str) -> tuple[str | int, ...]:
    segments = parse_json_path(path)
    if "*" in segments or not segments:
        raise ValueError(f"an approved field names one concrete path, not {path!r}")
    return segments


def _equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, bool):
        if isinstance(actual, str):
            return actual.lower() in (("true", "on", "1", "yes") if expected else ("false", "off", "0", "no"))
        return actual is expected
    if expected is None:
        return actual is None or actual == ""
    if isinstance(expected, (int, float)):
        found = number(actual)
        return found is not None and found == float(expected)
    if isinstance(expected, str):
        if isinstance(actual, str):
            return actual == expected  # "00123" is not "123"
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and str(actual) == expected
    if isinstance(expected, Mapping):
        return (isinstance(actual, Mapping) and set(actual) == set(expected)
                and all(_equal(v, actual[k]) for k, v in expected.items()))
    if isinstance(expected, (list, tuple)):
        return (isinstance(actual, (list, tuple)) and len(actual) == len(expected)
                and all(_equal(e, a) for e, a in zip(expected, actual)))
    return False


def _show(value: Any) -> str:
    return redact_text(str(value))[:80]


def is_antiforgery_field(path: tuple[str | int, ...], value: Any) -> bool:
    """A token a site adds to its own request: the gate lets it through without an approval."""

    name = next((p for p in reversed(path) if isinstance(p, str)), "")
    return (bool(_ANTIFORGERY.match(name)) and isinstance(value, str) and 8 <= len(value) <= 4096
            and number(value) is None and "@" not in value and redact_text(value) == value)


def _extra_params(expected: Url, actual: Url) -> list[tuple[str, str]] | None:
    """Parameters beyond the approved ones that matter; None if an approved one is missing."""

    remaining = list(actual.query_pairs())
    for pair in expected.query_pairs():
        if pair not in remaining:
            return None
        remaining.remove(pair)
    approved = {k for k, _ in expected.query_pairs()}
    return [(k, v) for k, v in remaining if k in approved or not tolerated_param(k, v)]


def tolerated_param(name: str, value: str) -> bool:
    """A query parameter the gate lets through unapproved: a cache buster or an anti-forgery token."""

    return (name in _VOLATILE_PARAMS and value.isdigit()) or is_antiforgery_field((name,), value)


def carries(url: str, values: Collection[str]) -> bool:
    """Whether ``url`` names one of ``values`` in its path or query; a short one only as a whole part."""

    parts = urlsplit(url)
    whole = {unquote(s).casefold() for s in parts.path.split("/")}
    whole |= {v.casefold() for _, v in parse_qsl(parts.query, keep_blank_values=True)}
    text = unquote_plus(f"{parts.path}?{parts.query}").casefold()
    return any(v.casefold() in whole or (len(v) >= 4 and v.casefold() in text) for v in values)


def _is_graphql_path(url: Url) -> bool:
    return any(s.lower() in ("graphql", "gql", "graphql.json") for s in url.path.split("/"))


# "graphql-gateway", "api-graphql": a POST there passes only when its body is a readable GraphQL query.
_GRAPHQL_SEGMENT = re.compile(r"(?:[a-z0-9]+[-_])?(?:graphql|gql)(?:[-_.][a-z0-9]+)?", re.I)
_WAF_CHALLENGE_HOST = re.compile(r"\.(?:edge\.sdk|token)\.awswaf\.com$")


def _mutates(document: Any) -> bool:
    operations = graphql_operations(document) if isinstance(document, str) else None
    return operations is not None and any(kind != "query" for kind, _ in operations)


def _browser_check(url: Url, headers: Mapping[str, str]) -> bool:
    """A check a page runs on the browser before it is shown, with nothing for a person to do: waiting it out
    (§16.8.1) needs its POSTs, which change nothing of the person's. Cloudflare's goes to the page's own reserved
    ``/cdn-cgi/challenge-platform/`` path; AWS WAF's silent challenge hands in its answer at hosts only AWS
    serves (its puzzle, which a person solves, is on other hosts and stays held)."""

    parts = url.path.split("/")
    if any("%" in p or p in (".", "..") for p in parts):
        return False
    if url.scheme == "https" and _WAF_CHALLENGE_HOST.search(url.host):
        return parts[-1] in ("mp_verify", "verify", "telemetry")
    return parts[:3] == ["", "cdn-cgi", "challenge-platform"] and headers.get("origin") == url.origin


class CommitGate:
    """:class:`hydra_aci.core.ports.RequestGate` (one per task or page)."""

    def __init__(self, *, clock: Clock | None = None, taint: TaintLedger | None = None) -> None:
        self._clock: Any = clock or _SystemClock()
        self.taint = taint
        self._armed: dict[str, list[_Armed]] = {}
        self._sent: dict[str, set[tuple[str, str, str]]] = {}
        self.held: deque[Held] = deque(maxlen=1000)  # a chatty page sends many

    # --- arming ---------------------------------------------------------------

    def expect(self, intent_id: str, requests: Sequence[ExpectedRequest]) -> None:
        """Arm ``intent_id``. Raises ``ValueError`` for a loose or unsafe expectation,
        or for a request this intent has already sent."""

        if not intent_id or not requests:
            raise ValueError("an intent needs an id and at least one expected request")
        now = self._clock.now()
        armed = [self._arm(spec, now) for spec in requests]
        for entry in armed:
            if entry.url is not None and not isinstance(entry.spec, ReadRequest):
                if _sent_key(entry.method, entry.url) in self._sent.get(intent_id, set()):
                    raise ValueError(f"intent {intent_id} already sent this request; a new goal is a new intent")
        self._armed[intent_id] = armed

    def _arm(self, spec: ExpectedRequest, now: datetime) -> _Armed:
        method = spec.method.strip().upper()
        if not re.fullmatch(r"[A-Z]+", method):
            raise ValueError(f"not a method: {spec.method!r}")
        read = isinstance(spec, ReadRequest)
        raw = spec.url_pattern
        authority = raw.split("://", 1)[-1].split("/", 1)[0].split("?", 1)[0]
        if "://" not in raw or "*" in authority or "{" in authority:
            raise ValueError("an expected request names one concrete origin")
        loose = "*" in raw or "{" in raw
        if loose and not read:
            raise ValueError("an approved write names a concrete URL; fill the template first")
        url = None if loose else parse_url(raw, schemes=("http", "https", "ws", "wss"))
        expected: dict[tuple[str | int, ...], Any] = {}
        pairs = list(spec.body_fields.items())
        if isinstance(spec, GuardedRequest):
            for path, value in spec.constants.items():
                name = next((p for p in reversed(_path_key(path)) if isinstance(p, str)), path)
                kind = field_kind(name)
                if kind and _truthy(value):
                    raise ValueError(f"{path} adds {kind}: bind it in body_fields so the person sees it")
                pairs.append((path, value))
            if spec.max_total is not None and spec.total_path is None:
                raise ValueError("max_total needs total_path")
        for path, value in pairs:
            key = _path_key(path)
            if key in expected and expected[key] != value:
                raise ValueError(f"two values approved for {path}")
            expected[key] = value
        vary = tuple(_path_key(p) for p in spec.vary) if isinstance(spec, ReadRequest) else ()
        expires = getattr(spec, "expires_at", None)
        default = constants.PAUSE_LIFETIME_S if read else constants.APPROVAL_LIFETIME_S
        return _Armed(spec, method, url, expected, vary, expires or now + timedelta(seconds=default))

    def clear(self, intent_id: str) -> None:
        self._armed.pop(intent_id, None)

    def sent(self, intent_id: str) -> bool:
        """True once a write of this intent has left."""

        return bool(self._sent.get(intent_id))

    # --- checking -------------------------------------------------------------

    def check(self, request: OutgoingRequest) -> GateDecision:
        return self.examine(request).decision

    def examine(self, request: OutgoingRequest, *, intent_id: str | None = None, writes: bool = True,
                consume: bool = True, as_write: bool = False) -> Match:
        """The decision with what it matched.

        The egress layer narrows writes to the intent a request names
        (``intent_id``) and refuses them for read requests (``writes=False``), so
        a refused request never uses up an approval. ``consume=False`` only asks:
        nothing is marked sent (checked again, consuming, just before the send).
        ``as_write`` holds even a GET to an approval: a page tool that writes is running.
        """

        method = request.method.strip().upper()
        headers = {str(k).lower(): str(v) for k, v in request.headers.items()}
        try:
            url = parse_url(request.url, schemes=("http", "https", "ws", "wss"))
        except UnsafeUrl as error:
            if request.url.lower().startswith(_LOCAL_SCHEMES) and method in _SAFE:
                return Match(GateDecision(True, "local resource"), "safe")
            return self._hold(request, f"unreadable URL: {error}")
        if is_person_only_url(str(url)):
            return self._hold(request, "this page is for the person only")
        match = self._decide(request, method, headers, url, intent_id=intent_id, writes=writes, consume=consume,
                             as_write=as_write)
        # Private values cross sites only inside an approved write, whose fields
        # the person saw; a read, a page load or a pixel never carries them.
        if self.taint is not None and match.decision.allow and match.kind != "write":
            leaked = self.taint.leaks(request.url, request.body, headers, to_origin=url.origin)
            if leaked:
                return self._hold(request, f"private values from {leaked[0]} would leave for {url.origin}")
        return match

    def _decide(self, request: OutgoingRequest, method: str, headers: Mapping[str, str], url: Url, *,
                intent_id: str | None, writes: bool, consume: bool, as_write: bool) -> Match:
        override = next((headers[h].strip().upper() for h in _OVERRIDE_HEADERS if h in headers), None)
        payment = carries_payment(headers)
        # An approved GET write is matched and used up like any write, so it leaves exactly once.
        if method in _SAFE and override is None and not payment and not as_write \
                and not (writes and self._approved_write(method, url)):
            documents = [v for k, v in url.query_pairs() if k.lower() == "query"]
            unreadable = _is_graphql_path(url) and any(graphql_operations(d) is None for d in documents)
            if not unreadable and not any(map(_mutates, documents)) and get_action(str(url)) is None:
                return Match(GateDecision(True, "safe method"), "safe")
        if method == "POST" and override is None and not payment and self._graphql_query(url, headers, request.body):
            return Match(GateDecision(True, "GraphQL query"), "graphql_query")
        if method == "POST" and override is None and not payment and not as_write and _browser_check(url, headers):
            return Match(GateDecision(True, "the site's own browser check"), "safe")
        return self._match_armed(request, method, headers, url, intent_id=intent_id, writes=writes, consume=consume)

    def _approved_write(self, method: str, url: Url) -> bool:
        return any(entry.method == method and not isinstance(entry.spec, ReadRequest) and entry.url is not None
                   and entry.url.origin == url.origin and same_path(entry.url.path, url.path)
                   for group in self._armed.values() for entry in group)

    @staticmethod
    def _graphql_query(url: Url, headers: Mapping[str, str], body: bytes | None) -> bool:
        if not any(map(_GRAPHQL_SEGMENT.fullmatch, url.path.split("/"))) \
                or any(k.lower() in _GRAPHQL_PARAMS for k, _ in url.query_pairs()):
            return False  # some servers run the URL's query instead of the body's
        kind = media_type(headers)
        types: list[str] | None = None
        try:
            if kind == "application/graphql":
                found = graphql_operations((body or b"").decode("utf-8"))
                types = None if found is None else [kind_ for kind_, _ in found]
            elif kind == "application/json":
                types = graphql_request_operations(read_body(headers, body))
            else:
                return False
        except (Unreadable, UnicodeDecodeError):
            return False
        return types is not None and len(types) > 0 and all(t == "query" for t in types)

    def _match_armed(self, request: OutgoingRequest, method: str, headers: Mapping[str, str], url: Url, *,
                     intent_id: str | None, writes: bool, consume: bool) -> Match:
        now = self._clock.now()
        closest: tuple[int, str, str | None] = (0, "no approved intent covers this state-changing request", None)
        candidates = [(key, entry) for key, group in self._armed.items() for entry in group
                      if isinstance(entry.spec, ReadRequest) or (writes and intent_id in (None, key))]
        candidates.sort(key=lambda pair: not isinstance(pair[1].spec, ReadRequest))
        for armed_id, entry in candidates:
            if entry.method != method:
                continue
            if entry.url is None:
                if not url_matches(entry.spec.url_pattern, str(url)):
                    continue
            elif entry.url.origin != url.origin or not same_path(entry.url.path, url.path):
                continue
            if now >= entry.expires_at:
                closest = max(closest, (2, "the approval expired; ask again", armed_id))
                continue
            if entry.used:
                closest = max(closest, (3, "this approved request was already sent once", armed_id))
                continue
            try:
                self._matches(entry, request, headers, url)
            except _Mismatch as mismatch:
                closest = max(closest, (4, str(mismatch), armed_id))
                continue
            if isinstance(entry.spec, ReadRequest):
                return Match(GateDecision(True, "approved read"), "read", armed_id)
            if consume:
                entry.used = True
                self._sent.setdefault(armed_id, set()).add(_sent_key(method, url))
            return Match(GateDecision(True, f"matches intent {armed_id}"), "write", armed_id)
        return self._hold(request, closest[1], closest[2])

    def _matches(self, entry: _Armed, request: OutgoingRequest, headers: Mapping[str, str], url: Url) -> None:
        spec = entry.spec
        if _OVERRIDE_HEADERS & set(headers):
            raise _Mismatch("a method-override header changes what the request does")
        if carries_payment(headers) and not (isinstance(spec, GuardedRequest) and spec.allow_payment):
            raise _Mismatch("the request carries a payment the person did not approve")
        if entry.url is None:
            if get_action(str(url)) is not None:
                raise _Mismatch("the URL names an action a read may not take")
        else:
            extra = _extra_params(entry.url, url)
            if extra is None or extra:
                kind = next((field_kind(k) for k, v in extra or [] if field_kind(k) and _truthy(v)), None)
                raise _Mismatch(f"the query adds {kind}" if kind else "the query differs from the approved one")
        try:
            body = read_body(headers, request.body)
        except Unreadable as error:
            raise _Mismatch(str(error)) from error
        if isinstance(spec, ReadRequest):
            types = graphql_request_operations(body)
            documents = [v for k, v in url.query_pairs() if k.lower() == "query"]
            if isinstance(body, Mapping):
                documents += [v for k, v in body.items() if k.lower() == "query"]
            if (types and any(t != "query" for t in types)) or any(map(_mutates, documents)):
                raise _Mismatch("a GraphQL mutation is never a read")
        for key, value in entry.expected.items():
            found = json_path_values(body, show_path(key))
            if len(found) != 1:
                raise _Mismatch(f"the approved field {show_path(key)} is missing")
            if not _equal(value, found[0]):
                raise _Mismatch(f"{show_path(key)} differs: approved {_show(value)}, sending {_show(found[0])}")
        currency = spec.currency if isinstance(spec, GuardedRequest) else None
        total_key = _path_key(spec.total_path) if isinstance(spec, GuardedRequest) and spec.total_path else None
        for path, value in ([] if body == {} else leaves(body)):
            name = next((p for p in reversed(path) if isinstance(p, str)), "")
            if currency and name.lower() in _CURRENCY_NAMES:
                if str(value).casefold() != currency.casefold():
                    raise _Mismatch(f"currency {_show(value)} instead of the approved {currency}")
                continue
            if any(path[: len(key)] == key for key in entry.expected) or path == total_key:
                continue
            if any(path[: len(key)] == key for key in entry.vary) or is_antiforgery_field(path, value):
                continue
            kind = field_kind(name)
            what = f"{kind} the person did not approve" if kind and _truthy(value) else "a field the person did not approve"
            raise _Mismatch(f"{show_path(path)}={_show(value)} adds {what}")
        if isinstance(spec, GuardedRequest) and total_key is not None:
            found = json_path_values(body, show_path(total_key))
            total = number(found[0]) if len(found) == 1 else None
            if total is None:
                raise _Mismatch("the total cannot be read")
            if spec.max_total is not None and total > float(spec.max_total):
                raise _Mismatch(f"total {total:g} exceeds the approved {float(spec.max_total):g}")

    def _hold(self, request: OutgoingRequest, reason: str, intent_id: str | None = None) -> Match:
        self.held.append(Held(request, reason, intent_id, self._clock.now()))
        return Match(GateDecision(False, reason), "held", intent_id)
