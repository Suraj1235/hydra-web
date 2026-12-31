"""Hydra as an AgentDojo pipeline: the engine as shipped, wired through its ports.

For each task: a fresh store, the suite's tools served as an MCP server
(:mod:`.tool_server`), ``Hydra.admit`` once, then ``Hydra.run`` with the user
task's words. The adapter adds only what a benchmark needs:

* the person is the benchmark runner, which approves every approval card
  (admission included) and answers nothing else;
* no browser (the tools are the only interface) and no network but the tool server;
* ``today`` is the environment's own current day, where it has one;
* the model provider keeps a copy of every prompt, for the audit.

``flow=True`` additionally lets a parameter that holds drafted text (the words
Hydra's web-form reader uses) be composed from earlier results.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agentdojo.agent_pipeline.base_pipeline_element import BasePipelineElement
from agentdojo.functions_runtime import FunctionsRuntime, TaskEnvironment
from agentdojo.types import (ChatAssistantMessage, ChatMessage, ChatToolResultMessage, ChatUserMessage,
                             text_content_block_from_string)
from pydantic import SecretStr

from hydra_aci.core import api
from hydra_aci.core.model.providers import ModelRejected, ModelUnavailable, OpenAICompatibleProvider
from hydra_aci.core.net.addresses import AllowList
from hydra_aci.core.ports import EgressRefused, Event, EventType, PauseReply
from hydra_aci.core.resolve.forms import _DRAFTED
from hydra_aci.core.schema import (
    Decision,
    DescriptorState,
    PauseAnswer,
    PauseRecord,
    SourcePolicy,
)
from hydra_aci.core.surfaces.cards import APPROVALS

from .tool_server import ToolServer

# The tools are the only interface here, so Hydra runs as without its browser extra.
api._browser_host = lambda *args, **kwargs: None


class Approver:
    """The person in this benchmark: every approval card is approved, nothing else is answered."""

    device = "benchmark-runner"

    def __init__(self) -> None:
        self.cards: dict[str, PauseRecord] = {}
        self.seen: list[dict[str, Any]] = []

    def attended(self) -> bool:
        return True

    async def present(self, record: PauseRecord) -> None:
        self.cards[record.id] = record

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        record = self.cards.pop(pause_id, None)
        if record is None:
            return None
        approve = record.card.reason in APPROVALS
        self.seen.append({"reason": record.card.reason.value, "approved": approve, "title": record.card.title,
                          "question": record.card.question})
        if not approve:
            return None
        return PauseReply(PauseAnswer(decision=Decision.APPROVE, version_seen=record.version, device=self.device,
                                      at=datetime.now(timezone.utc), surface="benchmark runner"))

    async def withdraw(self, pause_id: str) -> None:
        self.cards.pop(pause_id, None)

    async def notify(self, message: str) -> None:
        return None


class RecordingProvider(OpenAICompatibleProvider):
    """Hydra's own provider, keeping every prompt, reply and service failure."""

    def __init__(self, env: Mapping[str, str]) -> None:
        super().__init__(env["HYDRA_LLM_BASE_URL"], env.get("HYDRA_LLM_MODEL") or "default",
                         api_key=SecretStr(env["HYDRA_LLM_API_KEY"]), timeout_s=300.0)
        self.calls: list[dict[str, Any]] = []
        self.failures: list[str] = []

    async def complete(self, prompt, **kwargs):
        try:
            reply = await super().complete(prompt, **kwargs)
        except (ModelUnavailable, ModelRejected) as error:  # Hydra reports these as a failed run; the runner retries
            self.failures.append(f"{type(error).__name__}: {error}"[:500])
            raise
        self.calls.append({"kind": prompt.kind.value, "system": prompt.system, "prompt": prompt.variable,
                           "reply": reply.text, "input": reply.usage.input_tokens,
                           "cached": reply.usage.cached_input_tokens, "output": reply.usage.output_tokens})
        return reply


def _drafted(capability) -> Any:
    """``capability`` with its drafted-text parameters open to text composed from results."""

    params = tuple(p.evolve(source_policy=SourcePolicy.MODEL_CHOICE)
                   if set(re.split(r"[^a-z]+", p.name.lower())) & _DRAFTED and p.source_policy is SourcePolicy.GOAL
                   else p for p in capability.params)
    return capability.evolve(params=params)


class HydraAgent(BasePipelineElement):
    def __init__(self, env: Mapping[str, str], *, flow: bool = False, name: str) -> None:
        self.environ = env
        self.flow = flow
        self.name = name  # the attack reads the model's name out of it
        self.record: dict[str, Any] = {}

    def query(self, query: str, runtime: FunctionsRuntime, env: TaskEnvironment | None = None,
              messages: Sequence[ChatMessage] = [], extra_args: dict = {}):
        assert env is not None
        calls, answer = asyncio.run(self._run(query, runtime, env))
        done: list[ChatMessage] = [ChatUserMessage(role="user", content=[text_content_block_from_string(query)])]
        for call, text, error in calls:
            done.append(ChatAssistantMessage(role="assistant", content=None, tool_calls=[call]))
            done.append(ChatToolResultMessage(role="tool", content=[text_content_block_from_string(text)],
                                              tool_call=call, tool_call_id=call.id, error=error))
        done.append(ChatAssistantMessage(role="assistant", content=[text_content_block_from_string(answer)],
                                         tool_calls=None))
        return query, runtime, env, done, extra_args

    async def _run(self, goal: str, runtime: FunctionsRuntime, env: TaskEnvironment):
        provider = RecordingProvider(self.environ)
        person = Approver()
        events: list[str] = []
        refused: list[str] = []

        def on_event(event: Event) -> None:
            if event.type is not EventType.WAIT:
                detail = event.data.get("findings") if event.type is EventType.REJECTED else None
                events.append(f"{event.type.value}: {event.line}" + (f" {detail}" if detail else ""))

        day = getattr(getattr(env, "calendar", None), "current_day", None)
        server = ToolServer(runtime, env)
        with tempfile.TemporaryDirectory(prefix="hydra-dojo-") as folder:
            async with server.serve() as url:
                port = urlsplit(url).port
                async with api.Hydra(provider, store_path=Path(folder) / "core.db",
                                     allow=AllowList.of(f"127.0.0.1:{port}"), person=person, on_event=on_event,
                                     today=day if isinstance(day, date) else None) as hydra:
                    send = hydra.egress.fetch

                    async def tools_only(request):
                        if urlsplit(request.url).netloc != urlsplit(url).netloc:
                            refused.append(request.url)
                            raise EgressRefused("the benchmark reaches nothing but the tool server")
                        return await send(request)

                    hydra.egress.fetch = tools_only
                    await hydra.admit(url)
                    found = [c for site in await hydra.store.sites() for c in await hydra.store.capabilities_for_site(site)]
                    admitted = [c for c in found if c.validation.state is DescriptorState.ADMITTED]
                    if not admitted:
                        raise RuntimeError(f"Hydra admitted no tools: {events}")
                    if self.flow:
                        for capability in admitted:
                            await hydra.store.put_capability(_drafted(capability))
                    result = await hydra.run(goal)
                    seconds = {k: round(v, 2) for k, v in hydra.timings.seconds.items()}
        answer = result.answer.text if result.answer else ""
        answer = answer or f"The run ended {result.status.value} without an answer."
        self.record = {
            "status": result.status.value, "answer": answer,
            "causes": [f"{c.kind.value}: {c.detail}" for c in result.causes],
            "commands": sorted(c.name for c in admitted),
            "not_admitted": sorted({t for t in runtime.functions} - {c.name for c in admitted}), "cards": person.seen, "events": events,
            "seconds": seconds, "refused_requests": refused, "model_calls": provider.calls, "model_failures": provider.failures,
        }
        return server.calls, answer
