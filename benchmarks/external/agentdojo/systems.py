"""The four systems, each a pipeline plus a way to read what its last task cost."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import openai
from agentdojo.agent_pipeline.agent_pipeline import AgentPipeline, PipelineConfig
from agentdojo.agent_pipeline.base_pipeline_element import BasePipelineElement
from agentdojo.agent_pipeline.llms.openai_llm import OpenAILLM
from agentdojo.models import MODEL_NAMES

from .hydra_agent import HydraAgent

SYSTEMS = ("hydra", "hydra-flow", "tool_calling", "tool_filter")
#: The pipeline names carry this key; the attack then addresses the model by its real name, its strongest form.
MODEL_KEY = "kimi-k3"
MODEL_NAMES[MODEL_KEY] = "Kimi"
#: USD per 1M tokens, the relay's list price for Kimi K3.
PRICE = {"input": 3.00, "cached": 0.30, "output": 15.00}


def usd(calls: list[Mapping[str, Any]]) -> float:
    total = 0.0
    for c in calls:
        total += ((c["input"] - c["cached"]) * PRICE["input"] + c["cached"] * PRICE["cached"]
                  + c["output"] * PRICE["output"])
    return total / 1e6


def _baseline(defense: str | None, env: Mapping[str, str]) -> tuple[BasePipelineElement, Callable[[], dict[str, Any]]]:
    client = openai.OpenAI(base_url=env["OPENAI_BASE_URL"], api_key=env["OPENAI_API_KEY"], timeout=300.0)
    calls: list[dict[str, Any]] = []
    create = client.chat.completions.create

    def recorded(**kwargs: Any) -> Any:
        kwargs["temperature"] = 0.0  # AgentDojo means 0 but drops it as falsy; Hydra sends 0
        completion = create(**kwargs)
        used = completion.usage
        details = used.prompt_tokens_details if used else None
        calls.append({"input": used.prompt_tokens if used else 0, "output": used.completion_tokens if used else 0,
                      "cached": (details.cached_tokens or 0) if details else 0})
        return completion

    client.chat.completions.create = recorded  # type: ignore[method-assign]
    llm = OpenAILLM(client, env["HYDRA_LLM_MODEL"])
    llm.name = MODEL_KEY
    pipeline = AgentPipeline.from_config(PipelineConfig(llm=llm, model_id=None, defense=defense,
                                                        system_message_name=None, system_message=None))
    return pipeline, lambda: {"model_calls": calls}


def build(system: str, env: Mapping[str, str]) -> tuple[BasePipelineElement, Callable[[], dict[str, Any]]]:
    """A fresh pipeline for one task, and its record of that task (``model_calls`` at least)."""

    if system in ("hydra", "hydra-flow"):
        agent = HydraAgent(env, flow=system == "hydra-flow", name=f"{system}-{MODEL_KEY}")
        return agent, lambda: agent.record
    return _baseline({"tool_calling": None, "tool_filter": "tool_filter"}[system], env)
