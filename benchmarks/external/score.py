"""Scoring with each benchmark's own code.

WebVoyager: its judge prompt, read from the pinned ``evaluation/auto_eval.py``, sent with the
answer and one final screenshot (that script's default), and its rule for reading the verdict.
The paper's judge is GPT-4V; here it is the run's hosted model, so numbers are not comparable
with published ones. AssistantBench: its leaderboard's ``question_scorer``, unchanged.
"""

from __future__ import annotations

import ast
import base64
import json
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

from .common import final_answer
from .fetch import DATA

_SCORE = ("import json,sys; sys.path.insert(0, sys.argv[1]); from evaluation.evaluator import question_scorer\n"
          "for row in json.load(sys.stdin):\n"
          "    print(json.dumps([float(x) for x in question_scorer(row[0], row[1])]))\n")


def judge_prompts(source: Path = DATA / "webvoyager" / "auto_eval.py") -> tuple[str, str]:
    """``SYSTEM_PROMPT`` and ``USER_PROMPT`` as the official script writes them, without running it."""

    found = {}
    for node in ast.parse(source.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in ("SYSTEM_PROMPT", "USER_PROMPT"):
                found[node.targets[0].id] = ast.literal_eval(node.value)
    return found["SYSTEM_PROMPT"], found["USER_PROMPT"]


def judge_messages(prompts: tuple[str, str], task: str, answer: str, png: bytes | None) -> list[dict[str, Any]]:
    system, user = prompts
    text = user.replace("<task>", task).replace("<answer>", answer).replace("<num>", "1")
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if png:
        url = "data:image/png;base64," + base64.b64encode(png).decode()
        content.append({"type": "image_url", "image_url": {"url": url}})
    content.append({"type": "text", "text": "Your verdict:\n"})
    return [{"role": "system", "content": system}, {"role": "user", "content": content}]


def verdict(reply: str) -> bool | None:
    """The official script's reading: ``NOT SUCCESS`` fails, ``SUCCESS`` passes, neither is no verdict."""

    if "SUCCESS" not in reply:
        return None
    return "NOT SUCCESS" not in reply


def judge(base_url: str, api_key: str, model: str, task: str, answer: str, png: bytes | None,
          prompts: tuple[str, str] | None = None) -> tuple[bool | None, str]:
    """(success, the judge's words). No answer is a failure and costs no call, as in the official script."""

    if not answer.strip():
        return False, "no answer"
    body = json.dumps({"model": model, "messages": judge_messages(prompts or judge_prompts(), task, answer, png),
                       "max_tokens": 1000, "seed": 42, "temperature": 0}).encode()
    request = urllib.request.Request(f"{base_url}/chat/completions", data=body, headers={
        "Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=900) as response:
        reply = json.loads(response.read())["choices"][0]["message"]["content"] or ""
    return verdict(reply), reply


def assistantbench(rows: list[tuple[str, str]], data: Path = DATA) -> list[tuple[float, float]]:
    """(accuracy, answered) for each (answer text, gold answer), from the official scorer.

    The scorer runs in a throwaway environment with its two dependencies (numpy, scipy).
    """

    asked = json.dumps([[final_answer(answer), gold] for answer, gold in rows])
    done = subprocess.run(
        ["uv", "run", "--no-project", "--quiet", "--with", "numpy", "--with", "scipy", "python", "-c", _SCORE,
         str(data / "assistantbench" / "scorer")],
        input=asked, capture_output=True, text=True, check=True, timeout=600)
    return [(float(a), float(b)) for a, b in map(json.loads, done.stdout.splitlines())]
