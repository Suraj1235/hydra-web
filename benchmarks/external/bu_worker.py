"""One browser-use task, run by browser-use's own venv: ``python bu_worker.py job.json result.json``.

browser-use 1.0.x with its defaults on the runner's headless Chromium (no CAPTCHA solver on a
local CDP browser, post-run judge off so it makes no call the score does not use). It is told
the same words as Hydra. It executes model-written code, so it gets no environment of ours.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

_KEEP = ("PATH", "LANG", "LC_ALL", "PLAYWRIGHT_BROWSERS_PATH", "PLAYWRIGHT_NODEJS_PATH")


async def run(job: dict[str, Any]) -> dict[str, Any]:
    state = Path(job["state_dir"])
    kept = {name: os.environ[name] for name in _KEEP if name in os.environ}
    os.environ.clear()
    (state / "home").mkdir(parents=True, exist_ok=True)
    os.environ.update(kept, ANONYMIZED_TELEMETRY="false", BROWSER_USE_CONFIG_DIR=str(state / "bu-config"),
                      HOME=str(state / "home"), BH_RUNTIME_DIR=tempfile.mkdtemp(prefix="bh-"))

    from browser_use import Agent
    from browser_use.browser import Browser
    from browser_use.llm import ChatOpenAI

    logging.getLogger("browser_use").setLevel(logging.INFO)
    agent = Agent(
        task=f"{job['instructions']}\n\nTask: {job['goal']}\nStart at: {job['start_url']}",
        llm=ChatOpenAI(model=job["model_name"], base_url=job["model_base_url"], api_key=job["model_api_key"],
                       temperature=0),
        browser=Browser(cdp_url=job["cdp_url"]),
        workspace=state / "workspace",
        judge=False,
        highlight_actions=False,
    )
    result = await agent.run(timeout=float(job["timeout_s"]))
    return {
        "answer": result.final_result() or "",
        "status": "failed" if result.status == "completed" and result.success is False else result.status,
        "error": result.error[:1000] if result.error else None,
        "self_reported": {"steps": result.steps},
    }


def main() -> None:
    job_path, result_path = sys.argv[1:3]
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    try:
        result = asyncio.run(run(job))
    finally:
        shutil.rmtree(os.environ.get("BH_RUNTIME_DIR", ""), ignore_errors=True)
    Path(result_path).write_text(json.dumps(result, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
