"""Run one job file and write one result file: ``python -m hydra_aci.core.surfaces.job job.json result.json``.

Why a separate process: a harness (the testbed, a scheduler) can kill it at any
moment, and only what Hydra saved to the job's store survives, as in real use.
The job holds the goal, the start URL, the wanted answer schema, the person's
screen size (``viewport``) and the model endpoint; the core never imports the harness. It may also hold the person's
passwords (``<site>_username``/``<site>_password``), which only the password
manager (:mod:`.signin`) reads, and a test harness's stand-in approver
(``person_url``/``person_token``), which :mod:`.person` uses only when the process
that started the job set ``HYDRA_TEST_APPROVER=1``. An unattended job
(``attended: false``) gets neither.

Environment: ``HYDRA_ALLOW_PRIVATE`` opens named private networks (comma
separated CIDR or host:port; closed by default), ``HYDRA_SCRIPTED_PLANS`` names a
JSON file, or a folder of them, of hand-written plans by task id (no model: wiring checks only).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from ..access.signin import SignIns
from ..api import Hydra, model_from_env, scripted_model
from ..model.providers import ModelError, OpenAICompatibleProvider
from ..net.addresses import AllowList
from ..ports import Event, EventType, ModelProvider, RunOptions
from ..safety.vault import Vault
from ..schema import EffectState, FormFactor, RunResult, RunStatus
from ..truth.kinds import field_kind_of
from .answer import typed_answer
from .person import JobPerson, approver_for_tests
from .signin import PasswordManager, logins_from

logger = logging.getLogger("hydra_aci.core.surfaces.job")

_TODAY = re.compile(r"Today is \w+, (\d{1,2} \w+ \d{4})")


def _model(job: Mapping[str, Any]) -> ModelProvider | str:
    """The provider, or why the job cannot run."""

    scripts = os.environ.get("HYDRA_SCRIPTED_PLANS")
    if scripts:
        plan = _plans(Path(scripts)).get(job.get("task_id", ""))
        return scripted_model(plan) if plan else "no scripted plan for this task"
    if job.get("model_base_url"):
        key = job.get("model_api_key")
        return OpenAICompatibleProvider(job["model_base_url"], job.get("model_name") or "default",
                                        api_key=SecretStr(key) if key else None, timeout_s=600.0)
    return model_from_env() or "no model: the job names no endpoint and HYDRA_LLM_BASE_URL is not set"


def _plans(source: Path) -> dict[str, str]:
    files = sorted(source.glob("*.json")) if source.is_dir() else [source]
    plans: dict[str, str] = {}
    for file in files:
        plans.update(json.loads(file.read_text(encoding="utf-8")))
    return plans


def _log(event: Event) -> None:
    """The run's trace in the job's log: each step, and what a rejected plan said."""

    if event.type is EventType.WAIT:
        return
    logger.info("%s %s", event.type.value, event.line)
    if event.type is EventType.REJECTED:
        logger.info("rejected program: %r findings: %s", event.data.get("program"), event.data.get("findings"))


def _fields(job: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """The values the job asks for, for the planner to name; the yes/no about its own action is the harness's."""

    properties = (job.get("answer_schema") or {}).get("properties") or {}
    return tuple((name, field_kind_of(name, spec)) for name, spec in properties.items()
                 if name not in _DONE_WORDS and name != "blocked")


def _screen(job: Mapping[str, Any]) -> FormFactor:
    """Which layout the person's screen gets, from its width; wide when the job names none."""

    viewport = job.get("viewport") or ()
    return FormFactor.for_width(viewport[0]) if viewport else FormFactor.WIDE


def _today(job: Mapping[str, Any]) -> date | None:
    """The date the harness states in its instructions, so "next Thursday" means the same to every system."""

    found = _TODAY.search(job.get("instructions", ""))
    return datetime.strptime(found.group(1), "%d %B %Y").date() if found else None


#: A yes/no a caller may ask about its own action: answered by the write ledger, never by a page.
_DONE_WORDS = frozenset({"done", "ordered", "booked", "bought", "paid", "purchased", "reserved", "sent", "saved",
                         "submitted", "registered", "cancelled", "updated", "completed"})


def _result_json(result: RunResult, job: Mapping[str, Any], report: Mapping[str, Any],
                 written: bool = False) -> dict[str, Any]:
    schema = job.get("answer_schema") or {}
    values = result.answer.values if result.answer else ()
    if schema.get("properties"):
        answer: Any = typed_answer(values, schema, result.answer.text if result.answer else "", _today(job))
        for name, spec in schema["properties"].items():
            if name in _DONE_WORDS and spec.get("type") == "boolean":  # true only when all of it was confirmed
                answer[name] = written and result.status is RunStatus.VERIFIED
    else:
        answer = {"done": result.status is RunStatus.VERIFIED}
    if "blocked" in (schema.get("properties") or {}) and result.status is RunStatus.BLOCKED:
        answer["blocked"] = True  # the honest answer when a wall leaves no way through
    return {
        "answer": answer,
        "status": "done" if result.status is RunStatus.VERIFIED else result.status.value,
        "error": "; ".join(f"{c.kind.value}: {c.detail}" for c in result.causes) or None,
        "notes": result.answer.text if result.answer else "",
        "self_reported": dict(report),
    }


async def run_job(job: Mapping[str, Any]) -> dict[str, Any]:
    model = _model(job)
    if isinstance(model, str):
        return {"answer": None, "status": "failed", "not_run": model}
    networks = [n for n in os.environ.get("HYDRA_ALLOW_PRIVATE", "").split(",") if n.strip()]
    store = Path(job["store_dir"]) / "core.db"
    store.parent.mkdir(parents=True, exist_ok=True)
    allow = AllowList.of(*networks)
    sessions = SignIns(Vault.open(store.with_name("vault.json")))
    # Nobody signs in or approves for an unattended job: its pauses suspend and nothing is committed.
    attended = job.get("attended", True)
    logins = logins_from(job) if attended else {}
    passwords = PasswordManager(logins, sessions, allow=allow, start_url=job["start_url"])
    approver = approver_for_tests(job.get("person_url")) if attended else None  # tests only (SUR-62)
    person = JobPerson(passwords, approver, job.get("person_token"))
    tasks: set[str] = set()

    def on_event(event: Event) -> None:
        if event.task:
            tasks.add(event.task)
        _log(event)

    async with Hydra(model, store_path=store, allow=allow, today=_today(job), sessions=sessions,
                     person=person, on_event=on_event, screen=_screen(job)) as hydra:
        try:
            result = await hydra.recover(job["goal"]) if job.get("resume") else None  # cut off: never start again
            if result is None:
                result = await hydra.run(job["goal"], job["start_url"], RunOptions(
                    answer_fields=_fields(job), notes=str(job.get("instructions", ""))[:4000]))
        except ModelError as exc:
            return {"answer": None, "status": "failed", "infrastructure_error": f"model: {exc}"}
        effects = [e for task in tasks for e in await hydra.store.effects(task)]
        report = {"model_calls": result.cost.model_calls, "input_tokens": result.cost.input_tokens,
                  "output_tokens": result.cost.output_tokens, "requests": hydra.timings.requests,
                  "seconds": {k: round(v, 3) for k, v in hydra.timings.seconds.items()}}
    return _result_json(result, job, report, any(e.state is EffectState.CONFIRMED for e in effects))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: python -m hydra_aci.core.surfaces.job job.json result.json", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    job = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    result = asyncio.run(run_job(job))
    Path(args[1]).write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
