"""One Hydra task in its own process: ``python -m benchmarks.external.hydra_worker job.json result.json``.

Hydra is driven through its public API with its defaults: a fresh store per task, its own
headless Chromium, the model from ``HYDRA_LLM_*``. The only things added are the task's time
limit, the standing text, and a person who answers approval cards by ``common.approve``.
The last page Hydra closes is photographed for the judge; nothing else of its run is touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from hydra_aci.core.api import Hydra, model_from_env
from hydra_aci.core.net.addresses import AllowList
from hydra_aci.core.page.host import ChromiumHost
from hydra_aci.core.ports import PauseReply, RunOptions
from hydra_aci.core.schema import Budget, Decision, PauseAnswer, PauseReason, PauseRecord
from hydra_aci.core.surfaces.cards import APPROVALS, card_text

from .common import approve


class CardPerson:
    """The benchmark runner as the person: it answers yes/no cards and nothing else."""

    device = "benchmark-runner"

    def __init__(self, goal: str) -> None:
        self.goal = goal
        self.cards: list[dict[str, Any]] = []
        self._open: dict[str, PauseRecord] = {}

    def attended(self) -> bool:
        return True

    async def present(self, record: PauseRecord) -> None:
        self._open[record.id] = record

    async def withdraw(self, pause_id: str) -> None:
        self._open.pop(pause_id, None)

    async def notify(self, message: str) -> None:
        logging.getLogger(__name__).info("%s", message)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        record = self._open.pop(pause_id, None)
        if record is None:
            return None
        reason = record.card.reason
        summary = card_text(record)
        if reason not in APPROVALS:  # sign-in, a human check, a question: nobody answers, for any system
            self.cards.append({"reason": reason.value, "summary": summary[:600], "approved": None})
            return None
        names = {value.name.rsplit(".", 1)[-1] for value in record.card.bound}
        yes = approve(goal=self.goal, summary=f"{record.card.title}\n{record.card.action or ''}",
                      amount=next((n for n in ("total", "amount") if n in names), None),
                      admission=reason is PauseReason.ADMISSION)
        self.cards.append({"reason": reason.value, "summary": summary[:600], "approved": yes})
        return PauseReply(PauseAnswer(decision=Decision.APPROVE if yes else Decision.DECLINE,
                                      version_seen=record.version, device=self.device,
                                      at=datetime.now(timezone.utc), surface="benchmark runner"))


def photograph_on_close(path: Path, seen: dict[str, str]) -> None:
    """Keep a picture of each page as Hydra closes it; the last one wins."""

    release = ChromiumHost.release

    async def photographed(host: ChromiumHost, page: Any) -> None:
        try:
            if page.pw.url.startswith("http"):
                await page.pw.screenshot(path=str(path), timeout=10_000)
                seen["url"] = page.pw.url
        except Exception as error:  # noqa: BLE001 - no picture is not a failed task
            logging.getLogger(__name__).info("no screenshot: %s", type(error).__name__)
        await release(host, page)

    ChromiumHost.release = photographed  # type: ignore[method-assign]


async def run(job: Mapping[str, Any]) -> dict[str, Any]:
    model = model_from_env()
    if model is None:
        raise SystemExit("HYDRA_LLM_BASE_URL is not set")
    seen: dict[str, str] = {}
    photograph_on_close(Path(job["screenshot"]), seen)
    person = CardPerson(job["goal"])
    async with Hydra(model, store_path=Path(job["state_dir"]) / "core.db", allow=AllowList(),
                     today=date.fromisoformat(job["today"]), person=person,
                     on_event=lambda event: logging.getLogger("events").info("%s %s", event.type.value, event.line)
                     ) as hydra:
        fetch = hydra.egress.fetch

        async def noted(request: Any) -> Any:
            response = await fetch(request)
            if "html" in str(response.headers.get("content-type", "")):
                seen["fetched"] = response.url
            return response

        hydra.egress.fetch = noted  # type: ignore[method-assign]
        result = await hydra.run(job["goal"], job["start_url"], RunOptions(
            budget=Budget(wall_seconds=job["timeout_s"]), notes=job["instructions"]))
    answer = result.answer.text if result.answer else ""
    if not answer and result.answer:
        answer = "\n".join(f"{value.name}: {value.value}" for value in result.answer.values)
    return {
        "answer": answer,
        "status": result.status.value,
        "error": "; ".join(f"{c.kind.value}: {c.detail}" for c in result.causes)[:1000] or None,
        "final_url": seen.get("url") or seen.get("fetched"),
        "cards": person.cards,
        "self_reported": {"model_calls": result.cost.model_calls},
    }


def main() -> None:
    job_path, result_path = sys.argv[1:3]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    result = asyncio.run(run(job))
    Path(result_path).write_text(json.dumps(result, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
