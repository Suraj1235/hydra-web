"""A fake model endpoint and small commands for the model tests."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from hydra_aci.core.model import HttpReply
from hydra_aci.core.schema import Capability, OperationKey, OperationVerb, OutputSchema, SideEffect, SourcePolicy
from hydra_aci.core.testing import make_capability, make_param


class FakeTransport:
    """Queued replies (or errors); every request is recorded."""

    def __init__(self, *replies: HttpReply | Exception) -> None:
        self.replies = list(replies)
        self.sent: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    async def post(self, url: str, headers: Mapping[str, str], body: bytes, *, timeout_s: float) -> HttpReply:
        self.sent.append((url, dict(headers), json.loads(body)))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def openai(text: str, *, finish: str = "stop", usage: dict[str, Any] | None = None,
           timings: dict[str, Any] | None = None) -> HttpReply:
    body: dict[str, Any] = {"choices": [{"message": {"content": text}, "finish_reason": finish}],
                            "usage": usage or {"prompt_tokens": 100, "completion_tokens": 10}}
    if timings:
        body["timings"] = timings
    return HttpReply(200, json.dumps(body).encode())


def anthropic(text: str, *, stop: str = "end_turn", usage: dict[str, Any] | None = None) -> HttpReply:
    body = {"content": [{"type": "text", "text": text}], "stop_reason": stop,
            "usage": usage or {"input_tokens": 40, "cache_read_input_tokens": 60, "output_tokens": 10}}
    return HttpReply(200, json.dumps(body).encode())


def error(status: int, message: str, **headers: str) -> HttpReply:
    return HttpReply(status, json.dumps({"error": {"message": message}}).encode(), headers)


def read(name: str, *params: str, description: str = "") -> Capability:
    key = OperationKey(site="shop.example", side_effect=SideEffect.READ, verb=OperationVerb.SEARCH,
                       entity=name.title().replace("_", ""))
    return make_capability(key=key, name=f"shop.{name}", description=description or f"Read {name}.",
                           params=tuple(make_param(p, "string", policy=SourcePolicy.GOAL) for p in params),
                           output=OutputSchema(schema_={"type": "object", "properties": {"id": {"type": "string"}}}))
