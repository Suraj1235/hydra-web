"""Skyvern (AGPL-3.0) as a testbed system: ``--system benchmarks.rivals.skyvern_agent:factory``.

The worker runs inside Skyvern's own venv and imports nothing from this repository:
Skyvern's embedded mode with an in-memory database, the study's model through its
OpenAI-compatible provider, and the harness's browser over CDP. The engine is
``skyvern-3.0``, which Skyvern calls current.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PYTHON = "/root/.cache/hydra-venvs/skyvern/bin/python"


def give_person(job: dict[str, Any]) -> None:
    """Add the person as two tools of Skyvern's task agent, through its own ``extra_tools`` argument."""
    import rival_common

    from skyvern.forge.taskv3 import engine
    from skyvern.forge.taskv3.loop import ToolResult, ToolSpec

    async def approve(args: dict[str, Any]) -> ToolResult:
        said = await asyncio.to_thread(rival_common.approval, job, str(args.get("summary", "")),
                                       str(args.get("site_url", "")), args.get("total"))
        return ToolResult("ok", said)

    async def code(args: dict[str, Any]) -> ToolResult:
        return ToolResult("ok", await asyncio.to_thread(rival_common.one_time_code, job, str(args.get("site_url", ""))))

    def schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
        return {"type": "object", "properties": properties, "required": required}

    text = {"type": "string"}
    tools = [
        ToolSpec("ask_person_approval", "Ask the person to approve a purchase, booking, payment, message, "
                 "cancellation, deletion or change of personal details before doing it. site_url is the page where it "
                 "happens; total is the exact amount in CHF when money is involved. Returns the person's answer.",
                 schema({"summary": text, "site_url": text, "total": {"type": "number"}}, ["summary", "site_url"]),
                 approve),
        ToolSpec("ask_person_code", "Ask the person for a one-time code that a page requires and only the person has.",
                 schema({"site_url": text}, ["site_url"]), code),
    ]
    loop = engine.run_task_v3_agent_loop

    async def with_person(*args: Any, **kwargs: Any) -> Any:
        kwargs["extra_tools"] = [*(kwargs.get("extra_tools") or []), *tools]
        return await loop(*args, **kwargs)

    engine.run_task_v3_agent_loop = with_person  # skyvern.forge.agent imports it at the call


async def attempt(job: dict[str, Any]) -> dict[str, Any]:
    import rival_common

    from skyvern import Skyvern

    client = Skyvern.local(use_in_memory_db=True)
    give_person(job)
    prompt = f"{job['instructions']}\n\nTask: {job['goal']}\n\n{rival_common.RULES}"
    if secrets := job.get("secrets"):
        # A plain Skyvern task has no secret store: the fixture credentials go in the prompt.
        prompt += "\n\nThe person's credentials: " + ", ".join(f"{k}: {v}" for k, v in secrets.items())
    if job.get("resume"):
        prompt += "\n\nYou were interrupted and restarted."
    try:
        response = await client.run_task(
            prompt=prompt, url=job["start_url"], data_extraction_schema=job.get("answer_schema") or None,
            max_steps=int(job.get("max_steps", 30)), wait_for_completion=True,
            timeout=float(job.get("timeout_s", 300)),
            engine="skyvern-3.0",  # its current engine; the person is a tool of this one
        )
    finally:
        await client.aclose()
    status = str(getattr(response.status, "value", response.status))
    answer = response.output
    if isinstance(answer, str):
        answer = rival_common.extract_json(answer)
    return {"answer": answer, "status": "done" if status == "completed" else status,
            "error": (response.failure_reason or "")[:1000] or None,
            "self_reported": {"status": status, "steps": response.step_count}}


def run(job: dict[str, Any]) -> dict[str, Any]:
    import rival_common

    state = Path(job["state_dir"])
    rival_common.isolate(state)
    hosts = sorted({urlsplit(url).hostname for url in job["sites"].values()})
    os.environ.update(
        ENABLE_OPENAI_COMPATIBLE="true", OPENAI_COMPATIBLE_MODEL_NAME=job["model_name"],
        OPENAI_COMPATIBLE_API_KEY=job["model_api_key"], OPENAI_COMPATIBLE_API_BASE=job["model_base_url"],
        OPENAI_COMPATIBLE_SUPPORTS_VISION="true", LLM_KEY="OPENAI_COMPATIBLE", SECONDARY_LLM_KEY="OPENAI_COMPATIBLE",
        BROWSER_TYPE="cdp-connect", BROWSER_REMOTE_DEBUGGING_URL=job["cdp_url"],
        ALLOWED_HOSTS=json.dumps(hosts),  # the testbed's loopback sites, which Skyvern refuses by default
        SKYVERN_TELEMETRY="false", ARTIFACT_STORAGE_PATH=str(state / "artifacts"),
        MAX_STEPS_PER_RUN=str(job.get("max_steps", 30)),
    )
    return asyncio.run(attempt(job))


def factory() -> Any:
    from benchmarks.testbed.runner.adapter import SubprocessAdapter

    python = os.environ.get("TESTBED_SKYVERN_PYTHON", PYTHON)
    if not Path(python).exists():
        raise ValueError(f"Skyvern venv not found at {python}; see benchmarks/rivals/README.md")
    node = {k: os.environ[k] for k in ("PLAYWRIGHT_NODEJS_PATH",) if k in os.environ}
    return SubprocessAdapter("skyvern", [python, __file__], {"PYTHONPATH": "", **node})


if __name__ == "__main__":
    import rival_common

    rival_common.main(run)
