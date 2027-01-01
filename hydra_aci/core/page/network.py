"""Request capture: what a page sent and received, and what the gate held (§12.2.1, §16.7).

The gate itself is net/'s (:func:`hydra_aci.core.net.guard_context`); this module
records traffic of every target Playwright attaches to (page, popups,
out-of-process iframes, dedicated workers), WebSocket messages both ways and
server-sent events. Credentials are removed before anything is kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from playwright.async_api import Request, Response

from ..net import REFUSAL_HEADER
from ..ports import CapturedRequest, ExpectedRequest, GateDecision, OutgoingRequest, RequestGate
from ..safety.gate import carries, is_antiforgery_name
from ..schema import REDACTED, is_credential_name, redact, redact_text, url_matches
from . import config

logger = logging.getLogger("hydra_aci.core.page")

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DROP_HEADERS = frozenset({"authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key",
                           "x-auth-token", "x-goog-api-key", "x-amz-security-token"})
# Not requests the step caused in the sense settle waits for.
_BACKGROUND_TYPES = frozenset({"websocket", "eventsource", "media", "ping", "manifest"})
_BODYLESS_TYPES = frozenset({"image", "font", "stylesheet", "media"})
_TEXTUAL = re.compile(r"text/|json|xml|html|javascript|x-www-form-urlencoded|csv", re.I)
_CHARSET = re.compile(r"charset\s*=\s*\"?([\w.:-]+)", re.I)
# A tag, quoted values and all; the ">" is optional so an unclosed one is consumed, never rescanned.
_FIELD_TAG = re.compile(r"""<(?:input|meta)\b(?:[^<>"']++|"[^"]*+"|'[^']*+')*+>?""", re.I)
_ATTRIBUTE = re.compile(r"""(?<![^\s"'/])([^\s=<>"'/]++)\s*+=\s*+("[^"]*+"|'[^']*+'|[^\s>"']++)""")
_MARKS_SECRET = ("password", "one-time-code", "cc-")  # an input's autocomplete
# ``apiKey = "…"``, ``"refresh_token": "…"``, ``data-token="…"``, ``password=…``; each word is tried once.
_ASSIGNED = re.compile(r"""(["']?)(?<![\w$.-])([A-Za-z_$][\w$.-]*+)\1(\s*+[:=]\s*+)"""
                       r"""(?:(["'])((?:(?!\4)[^\\\n]|\\.){1,4096}+)\4|"""
                       r"""((?:(?:[Bb]earer|[Bb]asic|[Tt]oken|[Aa]pi[Kk]ey)[ \t]++)?[^\s"',;&<>{}()\[\]]{1,4096}+))""")


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    out = {}
    for name, value in headers.items():
        lower = name.lower()
        if lower in _DROP_HEADERS:
            continue
        out[lower] = REDACTED if is_credential_name(lower) or "csrf" in lower or "xsrf" in lower else redact_text(value)
    return out


def _secret_name(name: str) -> bool:
    name = name.rsplit(".", 1)[-1].removeprefix("data-")
    return (is_credential_name(name) or "csrf" in name.lower() or "xsrf" in name.lower()
            or is_antiforgery_name(name))


def _field(match: re.Match[str]) -> str:
    """An ``<input>`` or ``<meta>`` that holds a secret, without its value."""

    attributes = {name.lower(): value.strip("\"'") for name, value in _ATTRIBUTE.findall(match[0])}
    secret = attributes.get("type", "").lower() == "password" \
        or any(_secret_name(attributes.get(key, "")) for key in ("name", "id", "property")) \
        or any(mark in attributes.get("autocomplete", "").lower() for mark in _MARKS_SECRET)
    if not secret:
        return match[0]
    return _ATTRIBUTE.sub(lambda a: f'{a[1]}="{REDACTED}"' if a[1].lower() in ("value", "content")
                          and a[2].strip("\"'") else a[0], match[0])


def _assignment(match: re.Match[str]) -> str:
    quote, name, equals, around, quoted, bare = match.groups()
    value = quoted if quoted is not None else bare
    if not _secret_name(name) or value == REDACTED:
        return match[0]
    return f"{quote}{name}{quote}{equals}{around or ''}{REDACTED}{around or ''}"


def redact_document(text: str, kind: str = "") -> str:
    """One captured text without its credentials, whatever its form; itself when it holds none."""

    if "json" in kind or text.lstrip()[:1] in ("{", "["):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if data is not None:
            clean = redact(data)
            return text if clean == data else json.dumps(clean)
    if kind == "application/x-www-form-urlencoded":
        pairs = parse_qsl(text, keep_blank_values=True)
        clean_pairs = [(k, REDACTED if v and (is_credential_name(k) or "csrf" in k.lower()) else redact_text(v))
                       for k, v in pairs]
        return text if clean_pairs == pairs else urlencode(clean_pairs)
    return redact_text(_ASSIGNED.sub(_assignment, _FIELD_TAG.sub(_field, text)))


def redact_body(body: bytes | None, content_type: str) -> bytes | None:
    """The body without its credentials; unchanged bytes when it holds none, or is not text."""

    if not body:
        return body
    kind = content_type.split(";")[0].strip().lower()
    declared = _CHARSET.search(content_type)
    # latin-1 reads any byte: a page cut mid-character or in another charset is still cleaned.
    codecs = ([declared[1]] if declared else []) + ["utf-8"] + (["latin-1"] if _TEXTUAL.search(kind) else [])
    for codec in codecs:
        try:
            text = body.decode(codec)
        except (LookupError, UnicodeDecodeError):
            continue
        cleaned = redact_document(text, kind)
        return body if cleaned == text else cleaned.encode(codec, "replace")
    return body


def check_gate(gate: RequestGate | None, request: OutgoingRequest, *, as_write: bool = False) -> tuple[bool, str]:
    """The gate's answer; fails closed, and without a gate only reads pass.

    ``as_write``: a GET that may be a page tool's write passes only as an approved write.
    """

    method = request.method.upper()
    examine = getattr(gate, "examine", None)
    if as_write and examine is None:
        return False, f"{method} held: a page tool is writing"
    if gate is None:
        if method in SAFE_METHODS:
            return True, ""
        return False, f"{method} held: this page has no request gate, so only reads pass"
    try:
        decision = examine(request, as_write=True).decision if as_write and examine else gate.check(request)
    except Exception as error:  # noqa: BLE001 - a broken gate must not let anything out
        logger.warning("request gate failed; holding %s %s: %s", method, redact_text(request.url), error)
        return False, f"the request gate failed: {type(error).__name__}"
    return bool(decision.allow), decision.reason


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".casefold()


class RecordingGate:
    """The task's gate as net/'s guard calls it: fail closed, and say what was held.

    Why a wrapper: net/'s guard only asks for a decision. The page must also know
    which request was held and why, so an act can report it instead of looking done.
    """

    def __init__(self, inner: RequestGate, on_held: Callable[[OutgoingRequest, str], None]) -> None:
        self.inner = inner
        self._on_held = on_held
        self._writing: list[frozenset[str]] = []  # the values of each page tool writing now
        self._reading: list[str] = []  # the origin each read script running now may fetch from

    @contextlib.contextmanager
    def writing(self, values: Collection[str]) -> Iterator[None]:
        """While a page tool writes, a GET naming one of ``values`` (any GET when it has none) is a write."""

        entry = frozenset(values)
        self._writing.append(entry)
        try:
            yield
        finally:
            self._writing.remove(entry)

    @contextlib.contextmanager
    def reading_only(self, origin: str) -> Iterator[None]:
        """While a model's read script runs: only GETs to its own page's origin, whatever else was approved."""

        self._reading.append(origin)
        try:
            yield
        finally:
            self._reading.remove(origin)

    def expect(self, intent_id: str, requests: Any) -> None:
        self.inner.expect(intent_id, list[ExpectedRequest](requests))

    def clear(self, intent_id: str) -> None:
        self.inner.clear(intent_id)

    def check(self, request: OutgoingRequest) -> GateDecision:
        as_write = request.method.upper() in SAFE_METHODS and any(
            not values or carries(request.url, values) for values in self._writing)
        if self._reading and (request.method.upper() not in ("GET", "HEAD")
                              or any(_origin(request.url) != origin for origin in self._reading)):
            allow, reason = False, "a read script may only read its own site"
        else:
            allow, reason = check_gate(self.inner, request, as_write=as_write)
        if not allow:
            logger.info("held %s %s: %s", request.method, redact_text(request.url), reason)
            self._on_held(request, reason)
        return GateDecision(allow, reason)


@dataclass
class Record:
    seq: int
    method: str
    url: str
    resource_type: str
    started: float
    request_headers: dict[str, str] = field(default_factory=dict)
    request_body: bytes | None = None
    status: int | None = None
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: bytes | None = None
    initiator_step: str | None = None
    held: bool = False
    responded: float | None = None
    finished: float | None = None
    content_type: str = ""

    @property
    def id(self) -> str:
        return f"r{self.seq}"

    def captured(self) -> CapturedRequest:
        return CapturedRequest(
            id=self.id, method=self.method, url=self.url, status=self.status, request_headers=self.request_headers,
            request_body=self.request_body, response_headers=self.response_headers, response_body=self.response_body,
            resource_type=self.resource_type, initiator_step=self.initiator_step, held=self.held)


@dataclass(frozen=True)
class Hold:
    """One request the gate stopped."""

    number: int
    method: str
    url: str
    reason: str

    def text(self) -> str:
        return f"{self.method} {self.url[:200]}: {self.reason}"


class Capture:
    """One page's requests, newest last, with bodies bounded in size and number."""

    def __init__(self) -> None:
        self.step: str | None = None  # tags requests with the act that caused them
        self.records: deque[Record] = deque()
        self.holds: deque[Hold] = deque(maxlen=200)
        self.hold_count = 0
        self._by_request: dict[Request, Record] = {}
        self._unreported: deque[Record] = deque(maxlen=100)  # held, with no request event (yet)
        self._bodies: set[asyncio.Task[None]] = set()
        self._body_bytes = 0
        self._seq = 0
        self.document_status: int | None = None
        self.document_challenged = False  # the server marked the document a check (Cloudflare)
        self.document_retry_after: str | None = None  # what a rate-limited document asked us to wait
        self.document_refused = False  # the answer is the pinning proxy's refusal, not the site's
        self.navigating = False
        self.background: tuple[str, ...] = ()  # URL patterns the site profile marks as background

    # -- sequence marks --------------------------------------------------------

    @property
    def last_seq(self) -> int:
        return self._seq

    def since(self, seq: int) -> list[Record]:
        return [r for r in self.records if r.seq > seq]

    def holds_after(self, count: int) -> list[Hold]:
        """Holds made after :attr:`hold_count` read ``count``."""

        return [h for h in self.holds if h.number > count]

    # -- the gate's refusals ------------------------------------------------------

    def hold(self, outgoing: OutgoingRequest, reason: str, request: Request | None = None, *,
             listed: bool = True) -> None:
        """Note a refusal. ``listed``: add a record now if this page has none for the request."""

        method, url = outgoing.method, redact_text(outgoing.url)
        self.hold_count += 1
        self.holds.append(Hold(self.hold_count, method, url, reason))
        if request is not None:
            self._record(request).held = True
            return
        if method == "WS":  # websocket_frame records the message
            return
        # The browser-wide redirect check: no request object.
        found = next((r for r in reversed(self.records)
                      if r.method == method and r.url == url and r.finished is None and not r.held), None)
        if found is not None:
            found.held = True
            return
        # The browser may never report a hop that this check stopped, so the record cannot wait for it.
        record = self._new_record(method, url, outgoing.resource_type, dict(outgoing.headers), outgoing.body)
        record.held, record.finished = True, record.started
        if listed:
            self._append(record)
        self._unreported.append(record)

    # -- traffic outside request events --------------------------------------------

    def _append(self, record: Record) -> None:
        self.records.append(record)
        while len(self.records) > config.MAX_CAPTURED:
            old = self.records.popleft()
            self._body_bytes -= len(old.response_body or b"")

    def websocket_frame(self, url: str, message: str | bytes, *, sent: bool, held: bool = False) -> None:
        data = message.encode() if isinstance(message, str) else message
        body = redact_body(data[: config.MAX_BODY_BYTES], "")
        self._seq += 1
        now = time.monotonic()
        self._append(Record(seq=self._seq, method="WS", url=redact_text(url), resource_type="websocket", started=now,
                            request_body=body if sent else None, response_body=None if sent else body,
                            initiator_step=self.step, held=held, finished=now))
        if not sent:
            self._body_bytes += len(body or b"")

    def event_message(self, url: str, data: str) -> None:
        """One server-sent event, appended to the stream's record."""

        url = redact_text(url)
        record = next((r for r in reversed(self.records) if r.resource_type == "eventsource" and r.url == url), None)
        if record is None or len(record.response_body or b"") >= config.MAX_BODY_BYTES:
            return
        line = f"data: {redact_document(data)}\n".encode()[: config.MAX_BODY_BYTES]
        record.response_body = (record.response_body or b"") + line
        self._body_bytes += len(line)

    # -- request events ----------------------------------------------------------------

    def _record(self, request: Request) -> Record:
        record = self._by_request.get(request)
        if record is not None:
            return record
        method, url = request.method, redact_text(request.url)
        held = next((r for r in self._unreported
                     if (r.method, r.url, r.initiator_step) == (method, url, self.step)), None)
        if held is not None:
            self._unreported.remove(held)
        if held is not None and any(r is held for r in self.records):
            record = held  # listed when it was held: one request, one record
        else:
            record = self._new_record(method, url, request.resource_type, request.headers, request.post_data_buffer)
            record.held = held is not None
            self._append(record)
        self._by_request[request] = record
        if len(self._by_request) > 2 * config.MAX_CAPTURED:
            keep = {r.seq for r in self.records}
            self._by_request = {k: v for k, v in self._by_request.items() if v.seq in keep}
        return record

    def _new_record(self, method: str, url: str, resource_type: str, headers: dict[str, str],
                    body: bytes | None) -> Record:
        self._seq += 1
        headers = redact_headers(headers)
        if body and len(body) > config.MAX_BODY_BYTES:
            body = body[: config.MAX_BODY_BYTES]
        return Record(seq=self._seq, method=method, url=url, resource_type=resource_type, started=time.monotonic(),
                      request_headers=headers, request_body=redact_body(body, headers.get("content-type", "")),
                      initiator_step=self.step)

    def on_request(self, request: Request) -> None:
        self._record(request)

    def on_response(self, response: Response, *, main_document: bool = False) -> None:
        record = self._record(response.request)
        record.status = response.status
        record.responded = time.monotonic()
        record.response_headers = redact_headers(response.headers)
        record.content_type = response.headers.get("content-type", "")
        if main_document and not record.held:  # a held navigation leaves the old document
            self.document_status = response.status
            self.document_challenged = response.headers.get("cf-mitigated") == "challenge"
            self.document_retry_after = response.headers.get("retry-after")
            # Over TLS the proxy only tunnels, so a site could send this header itself: plain HTTP only.
            self.document_refused = record.url.startswith("http://") and REFUSAL_HEADER in record.response_headers

    def on_finished(self, request: Request) -> None:
        record = self._record(request)
        record.finished = time.monotonic()
        # A stream's messages come from event_message, redacted: its raw body is not read over them.
        if record.held or record.resource_type in _BODYLESS_TYPES or record.resource_type == "eventsource":
            return
        task = asyncio.ensure_future(self._read_body(request, record))
        self._bodies.add(task)
        task.add_done_callback(self._bodies.discard)

    def on_failed(self, request: Request) -> None:
        record = self._record(request)
        record.finished = time.monotonic()

    async def _read_body(self, request: Request, record: Record) -> None:
        try:
            response = await asyncio.wait_for(request.response(), config.BODY_TIMEOUT_S)
            if response is None or 300 <= response.status < 400:
                return
            body = await asyncio.wait_for(response.body(), config.BODY_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - evicted, redirected or the page navigated away
            return
        body = body[: config.MAX_BODY_BYTES]
        if self._body_bytes + len(body) > config.MAX_TOTAL_BODY_BYTES:
            for old in self.records:  # oldest bodies go first
                if old.response_body:
                    self._body_bytes -= len(old.response_body)
                    old.response_body = None
                if self._body_bytes + len(body) <= config.MAX_TOTAL_BODY_BYTES:
                    break
        record.response_body = redact_body(body, record.content_type)
        self._body_bytes += len(record.response_body or b"")

    async def drain(self, timeout: float = config.BODY_TIMEOUT_S) -> None:
        if self._bodies:
            await asyncio.wait(set(self._bodies), timeout=timeout)

    # -- settle ----------------------------------------------------------------------

    def busy(self, since: int) -> bool:
        """A request the step caused is still in flight (long polls and unread bodies excluded)."""

        now = time.monotonic()
        for record in reversed(self.records):
            if record.seq <= since:
                break
            if record.finished is not None or record.resource_type in _BACKGROUND_TYPES:
                continue
            if now - record.started > config.LONG_REQUEST_S:
                continue
            if record.responded is not None and now - record.responded > config.IDLE_BODY_S:
                continue
            if any(url_matches(pattern, record.url) for pattern in self.background):
                continue
            return True
        return False
