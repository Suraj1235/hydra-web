"""Captured request -> a candidate L3 command (§12.2.2, §15.2).

Why: a site's own request, templated, lets later runs skip the page. Values the
run typed become parameters (in the encoding the site used), ids become choices,
lookups that produced a value become producer requests (the doc's place search
before the availability query), tokens become run-time sources, and no
credential or token value is ever stored: a command that would need one it
cannot fetch again is not made. Static, tracker and telemetry traffic is not a
capability. The result is ``Learned``/``Candidate``; validation re-runs it.

Techniques: multi-signal denoising and path templating (APICARV, ICSE 2023;
APISensor, 2026), producer/consumer value tracing (Integuru's dependency graph,
here including embedded page state), and response/page alignment (§14.6).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from typing import Any, Literal
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

from ..ports import CapturedRequest, Clock, SideEffectClassifier, Snapshot
from ..schema import (AuthRequirement, BodyPath, BodyTemplate, Capability, Condition, ConditionKind,
                      DerivedValue, DescriptorState, DriftFingerprint, Encoding, Expectation, FieldRef,
                      GraphQlBinding, GuidedStep, HttpBinding, IdentityMode, Kind, Method, OperationKey,
                      OutputSchema, Param, ParamRef, PauseKind, PausePoint, PredicateOp, Provenance,
                      QueryParam, RedactionRules, RequestFingerprint, Rung, Scale, ShapePredicate,
                      Source, SourcePolicy, TokenPos, Trust, UrlToken, ValidationKind, ValidationRecord,
                      ValuePredicate, DisclosureClass, canonical_entity, canonical_name, constants, disclosure_class,
                      field_paths, find_personal_values, is_credential_name, normalize_label, origin_of, site_key)
from .bind import FieldBinding, bind_snapshot
from .derived import PageSources, TokenOrigin, find_source, value_path
from .effects import classify, default_classifier
from .names import derive_operation, path_nouns
from .net import is_graphql_query
from .schemas import field_classes, infer_schema, safe_schema, value_schema
from .text import input_name, parse_date
from .widget import CACHE_BUSTERS, encode, encodings_for

logger = logging.getLogger("hydra_aci.core.resolve")

_SKIP_TYPES = frozenset({"image", "stylesheet", "font", "media", "script", "websocket", "eventsource", "manifest",
                         "ping", "preflight", "texttrack", "other-resource"})
_TRACKERS = ("google-analytics.com", "googletagmanager.com", "doubleclick.net", "demdex.net", "segment.io",
             "segment.com", "mixpanel.com", "amplitude.com", "sentry.io", "datadoghq.com", "newrelic.com",
             "nr-data.net", "hotjar.com", "bat.bing.com", "clarity.ms", "optimizely.com", "branch.io",
             "adsrvr.org", "scorecardresearch.com")
_TELEMETRY = ("/track", "/tracking", "/collect", "/beacon", "/telemetry", "/analytics", "/metrics", "/pixel",
              "/csp-report", "/rum", "/gtm.js", "/logging", "/diagnostics", "/heartbeat")
_STATIC = (".js", ".mjs", ".css", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico",
           ".woff", ".woff2", ".ttf", ".eot", ".mp4", ".webm")
_CSRF_HEADERS = frozenset({"x-csrf-token", "x-xsrf-token", "x-csrftoken", "csrf-token", "x-csrf",
                           "x-requestverificationtoken", "requestverificationtoken"})
_KEY_HEADERS = frozenset({"x-api-key", "api-key", "apikey", "x-algolia-api-key", "x-goog-api-key", "authorization",
                          "x-auth-token", "x-access-token", "x-client-secret"})
_TRACING = re.compile(r"(?i)request-?id|correlation|trace|sentry|^x-b3|^x-datadog|^x-newrelic|^x-amzn|^x-cloud")
_TOKEN_KEYS = frozenset({"csrf", "_csrf", "_token", "authenticity_token", "csrfmiddlewaretoken", "__requestverificationtoken",
                         "nonce", "token", "api_key", "apikey", "key", "access_token", "signature", "sig"})
_ALIASES = {"from": "origin", "to": "destination", "q": "query", "d": "date", "when": "date", "day": "date",
            "pax": "adults", "passengers": "adults", "travellers": "adults", "travelers": "adults",
            "guests": "covers", "party_size": "covers", "n": "quantity", "qty": "quantity", "dep": "origin",
            "arr": "destination", "src": "origin", "dst": "destination"}
_TRIVIAL = frozenset({"", "0", "1", "2", "true", "false", "on", "off", "yes", "no"})
_ID_SEGMENT = re.compile(r"^(?:\d+|[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|[0-9a-fA-F]{24}|[A-Za-z]{1,4}[-_]?\d{2,}[\w-]*|"
                         r"(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{16,})$")
_GENERIC_KEYS = frozenset("results items data hits records list entries edges nodes rows values".split())
# Wire keys that carry free search text; a typeahead sends a prefix of what was typed.
_SEARCH_KEYS = frozenset({"q", "query", "term", "search", "keyword", "keywords", "s"})
# Keys that are the site's own constants even when their value equals an input, and
# values that are flags more often than inputs.
_CONSTANT_KEYS = frozenset({"page", "limit", "per_page", "page_size", "offset", "v", "ver", "version",
                            "api_version", "api", "rest", "format", "lang", "locale"})
_FLAGS = frozenset({"0", "1", "true", "false", "on", "off", "yes", "no"})
# Words that count the same thing (rooms, nights and children are other counts).
_COUNT_GROUPS = (frozenset("adults guests pax passengers travellers travelers people persons covers party_size "
                           "num_guests num_people seats".split()), frozenset("quantity qty count n".split()))
# A date in a query is what the request asks about; kept as a constant it goes stale.
_DATE_TOKENS = (("%Y-%m-%d", r"\d{4}-\d{2}-\d{2}"), ("%d-%m-%Y", r"\d{2}-\d{2}-\d{4}"),
                ("%d.%m.%Y", r"\d{2}\.\d{2}\.\d{4}"), ("%Y%m%d", r"20\d{2}(0[1-9]|1[0-2])([0-2]\d|3[01])"))
# Form plumbing: what a write sends that is not about the thing it acts on.
_PLUMBING = frozenset({"_method", "action", "submit", "commit", "utf8", "source", "ref", "referrer", "channel", "op",
                       "redirect", "redirect_to", "return_to", "next", "form_id", "form_type", "page", "lang",
                       "locale", "format", "version"})
_SEARCH_PATHS = frozenset({"search", "query", "find", "lookup", "suggest", "autocomplete", "_search"})
# Secrets only the person holds: never a parameter, never derived (§16.3).
_USER_SECRETS = frozenset("password passwd pwd passcode new_password current_password old_password "
                          "confirm_password password_confirmation pin cvv cvc card_number cardnumber cc_number otp "
                          "one_time_code totp security_code secret ssn national_id".split())
_SECRET_HEADER = re.compile(r"session|token|auth|secret|signature|[-_]key$|apikey")
_APP_ID = re.compile(r"(?i)(client|app|application|tenant|site)[_-]?(id|key)$")
_OBJECT_ID = re.compile(r"(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{24}")
_SESSIONISH = re.compile(r"(?i)session|^sid$|visitor|client|device|track|request|correlation|trace|nonce|anon|uid$")


@dataclass(frozen=True)
class TemplateContext:
    """What the run knew besides the request itself."""

    page_url: str = ""
    identity: IdentityMode = IdentityMode.AGENT
    earlier: tuple[CapturedRequest, ...] = ()  # requests before this one, oldest first
    sources: PageSources = field(default_factory=PageSources)
    pins: Mapping[str, str] = field(default_factory=dict)  # wire label -> pinned canonical name
    # control name -> (wire value, shown label) of the page's selects: what a query value can be
    options: Mapping[str, Sequence[tuple[str, str]]] = field(default_factory=dict)


@dataclass(frozen=True)
class _Slot:
    """One token of a request that a value might fill."""

    where: str  # "path", "query" or "body"
    key: str  # segment index, "key#n", or JSON path / "form:key#n"
    label: str  # the words that name it
    token: str
    typed: Any = None  # the body leaf's JSON value


class _Skip(Exception):
    """This request cannot become a command; the message says why."""


def skip_reason(request: CapturedRequest) -> str | None:
    """Why a captured request is not a capability (static, tracker, failed, not data)."""

    method = request.method.upper()
    try:
        parts = urlsplit(request.url)
    except ValueError:
        return "not a URL"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "not an http request"
    if method in ("HEAD", "OPTIONS", "CONNECT", "TRACE"):
        return f"a {method} request carries no data"
    if request.resource_type.lower() in _SKIP_TYPES:
        return f"a {request.resource_type} request"
    host, path = parts.hostname.lower(), parts.path.lower()
    if any(t in f"{host}{path}" for t in _TRACKERS):
        return "a tracker"
    if any(m in path for m in _TELEMETRY) or path.endswith(_STATIC):
        return "static or telemetry traffic"
    redirected_act = method not in ("GET", "HEAD") and request.status in (301, 302, 303)  # post/redirect/get
    if not request.held and not redirected_act and (request.status is None or not 200 <= request.status < 300):
        return f"the response was {request.status}"
    return None


def _json(body: bytes | None) -> Any:
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _header(headers: Mapping[str, str], name: str) -> str:
    return next((v for k, v in headers.items() if k.lower() == name), "")


def _similar(label: str, name: str) -> bool:
    a, b = normalize_label(label), normalize_label(name)
    if not a or not b:
        return False
    a, b = _ALIASES.get(a, a), _ALIASES.get(b, b)
    if a == b or (canonical_name(a) is not None and canonical_name(a) == canonical_name(b)):
        return True
    return len(min(a, b, key=len)) >= 3 and (a in b.split("_") or b in a.split("_"))


def _same_count(label: str, name: str) -> bool:
    a, b = normalize_label(label), normalize_label(name)
    return any(a in group and b in group for group in _COUNT_GROUPS)


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("ses", "xes", "ches", "shes")):
        return word[:-2]
    return word[:-1] if word.endswith("s") and not word.endswith("ss") else word


def _date_format(token: str) -> str | None:
    for fmt, shape in _DATE_TOKENS:
        if re.fullmatch(shape, token):
            try:
                datetime.strptime(token, fmt)
            except ValueError:
                return None
            return fmt
    return None


def _wire_forms(value: Any) -> list[tuple[int, str, Encoding]]:
    if not isinstance(value, (str, int, float, bool, date)):
        return []
    forms = []
    for rank, encoding in encodings_for(value):
        wire = encode(value, encoding)
        if wire:
            forms.append((rank, wire, encoding))
    return forms


def _leaf_slots(data: Any, path: str, label: str, depth: int = 0) -> list[_Slot]:
    if depth > 12:
        return []
    if isinstance(data, Mapping):
        return [slot for k, v in data.items() if "'" not in str(k)
                for slot in _leaf_slots(v, f"{path}.{k}" if re.fullmatch(r"[\w-]+", str(k)) else f"{path}['{k}']",
                                        str(k), depth + 1)]
    if isinstance(data, list):
        return [slot for i, v in enumerate(data) for slot in _leaf_slots(v, f"{path}[{i}]", label, depth + 1)]
    if data is None:
        return []
    token = ("true" if data else "false") if isinstance(data, bool) else str(data)
    return [_Slot("body", path, label, token, data)]


def _set_json(data: Any, path: str, value: Any) -> Any:
    keys = [m.group(1) or (int(m.group(2)) if m.group(2) else m.group(3))
            for m in re.finditer(r"\.([\w-]+)|\[(\d+)\]|\['([^']*)'\]", path)]
    if not keys:
        return value
    node = data
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = value
    return data


def _identity(encoding: Encoding) -> bool:
    """The wire holds the value as the executor would write it with no encoding."""

    if encoding.kind == "number":
        return encoding.scale in (None, 1.0)
    if encoding.kind == "date":
        return encoding.format in (None, "%Y-%m-%d")
    if encoding.kind == "bool":
        return encoding.format in (None, "true/false")
    return encoding.kind == "raw" and encoding.format is None


def _high_entropy(token: str) -> bool:
    return len(token) >= 16 and bool(re.search(r"\d", token)) and bool(re.search(r"[A-Za-z]", token)) \
        and " " not in token


@dataclass
class _Plan:
    """What fills each slot, and the parameters and derived values that do it."""

    inputs: Mapping[str, Any]
    pins: Mapping[str, str]
    names: set[str] = field(default_factory=set)  # placeholder names in use
    params: dict[str, Param] = field(default_factory=dict)  # by name
    by_input: dict[str, str] = field(default_factory=dict)  # input key -> param name
    refs: dict[str, list[FieldRef]] = field(default_factory=dict)
    fills: dict[tuple[str, str], str] = field(default_factory=dict)  # (where, key) -> placeholder
    derived: list[DerivedValue] = field(default_factory=list)
    dropped: set[tuple[str, str]] = field(default_factory=set)

    def param_for_input(self, key: str, wire_label: str, label: str = "") -> str:
        if key in self.by_input:
            return self.by_input[key]
        label = self.pins.get(wire_label) or label or canonical_name(key) or normalize_label(key) or "value"
        name = input_name(label, self.names)
        value = self.inputs[key]
        self.by_input[key] = name
        self.params[name] = Param(name=name, ty=safe_schema(value_schema(value)), required=True,
                                  source_policy=SourcePolicy.GOAL)
        self.refs[name] = []
        return name

    def choice(self, wire: str, value: str, policy: SourcePolicy, label: str = "",
               schema: Mapping[str, Any] | None = None, description: str = "") -> str:
        name = input_name(self.pins.get(wire) or label or wire, self.names)
        schema = schema or ({"type": "integer"} if value.isdigit() and len(value) < 16 else {"type": "string"})
        self.params[name] = Param(name=name, ty=safe_schema(schema), required=True, source_policy=policy,
                                  description=description[:2000])
        self.refs[name] = []
        return name

    def derive(self, wire: str, origin: TokenOrigin | Literal["response"], selector: str, request: HttpBinding | None = None,
               one_time: bool = False) -> str:
        base = re.sub(r"[^\w.]", "_", wire).strip("_.") or "token"
        base = base if re.match(r"[A-Za-z_]", base) else f"v_{base}"
        name = input_name(base[:60], self.names)
        self.derived.append(DerivedValue(name=name, origin=origin, selector=selector, request=request,
                                         one_time=one_time))
        return name


class TrafficTemplater:
    """Implements :class:`~hydra_aci.core.ports.RequestTemplater`."""

    def __init__(self, *, classifier: SideEffectClassifier | None = None, clock: Clock | None = None,
                 context: TemplateContext | None = None) -> None:
        self.classifier = classifier if classifier is not None else default_classifier()
        self.clock = clock
        self.context = context or TemplateContext()

    def template(self, request: CapturedRequest, *, snapshot: Snapshot | None, inputs: Mapping[str, Any],
                 context: TemplateContext | None = None) -> Capability | None:
        """A candidate command from one captured request, or ``None``."""

        return self.explain(request, snapshot=snapshot, inputs=inputs, context=context)[0]

    def explain(self, request: CapturedRequest, *, snapshot: Snapshot | None, inputs: Mapping[str, Any],
                context: TemplateContext | None = None) -> tuple[Capability | None, str]:
        """The candidate, or ``None`` with the reason."""

        context = context or self.context
        if snapshot is not None and not context.page_url:
            context = replace(context, page_url=snapshot.url)
        reason = skip_reason(request)
        if reason:
            return None, reason
        try:
            return self._template(request, snapshot, inputs, context), ""
        except _Skip as skip:
            return None, str(skip)
        except ValueError as error:  # schema refusals (secrets, bounds)
            return None, f"refused: {str(error)[:200]}"
        except (TypeError, KeyError, AttributeError, IndexError) as error:  # one odd request, not the lane
            logger.warning("could not template %s", request.url, exc_info=True)
            return None, f"could not be templated: {type(error).__name__}: {str(error)[:200]}"

    def template_all(self, requests: Sequence[CapturedRequest], *, snapshot: Snapshot | None,
                     inputs: Mapping[str, Any], context: TemplateContext | None = None) -> list[Capability]:
        """Every request that compiles, each seeing the ones before it as possible producers."""

        base = context or self.context
        found: dict[tuple[str, str, str], Capability] = {}
        for index, request in enumerate(requests):
            capability = self.template(request, snapshot=snapshot, inputs=inputs,
                                       context=replace(base, earlier=tuple(requests[:index])))
            if capability is None:
                continue
            # The same request seen again (a typeahead's keystrokes) is one command: keep the most general.
            binding = capability.binding
            url = binding.endpoint if isinstance(binding, GraphQlBinding) else getattr(binding, "url", "")
            key = (capability.id, str(getattr(binding, "method", "")), urlsplit(url).path)
            if key not in found or len(capability.params) >= len(found[key].params):
                found[key] = capability
        return list(found.values())

    # -- one request ----------------------------------------------------------------------------

    def _template(self, request: CapturedRequest, snapshot: Snapshot | None, inputs: Mapping[str, Any],
                  context: TemplateContext) -> Capability:
        method = request.method.upper()
        parts = urlsplit(request.url)
        response = _json(request.response_body)
        content_type = _header(request.response_headers, "content-type").lower()
        html = response is None and "html" in content_type
        raw_body = _json(request.request_body)
        graphql = isinstance(raw_body, dict) and isinstance(raw_body.get("query"), str) \
            and re.match(r"\s*(query|mutation|subscription|\{|fragment)\b", raw_body["query"]) is not None
        silent_act = method not in ("GET", "HEAD") and not request.response_body  # e.g. 204 to a POST
        if not request.held and response is None and not html and not silent_act:
            raise _Skip("the response is not data")
        if html and request.resource_type == "document":
            if method != "GET" or not any(wire in {v for _, v in parse_qsl(parts.query)}
                                          for value in inputs.values() for _, wire, _ in _wire_forms(value)):
                raise _Skip("a page load that carries none of the run's values")

        plan = _Plan(inputs={k: v for k, v in inputs.items() if _wire_forms(v)}, pins=context.pins)
        segments = [s for s in parts.path.split("/") if s]
        slots = [_Slot("path", str(i), segments[i - 1] if i else "", s) for i, s in enumerate(segments)]
        counts: dict[str, int] = {}
        query = parse_qsl(parts.query, keep_blank_values=True)
        for key, value in query:
            counts[key] = counts.get(key, 0) + 1
            slots.append(_Slot("query", f"{key}#{counts[key]}", key, value))
        body_kind = _header(request.request_headers, "content-type").split(";")[0].strip().lower()
        form: list[tuple[str, str]] = []
        if request.request_body:
            if graphql:
                variables = raw_body.get("variables") or {}
                slots += _leaf_slots(variables, "$", "")
            elif raw_body is not None:
                slots += _leaf_slots(raw_body, "$", "")
            elif body_kind == "application/x-www-form-urlencoded":
                form = parse_qsl(request.request_body.decode("utf-8", errors="replace"), keep_blank_values=True)
                seen: dict[str, int] = {}
                for key, value in form:
                    seen[key] = seen.get(key, 0) + 1
                    slots.append(_Slot("body", f"form:{key}#{seen[key]}", key, value))
            else:
                raise _Skip(f"a {body_kind or 'binary'} body cannot be templated")
        if graphql:
            literals = set(re.findall(r'"((?:\\.|[^"\\])*)"', raw_body["query"]))
            if literals & {wire for v in plan.inputs.values() for _, wire, _ in _wire_forms(v)}:
                raise _Skip("the query inlines a value the run typed")

        for slot in slots:
            key = slot.key.rsplit("#", 1)[0] if slot.where == "query" else slot.label
            if slot.token and slot.where != "path" and normalize_label(key) in _USER_SECRETS:
                raise _Skip(f"{key} is the person's secret: this act happens at the page, with the vault")
        if isinstance(raw_body, dict) and "jsonrpc" in raw_body:  # the envelope is the protocol, not data
            slots = [s for s in slots if s.where != "body" or s.key not in ("$.jsonrpc", "$.method", "$.id")]
        self._bind_inputs(plan, slots)
        last = segments[-1].lower() if segments else ""
        acts = method not in ("GET", "HEAD") and not graphql and last not in _SEARCH_PATHS
        self._bind_rest(plan, slots, method, response, context, acts)
        _default_counts(plan, context.options)
        headers = self._headers(plan, request, context)
        if method == "GET" and not any(s.where == "query" for s in slots) and not plan.params and not plan.derived \
                and html:
            raise _Skip("a plain page, not an operation")

        binding = self._binding(plan, request, parts, segments, query, form, raw_body, graphql, headers, body_kind)
        return self._describe(plan, request, snapshot, context, parts, binding, response, raw_body, graphql)

    def _bind_inputs(self, plan: _Plan, slots: Sequence[_Slot]) -> None:
        """Slots that hold a value the run typed, in any of its encodings."""

        for slot in slots:
            found: list[tuple[int, str, Encoding]] = []
            for key, value in plan.inputs.items():
                forms = [(rank, enc) for rank, wire, enc in _wire_forms(value) if wire == slot.token]
                if slot.typed is not None and not isinstance(slot.typed, str) and type(slot.typed) is type(value) \
                        and slot.typed == value:
                    forms.append((0, Encoding()))
                searching = slot.where == "query" and slot.label.lower() in _SEARCH_KEYS
                if not forms and searching and isinstance(value, str) and slot.token \
                        and value.lower().startswith(slot.token.lower()):
                    forms = [(2, Encoding())]  # a typeahead sends each prefix, from one letter on
                if forms:
                    rank, encoding = min(forms, key=lambda f: f[0])
                    found.append((rank, key, encoding))
            if not found:
                continue
            similar = [f for f in found if _similar(slot.label, f[1])]
            if slot.where == "query" and slot.label.lower() in _SEARCH_KEYS:
                chosen = min(similar or found, key=lambda f: f[0])
                name = plan.param_for_input(chosen[1], slot.label, label="query")
                plan.fills[(slot.where, slot.key)] = name
                plan.refs[name].append(self._ref(slot, chosen[2]))
                continue
            counted = [f for f in found if _same_count(slot.label, f[1])]
            if similar or counted:
                chosen = min(similar or counted, key=lambda f: f[0])
            elif len(found) == 1 and slot.token.lower() not in _TRIVIAL and found[0][0] <= 2:
                chosen = found[0]
            elif len({f[1] for f in found}) > 1 and slot.label.lower() not in _CONSTANT_KEYS \
                    and slot.token.lower() not in _FLAGS:
                # A literal here would silently ignore one of the inputs: abstain from the command.
                raise _Skip(f"{slot.label or slot.key}={slot.token[:40]} could be any of "
                            f"{', '.join(sorted(f[1] for f in found))}")
            else:
                continue  # the site's constant (or a flag): keep the literal
            _, key, encoding = chosen
            if slot.where == "body" and not _identity(encoding):
                # BodyPath carries no encoding, so a scaled or reformatted value could not be written back.
                raise _Skip(f"{slot.key} writes {key} in an encoding a body mapping cannot express")
            name = plan.param_for_input(key, slot.label)
            plan.fills[(slot.where, slot.key)] = name
            plan.refs[name].append(self._ref(slot, encoding))

    @staticmethod
    def _ref(slot: _Slot, encoding: Encoding) -> FieldRef:
        if slot.where == "path":
            return UrlToken(position=TokenPos(part="path", index=int(slot.key)), encoding=encoding)
        if slot.where == "query":
            return QueryParam(key=slot.key.rsplit("#", 1)[0], encoding=encoding)
        if slot.key.startswith("form:"):
            name = slot.key[5:].rsplit("#", 1)[0]
            return BodyPath(path=f"$.{name}" if re.fullmatch(r"[\w-]+", name) else
                            "$['" + name.replace("\\", "").replace("'", "") + "']")
        return BodyPath(path=slot.key)

    def _producer(self, request: CapturedRequest, inputs: Mapping[str, Any], plan: _Plan,
                  token: bool) -> HttpBinding | None:
        """An earlier lookup as a GET template over the run's values (prefixes count: typeaheads).

        A value lookup must depend on an input; a token endpoint need not.
        """

        parts = urlsplit(request.url)
        pieces = []
        used = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            match = None
            for input_key, input_value in inputs.items():
                text = str(input_value)
                if key.lower() in _CONSTANT_KEYS or value.lower() in _TRIVIAL and not (
                        _similar(key, input_key) or _same_count(key, input_key)):
                    continue  # limit=1 is the site's own number, not the run's "adults=1"
                if value and (value == text or (len(value) >= 3 and isinstance(input_value, str)
                                                and text.lower().startswith(value.lower()))):
                    match = input_key
                    break
            if match is None:
                if is_credential_name(key):
                    return None
                pieces.append(f"{quote(key)}={quote(value, safe=',:')}")
            else:
                used.append((match, key))
                pieces.append(f"{quote(key)}={{{match}}}")
        if not used and not token:
            return None
        for input_key, wire in used:
            name = plan.param_for_input(input_key, input_key)
            pieces = [p.replace(f"{{{input_key}}}", f"{{{name}}}") for p in pieces]
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, "&".join(pieces), ""))
        return HttpBinding(method=Method.GET, url=url)

    def _from_response(self, plan: _Plan, slot: _Slot, context: TemplateContext, token: bool = False) -> str | None:
        for earlier in reversed(context.earlier[-20:]):
            if earlier.method.upper() != "GET" or earlier.status is None or not 200 <= earlier.status < 300:
                continue
            data = _json(earlier.response_body)
            path = value_path(data, slot.token) if data is not None else None
            if path is None or any(int(i) > 0 for i in re.findall(r"\[(\d+)\]", path)):
                continue  # only the top result can be re-chosen without a person
            producer = self._producer(earlier, plan.inputs, plan, token)
            if producer is not None:
                return plan.derive(slot.label or "value", "response", path, request=producer)
        return None

    def _bind_rest(self, plan: _Plan, slots: Sequence[_Slot], method: str, response: Any,
                   context: TemplateContext, acts: bool = False) -> None:
        """Everything else: tokens, produced values, ids, personal values, cache busters.

        ``acts``: a request that changes something. Its body names what it acts
        on, so no value there stays a constant unless it is form plumbing or a flag.
        """

        response_ids = {str(v) for v in _ids(response)}
        for slot in slots:
            where = (slot.where, slot.key)
            if where in plan.fills:
                continue
            key = slot.key.rsplit("#", 1)[0] if slot.where == "query" else slot.label
            lowered = key.lower()
            if slot.where == "query" and lowered in CACHE_BUSTERS and (slot.token.isdigit() or not slot.token):
                plan.dropped.add(where)
                continue
            listed = context.options.get(key) if slot.where == "query" else None
            if listed and slot.token in {value for value, _ in listed} and len(listed) > 1:
                # One of the page's own choices (from=ZRH is "Zurich (ZRH)" in its list).
                said = "; ".join(f"{value} = {label}" for value, label in listed if value != label)
                values = [value for value, _ in listed]
                schema = {"type": "integer", "enum": [int(v) for v in values]} if all(v.isdigit() for v in values) \
                    else {"type": "string", "enum": values}
                chosen = plan.choice(key, slot.token, SourcePolicy.PAGE_OPTION, schema=schema,
                                     description=f"options: {said}" if said else "")
                plan.fills[where] = chosen
                plan.refs[chosen].append(self._ref(slot, Encoding()))
                continue
            if slot.where != "path" and _APP_ID.match(key) and slot.token:  # a public key the page holds
                found = find_source(slot.token, context.sources, hint=key)
                if found is not None:
                    plan.fills[where] = plan.derive(key, found[0], found[1])
                    continue
            tokenish = is_credential_name(key) or lowered in _TOKEN_KEYS
            if slot.where != "path" and tokenish and slot.token and (
                    len(slot.token) >= 8 or "csrf" in lowered or "token" in lowered):
                found = find_source(slot.token, context.sources, hint=key)
                if found is not None:
                    plan.fills[where] = plan.derive(key, found[0], found[1], one_time="csrf" in lowered)
                    continue
                name = self._from_response(plan, slot, context, token=True)
                if name is None:
                    raise _Skip(f"{key} is a credential or token that cannot be fetched again")
                plan.fills[where] = name
                continue
            if slot.where == "path":
                if re.fullmatch(r"v\d+", slot.token) or (  # /v2/ and /api/2/ are versions, not records
                        slot.label.lower() in ("api", "rest") and re.fullmatch(r"\d{1,2}(\.\d+)?", slot.token)):
                    continue
                if _ID_SEGMENT.match(slot.token) or slot.token in response_ids:
                    noun = _singular(normalize_label(slot.label)) if slot.label else ""
                    name = plan.choice(f"{noun}_id" if noun else "id", slot.token, SourcePolicy.PAGE_OPTION)
                    plan.fills[where] = name
                    plan.refs[name].append(self._ref(slot, Encoding()))
                continue
            produced = None
            if len(slot.token) >= 2 and slot.token.lower() not in _TRIVIAL:
                produced = self._from_response(plan, slot, context)
            if produced is not None:
                plan.fills[where] = produced
                continue
            # A slot named after a typed value that no encoding or lookup explains
            # (from=ZRH for "Zurich"): a constant here would ignore that input.
            unexplained = next((k for k in plan.inputs if k not in plan.by_input and _similar(key, k)), None)
            if unexplained is not None:
                raise _Skip(f"cannot express how {unexplained} becomes {key}={slot.token[:40]}")
            if slot.token and (re.search(r"(^id$|_id$|Id$|ID$)", key)
                               or slot.where == "query" and slot.token in response_ids
                               and slot.token.lower() not in _TRIVIAL
                               and lowered not in _CONSTANT_KEYS):  # an identifier the reply names
                name = plan.choice(key, slot.token, SourcePolicy.PAGE_OPTION)
                plan.fills[where] = name
                plan.refs[name].append(self._ref(slot, Encoding()))
            elif slot.token and (find_personal_values(slot.token) or
                                 disclosure_class(canonical_name(key) or "") is DisclosureClass.IDENTIFYING):
                name = plan.choice(key or "contact", slot.token, SourcePolicy.PERSON_SAVED)  # a name, an address
                plan.fills[where] = name
                plan.refs[name].append(self._ref(slot, Encoding()))
            elif acts and slot.where == "body" and slot.token and lowered not in _PLUMBING and (
                    canonical_name(key) or slot.token.lower() not in _FLAGS):
                # e.g. sku=aurora-mug: as a constant, every later run would add the same mug.
                name = plan.choice(key or "value", slot.token, SourcePolicy.PAGE_OPTION,
                                   label=canonical_name(key) or "", schema=safe_schema(value_schema(slot.typed))
                                   if slot.typed is not None and not isinstance(slot.typed, str) else None)
                plan.fills[where] = name
                plan.refs[name].append(self._ref(slot, Encoding()))
            elif slot.where == "query" and (fmt := _date_format(slot.token)) \
                    and lowered not in _CONSTANT_KEYS:
                name = plan.choice(key, slot.token, SourcePolicy.GOAL, schema={"type": "string", "format": "date"})
                plan.fills[where] = name
                plan.refs[name].append(self._ref(slot, Encoding(kind="date", format=fmt)))
            elif slot.where == "query" and lowered in _SEARCH_KEYS and len(slot.token) >= 2 \
                    and re.search(r"[^\W\d_]", slot.token):
                # A search term nothing typed explains is still what is searched for: an input.
                name = plan.choice(key, slot.token, SourcePolicy.GOAL, label="query")
                plan.fills[where] = name
                plan.refs[name].append(self._ref(slot, Encoding()))
            elif _high_entropy(slot.token):
                found = find_source(slot.token, context.sources, hint=key)
                if found is not None:
                    plan.fills[where] = plan.derive(key, found[0], found[1])
                elif _OBJECT_ID.fullmatch(slot.token) and not _SESSIONISH.search(key):
                    name = plan.choice(key, slot.token, SourcePolicy.PAGE_OPTION)  # a record id, not a session
                    plan.fills[where] = name
                    plan.refs[name].append(self._ref(slot, Encoding()))
                elif method == "GET" and slot.where == "query":
                    plan.dropped.add(where)  # could be a session token: never stored; validation re-runs
                else:
                    raise _Skip(f"{key} changes per run and has no source")

    def _headers(self, plan: _Plan, request: CapturedRequest, context: TemplateContext) -> dict[str, str]:
        kept: dict[str, str] = {}
        for name, value in request.request_headers.items():
            lowered = name.lower()
            if lowered == "accept" and "json" in value:
                kept["Accept"] = value
                continue
            custom = lowered.startswith("x-") or lowered in _CSRF_HEADERS | _KEY_HEADERS
            if not custom or lowered == "x-forwarded-for" or _TRACING.search(lowered):
                continue
            if lowered in _CSRF_HEADERS or lowered in _KEY_HEADERS or is_credential_name(lowered) \
                    or _SECRET_HEADER.search(lowered):  # x-session-id, x-auth, x-signature: never stored
                token = re.sub(r"^(?i:bearer|token|apikey)\s+", "", value)
                prefix = value[: len(value) - len(token)]
                found = find_source(token, context.sources, hint=name)
                if found is None:
                    slot = _Slot("header", name, name, token)
                    derived = self._from_response(plan, slot, context, token=True)
                    if derived is None:
                        raise _Skip(f"the {name} header is a credential that cannot be fetched again")
                else:
                    derived = plan.derive(name, found[0], found[1], one_time=lowered in _CSRF_HEADERS)
                kept[name] = f"{prefix}{{{derived}}}"
            elif _high_entropy(value):
                found = find_source(value, context.sources, hint=name)
                if found is not None:
                    kept[name] = "{" + plan.derive(name, found[0], found[1]) + "}"
                elif request.method.upper() != "GET":
                    raise _Skip(f"the {name} header changes per run and has no source")
            elif lowered == "x-requested-with" or len(value) <= 64:
                kept[name] = value
        return kept

    def _binding(self, plan: _Plan, request: CapturedRequest, parts: Any, segments: Sequence[str],
                 query: Sequence[tuple[str, str]], form: Sequence[tuple[str, str]], raw_body: Any, graphql: bool,
                 headers: dict[str, str], body_kind: str) -> Any:
        derived = tuple(plan.derived)
        path = [("{" + plan.fills[("path", str(i))] + "}") if ("path", str(i)) in plan.fills else s
                for i, s in enumerate(segments)]
        pieces = []
        counts: dict[str, int] = {}
        for key, value in query:
            counts[key] = counts.get(key, 0) + 1
            where = ("query", f"{key}#{counts[key]}")
            if where in plan.dropped:
                continue
            encoded = "{" + plan.fills[where] + "}" if where in plan.fills else quote(value, safe=",:")
            pieces.append(f"{quote(key, safe='[]')}={encoded}")
        trailing = "/" if parts.path.endswith("/") and segments else ""
        url = urlunsplit((parts.scheme, parts.netloc, "/" + "/".join(path) + trailing, "&".join(pieces), ""))
        if graphql:
            variables = json.loads(json.dumps(raw_body.get("variables") or {}))
            for slot_id, name in plan.fills.items():
                if slot_id[0] == "body":
                    variables = _set_json(variables, slot_id[1], "{" + name + "}")
            endpoint = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            return GraphQlBinding(endpoint=endpoint, document=raw_body["query"], variables=variables,
                                  headers=headers, derived=derived)
        body = None
        if request.request_body and form:
            seen: dict[str, int] = {}
            template: dict[str, Any] = {}
            for key, value in form:
                seen[key] = seen.get(key, 0) + 1
                where = ("body", f"form:{key}#{seen[key]}")
                template[key] = "{" + plan.fills[where] + "}" if where in plan.fills else value
            body = BodyTemplate(content_type=body_kind, template=template)
        elif request.request_body:
            data = json.loads(json.dumps(raw_body))
            for slot_id, name in plan.fills.items():
                if slot_id[0] == "body":
                    data = _set_json(data, slot_id[1], "{" + name + "}")
            body = BodyTemplate(content_type=body_kind or "application/json", template=data)
        return HttpBinding(method=Method(request.method.upper()), url=url, headers=headers, body=body,
                           derived=derived)

    def _describe(self, plan: _Plan, request: CapturedRequest, snapshot: Snapshot | None, context: TemplateContext,
                  parts: Any, binding: Any, response: Any, raw_body: Any, graphql: bool) -> Capability:
        method = request.method.upper()
        site = site_key(context.page_url or request.url)
        field_name = ""
        if graphql:
            match = re.search(r"\{\s*(?:[_A-Za-z]\w*\s*:\s*)?([_A-Za-z]\w*)", raw_body["query"])
            field_name = str(raw_body.get("operationName") or (match.group(1) if match else ""))
            data = response.get("data") if isinstance(response, Mapping) else None
            result = data.get(match.group(1)) if match and isinstance(data, Mapping) else None
        else:
            result = response
            if isinstance(raw_body, dict) and "jsonrpc" in raw_body and isinstance(raw_body.get("method"), str):
                # "orders.cancel" names the act, noun first: read it verb first.
                field_name = "_".join(reversed(re.split(r"[./]", raw_body["method"])))
                result = response.get("result") if isinstance(response, Mapping) else None
        items_key, collection = _collection(result)

        bound: list[FieldBinding] = []
        if snapshot is not None and response is not None:
            bound = bind_snapshot(snapshot, [response])
        if context.page_url and site_key(request.url) != site_key(context.page_url) and not bound:
            raise _Skip("another site's request whose data the page does not show")

        rpc = not graphql and bool(field_name)  # an RPC method names the operation; the path is the protocol's
        entity_hint = _entity_hint(items_key, result, "" if rpc else parts.path, snapshot)
        path_name = parts.path
        if graphql:
            mutation = not is_graphql_query(raw_body["query"])
            effect = classify(self.classifier, method="POST" if mutation else None, url=request.url,
                              name=field_name, params=list(plan.params), listing=not mutation)
        else:
            effect = classify(self.classifier, method=method, url=request.url, name=field_name, path=path_name,
                              params=list(plan.params), collection=collection)
        filtered = bool(plan.params) or bool(parts.query)
        if method == "GET" and (any(k.lower() in _SEARCH_KEYS for k, _ in parse_qsl(parts.query))
                                or {s.lower() for s in parts.path.split("/")} & _SEARCH_PATHS):
            collection = True  # an HTML results page is a list too
        verb, entity, variant = derive_operation(
            field_name, method=None if graphql else method, path="" if rpc else path_name, write=effect.is_write,
            collection=collection, filtered=filtered, entity_hint=entity_hint, inputs=tuple(plan.params))

        order = {plan.by_input[k]: i for i, k in enumerate(plan.inputs) if k in plan.by_input}
        params = tuple(param.evolve(maps_to=tuple(dict.fromkeys(plan.refs.get(name, []))))
                       for name, param in sorted(plan.params.items(), key=lambda p: order.get(p[0], len(order))))
        if response is not None:
            schema = safe_schema(infer_schema(result if graphql else response))
        elif request.held or not request.response_body:  # a held write, or an empty reply
            schema = safe_schema({})
        else:  # a page (HTML)
            schema = safe_schema({"type": "string", "contentMediaType": "text/html"})
        paths = tuple(dict.fromkeys(b.path for b in bound))
        scales = {b.scale for b in bound if b.scale != 1.0}
        output = OutputSchema(schema_=schema, source_paths=paths, classes=field_classes(schema),
                              scale=Scale(factor=scales.pop()) if len(scales) == 1 else None)

        status = (200, 201, 204) if not request.status else (200, 302, 303) if 300 <= request.status < 400 \
            else (request.status,)
        echo = _echo(response, params, plan, binding) if not effect.is_write and response is not None else None
        expected = Expectation(response=ShapePredicate(status=status, path=echo[0] if echo else None,
                                                       predicate=echo[1] if echo else None))
        key = OperationKey(site=site, side_effect=effect, verb=verb, entity=entity)
        now = self.clock.now() if self.clock else datetime.now(timezone.utc)
        path_template = urlsplit(binding.endpoint if isinstance(binding, GraphQlBinding) else binding.url).path
        say = f"Call the site's own {method} {path_template} request" + (
            f" with {', '.join(plan.params)}" if plan.params else "")
        pause = PauseKind.for_side_effect(effect)
        template_url = binding.endpoint if isinstance(binding, GraphQlBinding) else binding.url
        fingerprint = RequestFingerprint(
            method=Method(method), url=template_url, status=request.status or 0,
            field_paths=tuple(sorted(field_paths(response)))[:200] if response is not None else (),
            bound_paths=paths)
        sensitive = tuple(p.name for p in params
                          if (c := canonical_name(p.name)) and disclosure_class(c) is DisclosureClass.IDENTIFYING)
        identity = IdentityMode.PERSON_SESSION if effect.is_write else context.identity
        return Capability.build(
            op_key=key,
            namespace=normalize_label(entity),
            description=f"The site's own {method} {path_template} request ({verb.value} {entity})",
            intent_tags=tuple(dict.fromkeys([verb.value, entity.lower(), *([variant] if variant else [])])),
            kind=Kind.ACT if effect.is_write else Kind.READ,
            rung=Rung.L3,
            source=Source.OBSERVED_REQUEST,
            params=params,
            output=output,
            binding=binding,
            steps=(GuidedStep(say=say[:2000], observe=True),),
            expected=expected,
            post=(Condition(kind=ConditionKind.EXPECT, expect=expected),),
            pause=PausePoint(kind=pause) if pause else None,
            auth=AuthRequirement.SESSION if identity is IdentityMode.PERSON_SESSION else AuthRequirement.NONE,
            identity=identity,
            trust=Trust.LEARNED,
            validation=ValidationRecord(
                state=DescriptorState.CANDIDATE,
                kind=ValidationKind.LEARNED_ACT if effect.is_write else ValidationKind.LEARNED_READ,
                health=constants.HEALTH_INITIAL, unvalidated_since=now),
            drift=DriftFingerprint(requests=(fingerprint,), recorded_at=now),
            provenance=Provenance(discovered_by=Source.OBSERVED_REQUEST, discovered_at=now,
                                  interface=template_url[:2000],
                                  origins=tuple(dict.fromkeys([origin_of(request.url), *(
                                      origin_of(d.request.url.replace("{", "").replace("}", ""))
                                      for d in plan.derived if d.request is not None)]))),
            redaction=RedactionRules(sensitive_params=sensitive),
        )


def _default_counts(plan: _Plan, options: Mapping[str, Sequence[tuple[str, str]]]) -> None:
    """A count the page preselects (one adult) is optional: a goal that says nothing keeps the page's choice.

    Only counts: a preselected place or month must never stand in for one the goal gave.
    """

    for name, refs in plan.refs.items():
        for ref in refs:
            listed = options.get(ref.key) if isinstance(ref, QueryParam) else None
            if listed and all(value.isdigit() for value, _ in listed):
                param = plan.params[name]
                preset = int(listed[0][0]) if param.ty.get("type") == "integer" else listed[0][0]
                plan.params[name] = param.evolve(required=False, ty={**param.ty, "default": preset})


def _ids(data: Any, depth: int = 0) -> list[Any]:
    """Values under ``id``-like keys in a response."""

    if depth > 6:
        return []
    if isinstance(data, Mapping):
        own = [v for k, v in data.items() if str(k).lower() in ("id", "uuid") and isinstance(v, (str, int))]
        return own + [x for v in data.values() for x in _ids(v, depth + 1)]
    if isinstance(data, list):
        return [x for v in data[:50] for x in _ids(v, depth + 1)]
    return []


def _collection(result: Any) -> tuple[str | None, bool]:
    if isinstance(result, list):
        return None, True
    if isinstance(result, Mapping):
        for key, value in result.items():
            if isinstance(value, list) and (not value or isinstance(value[0], Mapping)):
                return str(key), True
    return None, False


def _entity_hint(items_key: str | None, result: Any, path: str, snapshot: Snapshot | None) -> str | None:
    """What the items are: the array's name, an entity-named field, or the page's own words."""

    if items_key and items_key.lower() not in _GENERIC_KEYS:
        return items_key
    nouns = [s for s in path_nouns(path) if not _ID_SEGMENT.match(s)]
    if nouns:
        return nouns[-1]
    items = result if isinstance(result, list) else result.get(items_key) if isinstance(result, Mapping) and items_key \
        else None
    if isinstance(items, list) and items and isinstance(items[0], Mapping):
        named = [canonical_entity(k) for k in items[0] if canonical_entity(k)]
        if len(set(named)) == 1:
            return named[0]
    if snapshot is not None:
        titled = [w for w in re.findall(r"[A-Za-z]+", snapshot.title) if canonical_entity(w)]
        if len({canonical_entity(w) for w in titled}) == 1:
            return titled[0]
    return None


def _echo(response: Any, params: Sequence[Param], plan: _Plan, binding: Any) -> tuple[str, ValuePredicate] | None:
    """A response field that repeats a parameter unchanged: the exact postcondition (§15.2.2)."""

    if not isinstance(response, Mapping):
        return None
    for input_key, name in plan.by_input.items():
        value = str(plan.inputs[input_key])
        if value.lower() in _TRIVIAL:
            continue
        for key, child in response.items():
            dated = parse_date(value) is not None and "date" in str(key).lower()
            if re.fullmatch(r"[\w-]+", str(key)) and child is not None and not isinstance(child, (dict, list, bool)) \
                    and str(child) == value and (dated or _similar(str(key), name)):
                return f"$.{key}", ValuePredicate(op=PredicateOp.EQUALS, ref=ParamRef(name=name))
    return None


__all__ = ["TemplateContext", "TrafficTemplater", "skip_reason"]
