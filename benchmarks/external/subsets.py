"""Which tasks are scored: a fixed rule over the published files, set before any scored run.

WebVoyager: task indices 0, 10, 20 and 30 of every site that is not left out below (36 tasks).
AssistantBench: the public dev set (the only split with answers), minus its first 3 tasks, which
are kept for pilots; of the other 30, every 2nd in file order (15 tasks). All 30 would not fit the
30 USD limit for a full run. Pilots use tasks outside these sets.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .fetch import DATA

#: Sites left out, each for a reason that holds for any agent (precheck.py shows the first four).
SKIPPED_SITES = {
    "Allrecipes": "answers a plain headless Chromium with HTTP 402",
    "Amazon": "its search page answers with HTTP 503",
    "Google Search": "its search page asks for a CAPTCHA",
    "Wolfram Alpha": "answers every query, 2+2 included, with 'doesn't understand your query'",
    "Booking": "36 of 44 tasks name travel dates, which have passed",
    "Google Flights": "36 of 42 tasks name travel dates, which have passed",
}
INDICES = (0, 10, 20, 30)
AB_PILOTS = 3
AB_EVERY = 2
#: AssistantBench names no start page. Of the search engines tried, only this one served results.
AB_START_URL = "https://www.bing.com/"
BENCHES = ("webvoyager", "assistantbench")


@dataclass(frozen=True)
class Task:
    bench: str
    id: str
    site: str
    goal: str
    start_url: str
    gold: str = ""  # AssistantBench's answer; never given to a system


def _lines(path: Path) -> list[dict[str, str]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def webvoyager(rows: list[dict[str, str]], *, pilot: bool = False) -> list[Task]:
    out = []
    for row in rows:
        frozen = row["web_name"] not in SKIPPED_SITES and int(row["id"].rsplit("--", 1)[1]) in INDICES
        if frozen is not pilot:
            out.append(Task("webvoyager", row["id"], row["web_name"], row["ques"], row["web"]))
    return out


def assistantbench(rows: list[dict[str, str]], *, pilot: bool = False) -> list[Task]:
    chosen = rows[:AB_PILOTS] if pilot else rows[AB_PILOTS::AB_EVERY]
    return [Task("assistantbench", row["id"][:12], "open web", row["task"], AB_START_URL, row["answer"])
            for row in chosen]


def load(bench: str, *, pilot: bool = False, data: Path = DATA) -> list[Task]:
    """The frozen subset of ``bench``, or with ``pilot`` the tasks outside it."""

    if bench == "webvoyager":
        return webvoyager(_lines(data / "webvoyager" / "WebVoyager_data.jsonl"), pilot=pilot)
    return assistantbench(_lines(data / "assistantbench" / "dev.jsonl"), pilot=pilot)
