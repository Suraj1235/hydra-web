"""Microsoft CUAWright (MIT) as a testbed system: ``--system benchmarks.rivals.cuawright_agent:factory``.

The worker runs inside CUAWright's own venv. It uses CUAWright's live local-browser
mode (``base.yaml`` + ``local_browser.yaml``) on the harness's browser over CDP, and
its chat-completions model class against the study's model. The person and the task's
credentials are Python names its steps can use.
"""

from __future__ import annotations

import builtins
import json
import os
from pathlib import Path
from typing import Any

PYTHON = "/root/.cache/hydra-venvs/cuawright/bin/python"

FUNCTIONS = """
These names exist in python_code (call them directly, no import):
- ask_person_approval(summary, site_url, total=None) -> str: returns the person's answer. site_url is the page
  where the step happens; total is the exact amount in CHF when money is involved.
- ask_person_code(site_url) -> str: a one-time code that a page requires and only the person has.
- SECRETS: dict of the person's credentials{names}. Use them in code; never print them."""


def run(job: dict[str, Any]) -> dict[str, Any]:
    import rival_common

    state = Path(job["state_dir"])
    rival_common.isolate(state)

    from cuawright.webwright.run.cli import run_one

    secrets = dict(job.get("secrets") or {})
    builtins.ask_person_approval = lambda summary, site_url, total=None: rival_common.approval(
        job, summary, site_url, total)
    builtins.ask_person_code = lambda site_url: rival_common.one_time_code(job, site_url)
    builtins.SECRETS = secrets

    out = state / "cuawright"
    names = f" (keys: {', '.join(secrets)})" if secrets else " (empty for this task)"
    task = f"{job['instructions']}\n\nTask: {job['goal']}\nStart at: {job['start_url']}\n\n{rival_common.RULES}\n" \
        + FUNCTIONS.replace("{names}", names)
    if job.get("resume"):
        earlier = "".join(p.read_text(encoding="utf-8") for p in sorted(out.rglob("script.py")))[-4000:]
        task += f"\n\nYou were interrupted and restarted. The code you already ran:\n{earlier}"
    override = state / "cuawright-override.json"
    override.touch(mode=0o600)
    override.write_text(json.dumps({
        "model": {"model_class": "openrouter", "model_name": job["model_name"],
                  "openrouter_endpoint": job["model_base_url"].rstrip("/") + "/chat/completions",
                  "openrouter_api_key": job["model_api_key"]},
        "environment": {"local_cdp_url": job["cdp_url"], "local_cdp_auto_start": False},
        "agent": {"step_limit": int(job.get("max_steps", 30))},
    }), encoding="utf-8")
    try:
        result = run_one(task=task, task_id=job["task_id"], start_url=job["start_url"], output_dir=out,
                         config_spec=["base.yaml", "local_browser.yaml", str(override)], snapshot_config=False)
    except Exception as exc:  # CUAWright raises for step limits and model failures alike
        error = f"{type(exc).__name__}: {exc}"[:1000]
        infrastructure = error if type(exc).__name__ in ("HTTPStatusError", "ConnectError", "ReadTimeout") else None
        return {"answer": None, "status": "failed", "error": error, "infrastructure_error": infrastructure}
    finally:
        override.unlink(missing_ok=True)
    answer = result.get("final_response") or result.get("submission")
    exit_status = str(result.get("exit_status") or "")
    return {"answer": rival_common.extract_json(answer) if answer else None,
            "status": "done" if exit_status == "Submitted" else "failed",
            "self_reported": {"exit_status": exit_status}}


def factory() -> Any:
    from benchmarks.testbed.runner.adapter import SubprocessAdapter

    python = os.environ.get("TESTBED_CUAWRIGHT_PYTHON", PYTHON)
    if not Path(python).exists():
        raise ValueError(f"CUAWright venv not found at {python}; see benchmarks/rivals/README.md")
    node = {k: os.environ[k] for k in ("PLAYWRIGHT_NODEJS_PATH",) if k in os.environ}
    return SubprocessAdapter("cuawright", [python, __file__], {"PYTHONPATH": "", **node})


if __name__ == "__main__":
    import rival_common

    rival_common.main(run)
