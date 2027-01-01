"""The one send of a commit, per binding, and what came back.

Why one place: a commit is sent exactly once and never retried here. Models and
harnesses that retry a lost write duplicate it (arXiv:2609.29095: 56-74% of
late-commit episodes), so anything but a clear refusal is UNKNOWN until the site
is read back. Every HTTP commit carries the intent id as ``Idempotency-Key``
(IETF draft-ietf-httpapi-idempotency-key-header), which lowered duplicates from
28% to 4% in the same study wherever a site honours it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import urlsplit

from ..execute.types import CredentialProvider
from ..ports import (Clock, Egress, EgressError, EgressRefused, ExecutionContext, ExpectedRequest,
                     FetchRequest, FetchResponse, IdSource, PreparedWrite, Purpose, SecretVault)
from ..safety import GuardedRequest, read_body
from ..schema import (ActionSummary, ArgSource, AuthRequirement, Capability, CheckOutcome, Evidence, Expectation,
                      FormBinding, GraphQlBinding, HttpBinding, HumanStep, IdentityMode, McpBinding, Observation,
                      SourceRef, Verdict, canonical_json, json_path_values, jsonable, origin_of)
from .errors import WriteRefused

__all__ = ["AutoSender", "Delivery", "HttpSender", "McpSender", "RequestBuilder", "SendResult", "Sender",
           "StepSender", "WireRequest", "body_leaves", "commit_index", "interpret"]

IDEMPOTENCY_HEADER = "Idempotency-Key"
_RECORD_ID_KEYS = ("id", "order_id", "orderId", "booking_id", "reservation_id", "message_id", "reference",
                   "confirmation", "number", "uid", "uuid")
_AMBIGUOUS_STATUSES = frozenset({408, 409, 425})  # in flight, conflicting or too early: it may have landed
_EVIDENCE_BODY_BYTES = 16_000


class Delivery(StrEnum):
    ACCEPTED = "accepted"  # the site answered success
    REJECTED = "rejected"  # the site clearly refused it
    NOT_SENT = "not_sent"  # refused before anything left
    UNKNOWN = "unknown"  # sent or possibly sent, outcome unknown


@dataclass(frozen=True)
class SendResult:
    delivery: Delivery
    detail: str = ""
    record_id: str | None = None  # the record the response named
    values: Mapping[str, Any] = field(default_factory=dict)
    verdict: Verdict = Verdict.UNSURE  # the capability's postcondition on the response
    evidence: Evidence | None = None  # new, not yet stored


class Sender(Protocol):
    async def expected(self, prepared: PreparedWrite,
                       context: ExecutionContext) -> tuple[ExpectedRequest, ...] | None:
        """Exactly what :meth:`send` will emit, to arm the gate; None when the transport enforces the intent."""
        ...

    async def send(self, prepared: PreparedWrite, context: ExecutionContext) -> SendResult:
        """Send once."""
        ...


@dataclass(frozen=True)
class WireRequest:
    request: FetchRequest
    body_data: Any = None
    record_url: str = ""


class RequestBuilder(Protocol):
    def build(self, capability: Capability, values: Mapping[str, Any], *, intent_id: str,
              derived: Mapping[str, str], secrets: Mapping[str, str]) -> WireRequest: ...


class _TemplateBuilder:
    """The executor's template filler, so a commit is encoded exactly like its reads."""

    def build(self, capability: Capability, values: Mapping[str, Any], *, intent_id: str,
              derived: Mapping[str, str], secrets: Mapping[str, str]) -> WireRequest:
        from ..execute.request import build_graphql, build_http

        binding = capability.binding
        if isinstance(binding, HttpBinding):
            built = build_http(binding, capability.params, values, derived=derived, secrets=secrets,
                               identity=capability.identity, purpose=Purpose.WRITE, intent_id=intent_id)
        elif isinstance(binding, GraphQlBinding):
            built = build_graphql(binding, capability.params, values, derived=derived, secrets=secrets,
                                  identity=capability.identity, purpose=Purpose.WRITE, intent_id=intent_id)
        else:
            raise WriteRefused(f"{capability.name} has no request binding")
        return WireRequest(built.request, built.body_data, built.record_url)


def body_leaves(data: Any, path: str = "$") -> dict[str, Any]:
    """Every field of a body by JSON path, so the gate requires exactly these."""

    if isinstance(data, Mapping) and data:
        out: dict[str, Any] = {}
        for key, value in data.items():
            key = str(key)
            plain = key.replace("_", "").replace("-", "").isalnum()
            child = f"{path}.{key}" if plain else path + "['" + key.replace("\\", "\\\\").replace("'", "\\'") + "']"
            out.update(body_leaves(value, child))
        return out
    if isinstance(data, (list, tuple)) and data:
        out = {}
        for index, value in enumerate(data):
            out.update(body_leaves(value, f"{path}[{index}]"))
        return out
    return {} if path == "$" else {path: data}


def _response_shape(capability: Capability) -> Any:
    if capability.expected.response is not None:
        return capability.expected.response
    return next((c.expect.response for c in capability.post
                 if c.expect is not None and c.expect.response is not None), None)


def _passes(predicate: Any, value: Any) -> bool | None:
    op, wanted = predicate.op.value, predicate.expected
    if op == "not_empty":
        return value not in (None, "", [], {})
    if op == "empty":
        return value in (None, "", [], {})
    if wanted is None:
        return None
    if op == "equals":
        return canonical_json(value) == canonical_json(wanted)
    if op == "contains":
        return isinstance(value, (str, list, tuple)) and wanted in value
    if op == "one_of":
        return any(canonical_json(value) == canonical_json(w) for w in wanted)
    return None


def _verdict(capability: Capability, status: int, body: Any) -> Verdict:
    shape = _response_shape(capability)
    if shape is None:
        return Verdict.UNSURE
    if not shape.status_ok(status):
        return Verdict.FAILED
    if shape.path is None:
        return Verdict.PASSED
    found = json_path_values(body, shape.path)
    if shape.predicate is None:
        return Verdict.PASSED if found else Verdict.FAILED
    if not found:
        return Verdict.FAILED
    passed = _passes(shape.predicate, found[0])
    return Verdict.UNSURE if passed is None else Verdict.PASSED if passed else Verdict.FAILED


def interpret(response: FetchResponse, capability: Capability) -> SendResult:
    """Read one commit response; anything but a clear yes or no is UNKNOWN."""

    status = response.status
    try:
        body: Any = json.loads(response.body) if response.body else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        body = None
    scalars = {k: v for k, v in body.items() if isinstance(v, (str, int, float, bool))} if isinstance(body, dict) else {}
    record_id = next((str(scalars[k]) for k in _RECORD_ID_KEYS if scalars.get(k) not in (None, "")), None)
    if response.headers.get("x-hydra-not-sent"):
        return SendResult(Delivery.NOT_SENT, f"not sent: the site is rate limiting ({status})")
    if response.redirects and not 200 <= status < 300:  # the write may have landed before the redirect
        return SendResult(Delivery.UNKNOWN, f"redirected, then the site answered {status}", None, scalars,
                          Verdict.UNSURE)
    if 200 <= status < 300:
        errors = body.get("errors") if isinstance(body, dict) else None
        delivery = Delivery.UNKNOWN if errors else Delivery.ACCEPTED
        detail = "the site answered with errors" if errors else f"the site answered {status}"
    elif status in _AMBIGUOUS_STATUSES or status >= 500 or 300 <= status < 400:
        delivery, detail = Delivery.UNKNOWN, f"the site answered {status}; it may or may not have happened"
    else:
        delivery, detail = Delivery.REJECTED, f"the site refused it ({status})"
        record_id = None
    return SendResult(delivery, detail, record_id, scalars, _verdict(capability, status, body))


def _evidence(prepared: PreparedWrite, context: ExecutionContext, *, evidence_id: str, at: datetime,
              observed: Observation, source: SourceRef, check: CheckOutcome) -> Evidence:
    capability = prepared.capability
    args = tuple(ArgSource(name=name, source=arg.source, value=jsonable(arg.value) if arg.handle is None else None,
                           evidence=arg.evidence, handle=arg.handle) for name, arg in prepared.args.items())
    return Evidence(id=evidence_id, node=context.node_id, step=context.step, at=at, read_at=at,
                    rung=capability.rung, capability=capability.id,
                    action=ActionSummary(verb="commit", description=capability.name, args=args),
                    observed=observed, source=source, check=check)


class HttpSender:
    """Commit a published or learned request through the egress layer, once."""

    def __init__(self, egress: Egress, *, clock: Clock, ids: IdSource, vault: SecretVault | None = None,
                 builder: RequestBuilder | None = None, idempotency_header: str | None = IDEMPOTENCY_HEADER,
                 credentials: CredentialProvider | None = None) -> None:
        self.egress, self.clock, self.ids, self.vault = egress, clock, ids, vault
        self.credentials = credentials  # the person's session, as the reads of this site use it
        self.builder: RequestBuilder = builder or _TemplateBuilder()
        self.idempotency_header = idempotency_header
        self._built: dict[str, WireRequest] = {}

    async def _secrets(self, prepared: PreparedWrite) -> tuple[dict[str, Any], dict[str, str]]:
        """Argument values, secrets released only now and only to the request's own host."""

        binding = prepared.capability.binding
        url = binding.url if isinstance(binding, HttpBinding) else binding.endpoint if isinstance(
            binding, GraphQlBinding) else ""
        host = urlsplit(url.replace("{", "").replace("}", "")).hostname or ""
        values: dict[str, Any] = {}
        secrets: dict[str, str] = {}
        for name, arg in prepared.args.items():
            if arg.handle is None:
                if arg.value is not None:
                    values[name] = jsonable(arg.value)
                continue
            if self.vault is None:
                raise WriteRefused(f"no vault to release {name}")
            secret = (await self.vault.release(arg.handle, domain=host, purpose="write")).get_secret_value()
            values[name] = secret
            secrets[arg.handle] = secret
        return values, secrets

    async def _wire(self, prepared: PreparedWrite) -> WireRequest:
        binding = prepared.capability.binding
        if isinstance(binding, HttpBinding) and binding.derived:
            raise WriteRefused(f"{prepared.capability.name} needs values read from the page "
                               f"({', '.join(d.name for d in binding.derived)}); the sender cannot fetch them")
        values, secrets = await self._secrets(prepared)
        wire = self.builder.build(prepared.capability, values, intent_id=prepared.intent_id, derived={},
                                  secrets=secrets)
        request = replace(wire.request, purpose=Purpose.WRITE, intent_id=prepared.intent_id)
        handle = self.credentials.handle_for(prepared.capability) if self.credentials is not None else None
        if handle is not None and request.credential is None:
            request = replace(request, credential=handle)
        header = self.idempotency_header
        if header and not any("idempot" in name.lower() for name in request.headers):
            request = replace(request, headers={**request.headers, header: prepared.intent_id})
        return replace(wire, request=request)

    def refusal(self, prepared: PreparedWrite) -> str | None:
        """Why this write could never be sent, known before the person is asked."""

        binding = prepared.capability.binding
        if isinstance(binding, HttpBinding) and binding.derived:
            return f"it needs values read from the page ({', '.join(d.name for d in binding.derived)})"
        if self.vault is None and any(a.handle for a in prepared.args.values()):
            return "there is no vault to release its secret values"
        return None

    async def expected(self, prepared: PreparedWrite,
                       context: ExecutionContext) -> tuple[ExpectedRequest, ...]:
        wire = await self._wire(prepared)
        self._built[prepared.intent_id] = wire
        request = wire.request
        fields = body_leaves(read_body(request.headers, request.body)) if request.body else {}
        return (GuardedRequest(method=request.method, url_pattern=request.url, body_fields=fields),)

    async def send(self, prepared: PreparedWrite, context: ExecutionContext) -> SendResult:
        wire = self._built.pop(prepared.intent_id, None) or await self._wire(prepared)
        request = wire.request
        try:
            response = await self.egress.fetch(request)
        except EgressRefused as error:
            # Egress also refuses after sending (a redirect it will not follow), so only
            # the gate can say that nothing left.
            if _nothing_left(context, prepared.intent_id):
                return SendResult(Delivery.NOT_SENT, f"not sent: {error}")
            return SendResult(Delivery.UNKNOWN, f"sent, then refused: {error}"[:500])
        except (EgressError, OSError, TimeoutError) as error:
            return SendResult(Delivery.UNKNOWN, f"the reply was lost: {type(error).__name__}: {error}"[:500])
        result = interpret(response, prepared.capability)
        if result.delivery is Delivery.NOT_SENT:
            if _nothing_left(context, prepared.intent_id):
                return result
            return SendResult(Delivery.UNKNOWN, "sent, then the site asked to slow down")
        payload: Any = {k: v for k, v in result.values.items()}
        if len(response.body) <= _EVIDENCE_BODY_BYTES:
            try:
                payload = json.loads(response.body) if response.body else None
            except (ValueError, UnicodeDecodeError):
                payload = response.body.decode("utf-8", "replace")[:4_000]
        evidence = _evidence(
            prepared, context, evidence_id=self.ids.new_id("ev"), at=self.clock.now(),
            observed=Observation(kind="response", value=payload, status=response.status),
            source=SourceRef(url=wire.record_url or request.url),
            check=CheckOutcome(post=result.verdict, expected=prepared.capability.expected))
        return replace(result, evidence=evidence)


def _nothing_left(context: ExecutionContext, intent_id: str) -> bool:
    """True only when the gate can show no write of this intent was let out."""

    sent = getattr(context.gate, "sent", None)
    return sent is not None and not sent(intent_id)


def commit_index(capability: Capability) -> int:
    """The pause step, or the last human step: the one that makes the change."""

    pause = capability.pause.step if capability.pause is not None else None
    if pause is not None and pause < len(capability.steps) and capability.steps[pause].human is not None:
        return pause
    index = next((i for i in range(len(capability.steps) - 1, -1, -1) if capability.steps[i].human is not None), None)
    if index is None:
        raise WriteRefused(f"{capability.name} has no step that commits it")
    return index


def _commit_step(capability: Capability) -> tuple[HumanStep, Expectation]:
    guided = capability.steps[commit_index(capability)]
    assert guided.human is not None
    return guided.human, guided.expect if guided.expect.exact_parts() else capability.expected


class StepSender:
    """A page write: the one commit click, under the armed gate.

    Why not the executor's ``run_step``: it refuses every write click ("a write
    runs through the write protocol"), so the protocol clicks here, with the
    same page port, write-grade element matching and the gate armed.
    """

    def __init__(self, *, clock: Clock, ids: IdSource) -> None:
        self.clock, self.ids = clock, ids

    def refusal(self, prepared: PreparedWrite) -> str | None:
        if not prepared.expected_requests:
            # Fail closed: without knowing the request, nothing could hold a wrong one.
            return "cannot tell what this click would send, so it is not clicked"
        try:
            _commit_step(prepared.capability)
        except WriteRefused as error:
            return error.reason
        return None

    async def expected(self, prepared: PreparedWrite,
                       context: ExecutionContext) -> tuple[ExpectedRequest, ...]:
        if reason := self.refusal(prepared):
            raise WriteRefused(reason)
        return prepared.expected_requests

    async def send(self, prepared: PreparedWrite, context: ExecutionContext) -> SendResult:
        page = context.page
        step, expect = _commit_step(prepared.capability)
        if page is None or step.target is None:
            return SendResult(Delivery.NOT_SENT, "there is no page to click on")
        await page.settle()
        resolution = await page.resolve(step.target, write=True)
        if resolution.handle is None:
            return SendResult(Delivery.NOT_SENT, "the button that commits is not on the page")
        before = {r.id for r in await page.captured_requests()}
        report = await page.act(step, resolution.handle)
        await page.settle(expect=expect if expect.exact_parts() else None)
        verdict = (await page.check(expect)).verdict if expect.exact_parts() else Verdict.UNSURE
        new = [r for r in [*await page.captured_requests(), *report.requests] if r.id not in before]
        writes = [r for r in new if not r.held and r.method.upper() not in ("GET", "HEAD", "OPTIONS")]
        if verdict is not Verdict.PASSED and _nothing_left(context, prepared.intent_id):
            delivery, detail = Delivery.NOT_SENT, "nothing left the page"
        elif verdict is Verdict.PASSED:
            delivery, detail = Delivery.ACCEPTED, "the page shows success"
        elif writes and all(r.status is not None and 400 <= r.status < 500 and r.status not in _AMBIGUOUS_STATUSES
                            for r in writes):
            delivery, detail = Delivery.REJECTED, f"the site refused it ({writes[-1].status})"
        else:
            delivery, detail = Delivery.UNKNOWN, "the page does not show whether it happened"
        evidence = _evidence(
            prepared, context, evidence_id=self.ids.new_id("ev"), at=self.clock.now(),
            observed=Observation(kind="page", status=writes[-1].status if writes else None),
            source=SourceRef(url=await page.url() or None, request_id=writes[-1].id if writes else None),
            check=CheckOutcome(post=verdict, expected=expect if expect.exact_parts() else None))
        return SendResult(delivery, detail, verdict=verdict, evidence=evidence)


class McpToolResult(Protocol):
    @property
    def is_error(self) -> bool: ...
    @property
    def structured(self) -> Any: ...
    @property
    def detail(self) -> str: ...
    @property
    def refused(self) -> bool: ...
    @property
    def lost(self) -> bool: ...


class McpToolCaller(Protocol):
    async def call(self, server_id: str, tool: str, arguments: Mapping[str, Any], *, intent_id: str | None,
                   identity: IdentityMode, timeout_s: float) -> McpToolResult: ...


def _without(value: Any, secrets: Mapping[str, str]) -> Any:
    """``value`` with every secret in it replaced by its handle."""

    if isinstance(value, str):
        for secret, handle in secrets.items():
            value = value.replace(secret, handle)
        return value
    if isinstance(value, Mapping):
        return {_without(k, secrets): _without(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without(v, secrets) for v in value]
    return value


class McpSender:
    """A tool call on an admitted MCP server; the caller's transport holds the intent."""

    def __init__(self, caller: McpToolCaller, *, clock: Clock, ids: IdSource, timeout_s: float = 90.0,
                 vault: Any = None) -> None:
        self.caller, self.clock, self.ids, self.timeout_s, self.vault = caller, clock, ids, timeout_s, vault

    def refusal(self, prepared: PreparedWrite) -> str | None:
        """A secret goes to a tool only when the person typed it in the task and the tool's argument is for it."""

        typed = {p.name for p in prepared.capability.params if p.ty.get("format") == "password"}
        for name, arg in prepared.args.items():
            if arg.handle is not None and (self.vault is None or name not in typed
                                           or not arg.handle.startswith("secret:goal_")):
                return "secrets are not passed to an MCP server"
        return None

    async def _release(self, handle: str, server_id: str) -> str:
        """The typed secret, released to that one server's host and no other."""

        servers = getattr(self.caller, "servers", None)
        server = await servers.get_server(server_id) if servers is not None else None
        host = urlsplit(server.artifact).hostname if server is not None else None
        if not host:
            raise WriteRefused("the server's address is not known, so no secret goes to it")
        if self.vault.scope_of(handle)["domain"] is None:  # one typed into the goal has no host yet
            self.vault.bind(handle, domain=host, purposes=("write",))
        return str((await self.vault.release(handle, domain=host, purpose="write")).get_secret_value())

    async def expected(self, prepared: PreparedWrite, context: ExecutionContext) -> None:
        return None

    async def send(self, prepared: PreparedWrite, context: ExecutionContext) -> SendResult:
        binding = prepared.capability.binding
        assert isinstance(binding, McpBinding)
        if why := self.refusal(prepared):
            return SendResult(Delivery.NOT_SENT, why)
        arguments = {name: jsonable(arg.value) for name, arg in prepared.args.items() if arg.handle is None}
        secrets: dict[str, str] = {}
        try:
            for name, arg in prepared.args.items():
                if arg.handle is not None:
                    arguments[name] = await self._release(arg.handle, binding.server)
                    secrets[arguments[name]] = arg.handle
        except (LookupError, PermissionError) as error:
            return SendResult(Delivery.NOT_SENT, f"the vault did not release a secret: {error}")
        result = await self.caller.call(binding.server, binding.tool, arguments, intent_id=prepared.intent_id,
                                        identity=prepared.capability.identity, timeout_s=self.timeout_s)
        # a reply that repeats a secret is never kept or shown to a model
        detail, raw = str(_without(result.detail, secrets)), _without(result.structured, secrets)
        if result.refused:
            return SendResult(Delivery.NOT_SENT, detail or "the tool call was refused")
        if result.lost:
            return SendResult(Delivery.UNKNOWN, detail or "no reply from the server")
        structured = raw if isinstance(raw, Mapping) else {}
        record_id = next((str(structured[k]) for k in _RECORD_ID_KEYS if structured.get(k) not in (None, "")), None)
        delivery = Delivery.REJECTED if result.is_error else Delivery.ACCEPTED
        evidence = _evidence(
            prepared, context, evidence_id=self.ids.new_id("ev"), at=self.clock.now(),
            observed=Observation(kind="response", value=raw, text=detail[:2000] or None),
            source=SourceRef(), check=CheckOutcome())
        return SendResult(delivery, detail, record_id, dict(structured), Verdict.UNSURE, evidence)


class AutoSender:
    """The sender for a command's binding: request, MCP tool or page step."""

    def __init__(self, *, http: HttpSender | None = None, mcp: McpSender | None = None,
                 step: StepSender | None = None, form: Sender | None = None) -> None:
        self.http, self.mcp, self.step, self.form = http, mcp, step, form

    def _pick(self, capability: Capability) -> Sender:
        if isinstance(capability.binding, (HttpBinding, GraphQlBinding)):
            sender: Sender | None = self.http
        elif isinstance(capability.binding, McpBinding):
            sender = self.mcp
        elif isinstance(capability.binding, FormBinding):
            sender = self.form
        elif capability.binding is None and (capability.layouts or capability.steps):
            sender = self.step
        else:
            sender = None
        if sender is None:
            raise WriteRefused(f"{capability.name} cannot be committed here (no sender for its binding)")
        return sender

    def sign_in_needed(self, capability: Capability) -> str | None:
        """Where the person has to sign in first: a published write that needs a session we do not hold."""

        binding = capability.binding
        if not isinstance(binding, HttpBinding) or capability.auth is AuthRequirement.NONE \
                or capability.identity is not IdentityMode.PERSON_SESSION or self.http is None \
                or self.http.credentials is None or self.http.credentials.handle_for(capability) is not None \
                or any("{secret:" in v or "{vault:" in v for v in binding.headers.values()):
            return None
        return origin_of(binding.url.replace("{", "").replace("}", "")) + "/"

    def refusal(self, prepared: PreparedWrite) -> str | None:
        try:
            sender = self._pick(prepared.capability)
        except WriteRefused as error:
            return error.reason
        check = getattr(sender, "refusal", None)
        return check(prepared) if check is not None else None

    async def expected(self, prepared: PreparedWrite,
                       context: ExecutionContext) -> tuple[ExpectedRequest, ...] | None:
        return await self._pick(prepared.capability).expected(prepared, context)

    async def send(self, prepared: PreparedWrite, context: ExecutionContext) -> SendResult:
        return await self._pick(prepared.capability).send(prepared, context)


__all__ += ["McpToolCaller", "McpToolResult"]
