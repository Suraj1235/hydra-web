"""The plugged model: any OpenAI-compatible, Anthropic-style or local server.

Why one base class: the four calls render the same blocks and validate the same
way whatever the provider, so only the wire format differs. A grammar or JSON
schema is used where the server takes it, dropped (and remembered per call kind)
when it refuses, and every reply is validated anyway, because servers may accept
a schema and ignore it (llama.cpp issue 19051). A transport failure or a
retryable status is retried once. Keys come from the caller or a vault handle
released at the call, and never appear in errors.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from pydantic import SecretStr, ValidationError

from ..plan.grammar import control_flow, plan_grammar, repair_grammar
from ..plan.repair import parse_repair
from ..ports import (ChooseReply, ChooseRequest, Clock, ModelUsage, PlanReply, PlanRequest, RepairReply,
                     RepairRequest, SecretVault, Sentence, StepReply, StepRequest, WriteReply, WriteRequest)
from ..schema import (CountChange, ElementDescriptor, Expectation, HydraError, ValuePredicate, constants,
                      redact_text)
from .prompts import (CallKind, Prompt, choose_prompt, plan_prompt, repair_prompt, review_prompt, step_prompt,
                      write_prompt)
from .transport import HttpReply, HttpxTransport, Transport, TransportError, TransportRefused

Structured = Literal["auto", "gbnf", "json_schema", "none"]
RETRY_STATUSES: Final = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
MAX_RETRY_AFTER_S: Final = 30.0
MAX_TOKENS: Final[Mapping[CallKind, int]] = {CallKind.PLAN: 512, CallKind.REPAIR: 160, CallKind.CHOOSE: 160,
                                              CallKind.WRITE: 2048, CallKind.EXTRACT: 256,
                                              CallKind.STEP: 700, CallKind.REVIEW: 300}
# Finish reasons that mean the reply was cut off: a truncated program may have
# lost its pause or its last steps, so it is never run.
TRUNCATED: Final = frozenset({"length", "max_tokens", "model_context_window_exceeded"})
# Request fields a server may refuse outright; anything else refused is about this
# call's schema and is remembered per call kind (never for extraction).
_SERVER_FIELDS: Final = frozenset({"temperature", "max_tokens", "chat_template_kwargs", "cache_control"})


class ModelError(HydraError):
    """The model call failed; ``code`` says how, ``usage`` what it still cost."""

    code = "model_error"

    def __init__(self, message: str, *, usage: ModelUsage | None = None, field: str | None = None) -> None:
        super().__init__(message, field=field)
        self.usage = usage or ModelUsage(requests=0)


class ModelUnavailable(ModelError):
    code = "model_unavailable"


class ModelRejected(ModelError):
    code = "model_rejected"


class ModelOutputError(ModelError):
    code = "model_output"


@dataclass(frozen=True)
class Completion:
    text: str
    usage: ModelUsage
    finish: str | None = None


@dataclass(frozen=True)
class PersonChoice(ChooseReply):
    """The goal does not decide between the options: ask the person (SUR-21)."""

    needs_person: bool = True


def _sum(left: ModelUsage, right: ModelUsage) -> ModelUsage:
    return ModelUsage(left.input_tokens + right.input_tokens, left.cached_input_tokens + right.cached_input_tokens,
                      left.output_tokens + right.output_tokens, left.requests + right.requests,
                      left.wall_ms + right.wall_ms)


def parse_json_object(text: str) -> dict[str, Any]:
    """The outermost JSON object in a reply (reasoning and fences removed)."""

    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the reply")
    value = json.loads(text[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


_EXPECT_KINDS: Final = ["url", "element", "gone", "text", "value", "count", "none"]
_EXPECT_SCHEMA: Final = {"type": "object", "properties": {
    "kind": {"type": "string", "enum": _EXPECT_KINDS}, "value": {"type": "string"}, "role": {"type": "string"}},
    "required": ["kind", "value", "role"], "additionalProperties": False}
_WRITE_SCHEMA: Final = {"type": "object", "properties": {"sentences": {"type": "array", "items": {
    "type": "object", "properties": {"text": {"type": "string"},
                                     "evidence": {"type": "array", "items": {"type": "string"}}},
    "required": ["text", "evidence"], "additionalProperties": False}}},
    "required": ["sentences"], "additionalProperties": False}


def choose_schema(ids: list[str], *, point: bool = False) -> dict[str, Any]:
    properties: dict[str, Any] = {"choice": {"type": "string", "enum": [*ids, "none", "ask"]},
                                  "expect": _EXPECT_SCHEMA}
    if point:
        properties["point"] = {"type": "array", "items": {"type": "integer"}}
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def to_expectation(data: Mapping[str, Any]) -> Expectation:
    """The vocabulary form; anything it cannot say is weak (SPN-65)."""

    kind, value = data.get("kind"), str(data.get("value") or "").strip()
    role = re.sub(r"[^a-z0-9-]", "", str(data.get("role") or "").lower()) or "button"
    try:
        if value and kind == "url":
            return Expectation(url=value)
        if value and kind == "element":
            return Expectation(element=ElementDescriptor(role=role, name=value))
        if value and kind == "gone":
            return Expectation(element_gone=ElementDescriptor(role=role, name=value))
        if value and kind == "text":
            return Expectation(region_text=("main", value))
        if value and kind == "value":
            return Expectation(value=ValuePredicate(expected=value))
        if kind == "count":
            direction = value.lower()
            change: Literal["increase", "decrease", "change"] = \
                "increase" if direction == "increase" else "decrease" if direction == "decrease" else "change"
            return Expectation(count=CountChange(region="main", change=change))
    except ValidationError:
        pass
    return Expectation(text=value[:500] or None)


class BaseProvider:
    """The four calls of :class:`~hydra_aci.core.ports.ModelProvider` over :meth:`complete`."""

    name = "model"
    supports_images = False
    supports_steps = True  # it can drive the step-by-step agent
    # A hosted model reads a whole page well: a question about a site nobody has worked on is answered from its
    # pages at once, and discovery is kept for changes and for sites seen before.
    reads_pages_first = False
    supports_programs = True  # it can write a tool program (plan/script.py)

    def __init__(self, *, structured: Structured = "auto", max_tokens: Mapping[CallKind, int] | None = None) -> None:
        self.structured = structured
        self.max_tokens = {**MAX_TOKENS, **(max_tokens or {})}

    async def complete(self, prompt: Prompt, *, schema: Mapping[str, Any] | None = None, grammar: str | None = None,
                       max_tokens: int, image: bytes | None = None) -> Completion:
        raise NotImplementedError

    async def _validated(self, prompt: Prompt, check: Callable[[str], Any], *,
                         schema: Mapping[str, Any] | None = None, grammar: str | None = None,
                         image: bytes | None = None) -> tuple[Any, str, ModelUsage]:
        """``check`` the reply; one more try naming the problem when it raises ``ValueError``."""

        usage = ModelUsage(requests=0)
        error = ""
        limit = self.max_tokens[prompt.kind]
        for _attempt in range(2):
            asked = prompt if not error else Prompt(prompt.kind, prompt.stable,
                                                    f"{prompt.variable}\n\nYour reply was invalid: {error}. "
                                                    "Reply again, in the format asked for, and nothing else.")
            reply = await self.complete(asked, schema=schema, grammar=grammar, max_tokens=limit, image=image)
            usage = _sum(usage, reply.usage)
            if reply.finish in TRUNCATED:
                error = "it was cut off; be shorter"
                limit *= 2  # a reply that needed the room gets it once
                continue
            try:
                return check(reply.text), reply.text, usage
            except ValueError as exc:
                error = str(exc)[:200]
        raise ModelOutputError(f"the {prompt.kind.value} reply is invalid: {error}", usage=usage)

    async def _structured(self, prompt: Prompt, schema: Mapping[str, Any], *, image: bytes | None = None) \
            -> tuple[dict[str, Any], ModelUsage]:
        """A JSON object that satisfies ``schema``."""

        def check(text: str) -> dict[str, Any]:
            value = parse_json_object(text)
            problems = [e.message for e in Draft202012Validator(schema).iter_errors(value)]
            if problems:
                raise ValueError(problems[0])
            return value

        value, _, usage = await self._validated(prompt, check, schema=schema, image=image)
        return value, usage

    async def plan(self, request: PlanRequest) -> PlanReply:
        """The program text; :mod:`~hydra_aci.core.plan` parses, checks and retries it."""

        prompt = plan_prompt(request)
        branches, loops = control_flow(request.goal)
        grammar = plan_grammar(request.capabilities, list(request.inputs), human=bool(request.page_summary),
                               branches=branches or bool(request.page_summary), loops=loops)
        several = len({c.site for c in request.capabilities}) > 1  # a goal across sites needs a longer program
        limit = self.max_tokens[CallKind.PLAN] * (2 if several else 1)
        reply = await self.complete(prompt, grammar=grammar, max_tokens=limit)
        if reply.finish in TRUNCATED:
            raise ModelOutputError("the program was cut off; write a shorter one", usage=reply.usage)
        return PlanReply(program=reply.text, usage=reply.usage)

    async def repair(self, request: RepairRequest) -> RepairReply:
        """One or two operations over the candidates, validated here (SUR-19)."""

        ids = [o.id for o in request.candidates]
        _, text, usage = await self._validated(repair_prompt(request), lambda reply: parse_repair(reply, ids),
                                               grammar=repair_grammar(ids))
        return RepairReply(program=text, usage=usage)

    async def choose(self, request: ChooseRequest) -> ChooseReply:
        ids = [o.id for o in request.options]
        image = request.image if self.supports_images else None
        data, usage = await self._structured(choose_prompt(request), choose_schema(ids, point=image is not None),
                                             image=image)
        if data["choice"] == "ask" and "ask" not in ids:
            return PersonChoice(choice=None, usage=usage)
        choice = None if data["choice"] == "none" and "none" not in ids else str(data["choice"])
        point = data.get("point")
        coordinates = (int(point[0]), int(point[1])) if isinstance(point, list) and len(point) == 2 else None
        expect = to_expectation(data["expect"]) if choice is not None or coordinates else None  # a point is a choice
        return ChooseReply(choice=choice, expect=expect, point=coordinates, usage=usage)

    async def step(self, request: StepRequest, *, today: date | None = None) -> StepReply:
        """One action of the step-by-step agent: a JSON object naming it."""

        def check(text: str) -> dict[str, Any]:
            value = parse_json_object(text)
            if not isinstance(value.get("action"), str):
                raise ValueError('the reply needs an "action"')
            nested = value.get("arguments") or value.get("args")
            return {**nested, **value} if isinstance(nested, dict) else value

        value, _, usage = await self._validated(step_prompt(request, today=today), check)
        return StepReply(action=value, usage=usage)

    async def review(self, request: StepRequest, *, today: date | None = None) -> StepReply:
        """Whether the pages support an answer: a JSON object with ``supported`` and ``reason``."""

        def check(text: str) -> dict[str, Any]:
            value = parse_json_object(text)
            if not isinstance(value.get("supported"), bool):
                raise ValueError('the reply needs a "supported" of true or false')
            return value

        value, _, usage = await self._validated(review_prompt(request, today=today), check)
        return StepReply(action=value, usage=usage)

    async def write(self, request: WriteRequest) -> WriteReply:
        """Sentences citing fact ids; unknown ids are dropped, truth/ checks the rest."""

        data, usage = await self._structured(write_prompt(request), _WRITE_SCHEMA)
        known = {f.value.evidence for f in request.facts}
        sentences = tuple(Sentence(text=s["text"], evidence=tuple(e for e in s["evidence"] if e in known))
                          for s in data["sentences"] if s["text"].strip())
        return WriteReply(sentences=sentences, usage=usage)


_LIMITS: dict[tuple[int, str], asyncio.Semaphore] = {}


def _limit(address: str) -> asyncio.Semaphore:
    """At most four calls in flight per model address (SPN-115)."""

    key = (id(asyncio.get_running_loop()), address)
    if key not in _LIMITS:
        _LIMITS[key] = asyncio.Semaphore(constants.MODEL_CALLS_AT_ONCE_PER_ADDRESS)
    return _LIMITS[key]


class HttpProvider(BaseProvider):
    """The wire part shared by both API styles: auth, retry, adaptation."""

    reads_pages_first = True

    def __init__(self, base_url: str, model: str, *, api_key: SecretStr | None = None,
                 vault: SecretVault | None = None, key_handle: str | None = None, transport: Transport | None = None,
                 structured: Structured = "auto", supports_images: bool = False, timeout_s: float = 120.0,
                 max_tokens: Mapping[CallKind, int] | None = None, clock: Clock | None = None) -> None:
        super().__init__(structured=structured, max_tokens=max_tokens)
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.name = model
        self.supports_images = supports_images
        self.timeout_s = timeout_s
        self.transport = transport or HttpxTransport()
        self.clock = clock
        self._api_key = api_key
        self._vault = vault
        self._key_handle = key_handle
        self.dropped: set[str] = set()  # request fields this server refused
        self.http_requests = 0  # every request sent, retries included

    async def _key(self) -> SecretStr | None:
        if self._vault is not None and self._key_handle:
            host = urlsplit(self.base_url).hostname or ""
            return await self._vault.release(self._key_handle, domain=host, purpose="model")
        return self._api_key

    async def _sleep(self, seconds: float) -> None:
        if self.clock is not None:
            await self.clock.sleep(seconds)
        else:
            await asyncio.sleep(seconds)

    async def _post(self, url: str, headers: dict[str, str], body: dict[str, Any]) -> HttpReply:
        """One request with one retry."""

        data = json.dumps(body, ensure_ascii=False).encode()
        last = "no reply"
        for attempt in (1, 2):
            self.http_requests += 1
            try:
                async with _limit(self.base_url):
                    reply = await self.transport.post(url, headers, data, timeout_s=self.timeout_s)
            except TransportRefused as exc:
                raise ModelRejected(str(exc)) from exc
            except TransportError as exc:
                last = str(exc)
                if attempt == 1:
                    await self._sleep(1.0)
                continue
            if reply.status not in RETRY_STATUSES or attempt == 2:
                return reply
            after = reply.headers.get("retry-after", "")
            await self._sleep(min(float(after) if after.replace(".", "", 1).isdigit() else 1.0, MAX_RETRY_AFTER_S))
        raise ModelUnavailable(f"the model endpoint did not answer: {redact_text(last)}")

    async def _call(self, url: str, headers: dict[str, str], kind: CallKind,
                    build: Callable[[Callable[[str], bool]], dict[str, Any]],
                    adaptable: Mapping[str, str]) -> tuple[dict[str, Any], int]:
        """POST ``build(off)``; when a 400 names an optional field, turn it off and resend.

        Returns the JSON reply and the wall time in milliseconds.
        """

        started = time.monotonic()
        local: set[str] = set()

        def key(field: str) -> str:
            return field if field in _SERVER_FIELDS else f"{field}:{kind.value}"

        def off(field: str) -> bool:
            return key(field) in self.dropped or field in local

        for _ in range(len(adaptable) + 1):
            reply = await self._post(url, headers, build(off))
            text = reply.body.decode("utf-8", errors="replace")
            if reply.status == 200:
                try:
                    data = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise ModelOutputError("the model endpoint did not return JSON") from exc
                if not isinstance(data, dict):
                    raise ModelOutputError("the model endpoint did not return a JSON object")
                return data, int((time.monotonic() - started) * 1000)
            lowered = text.lower()
            refused = next((name for word, name in adaptable.items() if word in lowered and not off(name)), None)
            if reply.status not in (400, 422) or refused is None:
                raise ModelRejected(f"model endpoint status {reply.status}: {redact_text(text[:300])}")
            local.add(refused)
            if refused in _SERVER_FIELDS or kind is not CallKind.EXTRACT:
                self.dropped.add(key(refused))
        raise ModelRejected("the model endpoint refused every form of the request")


class OpenAICompatibleProvider(HttpProvider):
    """``/chat/completions``: OpenAI, vLLM, llama.cpp, OpenRouter and the like.

    ``structured="auto"`` sends a GBNF ``grammar`` with plan and repair calls and
    ``response_format`` with JSON calls, and stops sending whichever a server
    refuses. ``extra_body`` passes server options (e.g. llama.cpp's
    ``chat_template_kwargs``).
    """

    def __init__(self, base_url: str, model: str, *, temperature: float | None = 0.0,
                 extra_body: Mapping[str, Any] | None = None, **options: Any) -> None:
        super().__init__(base_url, model, **options)
        self.temperature = temperature
        self.extra_body = dict(extra_body or {})

    async def complete(self, prompt: Prompt, *, schema: Mapping[str, Any] | None = None, grammar: str | None = None,
                       max_tokens: int, image: bytes | None = None) -> Completion:
        key = await self._key()
        headers = {"content-type": "application/json"}
        if key is not None:
            headers["authorization"] = f"Bearer {key.get_secret_value()}"

        def build(off: Callable[[str], bool]) -> dict[str, Any]:
            user: Any = prompt.variable
            if image is not None:
                url = "data:image/png;base64," + base64.b64encode(image).decode()
                user = [{"type": "text", "text": prompt.variable}, {"type": "image_url", "image_url": {"url": url}}]
            body: dict[str, Any] = {"model": self.model, "messages": [{"role": "system", "content": prompt.system},
                                                                     {"role": "user", "content": user}]}
            body["max_completion_tokens" if off("max_tokens") else "max_tokens"] = max_tokens
            if self.temperature is not None and not off("temperature"):
                body["temperature"] = self.temperature
            if grammar and self.structured in ("auto", "gbnf") and not off("grammar"):
                body["grammar"] = grammar
            if schema and self.structured in ("auto", "json_schema") and not off("response_format"):
                body["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": prompt.kind.value, "strict": True, "schema": schema}}
            body.update({k: v for k, v in self.extra_body.items() if not off(k)})
            return body

        adaptable = {"grammar": "grammar", "response_format": "response_format", "json_schema": "response_format",
                     "temperature": "temperature", "max_completion_tokens": "max_tokens", "max_tokens": "max_tokens",
                     "chat_template_kwargs": "chat_template_kwargs"}
        data, wall = await self._call(f"{self.base_url}/chat/completions", headers, prompt.kind, build, adaptable)
        try:
            choice = data["choices"][0]
            message = choice["message"]
            text = message.get("content") or ""
            refusal = message.get("refusal")
            finish = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ModelOutputError("the reply has no message") from exc
        usage = data.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        timings = data.get("timings") or {}
        used = ModelUsage(input_tokens=int(usage.get("prompt_tokens") or 0),
                          cached_input_tokens=int(details.get("cached_tokens") or timings.get("cache_n") or 0),
                          output_tokens=int(usage.get("completion_tokens") or 0), requests=1, wall_ms=wall)
        if refusal and not text:
            raise ModelRejected("the model refused the request", usage=used)
        return Completion(text, used, finish)


class AnthropicProvider(HttpProvider):
    """``/v1/messages``. No sampling parameters (current API versions refuse them);
    the capability block carries the cache breakpoint, and JSON calls use
    ``output_config.format``."""

    def __init__(self, model: str, *, base_url: str = "https://api.anthropic.com", version: str = "2023-06-01",
                 **options: Any) -> None:
        super().__init__(base_url, model, **options)
        self.version = version

    async def complete(self, prompt: Prompt, *, schema: Mapping[str, Any] | None = None, grammar: str | None = None,
                       max_tokens: int, image: bytes | None = None) -> Completion:
        key = await self._key()
        headers = {"content-type": "application/json", "anthropic-version": self.version}
        if key is not None:
            headers["x-api-key"] = key.get_secret_value()

        def build(off: Callable[[str], bool]) -> dict[str, Any]:
            system: list[dict[str, Any]] = [{"type": "text", "text": block} for block in prompt.stable]
            if not off("cache_control"):
                system[-1]["cache_control"] = {"type": "ephemeral"}
            content: Any = prompt.variable
            if image is not None:
                content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                        "data": base64.b64encode(image).decode()}},
                           {"type": "text", "text": prompt.variable}]
            body: dict[str, Any] = {"model": self.model, "max_tokens": max_tokens, "system": system,
                                    "messages": [{"role": "user", "content": content}]}
            if schema and self.structured in ("auto", "json_schema") and not off("output_config"):
                body["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
            return body

        adaptable = {"output_config": "output_config", "cache_control": "cache_control"}
        data, wall = await self._call(f"{self.base_url}/v1/messages", headers, prompt.kind, build, adaptable)
        try:
            text = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
        except (KeyError, TypeError, AttributeError) as exc:
            raise ModelOutputError("the reply has no content") from exc
        usage = data.get("usage") or {}
        cached = int(usage.get("cache_read_input_tokens") or 0)
        total = int(usage.get("input_tokens") or 0) + cached + int(usage.get("cache_creation_input_tokens") or 0)
        used = ModelUsage(total, cached, int(usage.get("output_tokens") or 0), 1, wall)
        if data.get("stop_reason") == "refusal":
            raise ModelRejected("the model refused the request", usage=used)
        return Completion(text, used, data.get("stop_reason"))
