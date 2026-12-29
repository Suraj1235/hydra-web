"""Hosted rivals on the live read tasks (``benchmarks/live``): they cannot reach local sites.

    python -m benchmarks.rivals.live --system tinyfish --system firecrawl_cloud --out rivals-live.jsonl

Keys come from ``TINYFISH_API_KEY`` and ``FIRECRAWL_API_KEY``; a system without its key
says so and is skipped. Each maker runs its own model, so these results are reported apart
from the same-model ones. The tasks, checkers and pass rule are those of
``benchmarks.live.run``. TinyFish runs with its plain browser: no stealth profile, no proxy.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from benchmarks.live.run import get, right_value, score
from benchmarks.live.tasks import TASKS, Task

TINYFISH_URL = "https://agent.tinyfish.ai/v1/automation/run"
FIRECRAWL_URL = "https://api.firecrawl.dev/v2/agent"
KEYS = {"tinyfish": "TINYFISH_API_KEY", "firecrawl_cloud": "FIRECRAWL_API_KEY"}
READ_ONLY = "Only read. Do not sign in, buy, or submit anything that changes the site. Never invent a value."


def call(method: str, url: str, headers: dict[str, str], body: dict[str, Any] | None, timeout: float) -> Any:
    request = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(), method=method,
        headers={"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def prompt_for(task: Task) -> str:
    shape = ('{"records": [one object per item, one field per value asked for]}' if task.collect
             else '{"answer": "the single value asked for"}')
    return f"{task.goal}\n{READ_ONLY}\nReply with JSON of this shape: {shape}"


def schema_for(task: Task) -> dict[str, Any]:
    if task.collect:
        item = {"type": "object", "additionalProperties": {"type": "string"}}
        return {"type": "object", "properties": {"records": {"type": "array", "items": item}}, "required": ["records"]}
    return {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


def values_of(task: Task, data: Any) -> list[Any]:
    """The records, or the one answer, out of what the product returned."""
    if isinstance(data, str):
        start, end = data.find("{"), data.rfind("}")
        try:
            data = json.loads(data[start:end + 1])
        except ValueError:
            data = {"answer": data}
    if not isinstance(data, dict):
        data = {"records" if task.collect else "answer": data}
    if not task.collect:
        value = data.get("answer", data.get("result"))
        return [] if value is None else [value]
    rows = data.get("records")
    if not isinstance(rows, list):
        rows = next((v for v in data.values() if isinstance(v, list)), [])
    return [row for row in rows if isinstance(row, dict)]


def tinyfish(task: Task, key: str, timeout: float, send: Callable[..., Any] = call) -> dict[str, Any]:
    reply = send("POST", TINYFISH_URL, {"X-API-Key": key}, {
        "url": task.url, "goal": prompt_for(task), "browser_profile": "lite", "proxy_config": {"enabled": False},
    }, timeout)
    failed = reply.get("status") != "COMPLETED"
    return {"status": str(reply.get("status", "")).lower(), "data": None if failed else reply.get("result"),
            "detail": str((reply.get("error") or {}).get("message", ""))[:300], "steps": reply.get("num_of_steps")}


def firecrawl_cloud(task: Task, key: str, timeout: float, send: Callable[..., Any] = call) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {key}"}
    started = time.monotonic()
    job = send("POST", FIRECRAWL_URL, headers, {
        "urls": [task.url], "prompt": prompt_for(task), "schema": schema_for(task),
        "maxCredits": int(os.environ.get("TESTBED_FIRECRAWL_MAX_CREDITS", "500")),
    }, 60)
    url = f"{FIRECRAWL_URL}/{job['id']}"
    while time.monotonic() - started < timeout:
        reply = send("GET", url, headers, None, 60)
        if reply.get("status") != "processing":
            return {"status": reply.get("status", ""), "data": reply.get("data"),
                    "detail": str(reply.get("error") or "")[:300], "credits": reply.get("creditsUsed")}
        time.sleep(3)
    send("DELETE", url, headers, None, 60)  # stop it spending credits
    return {"status": "timeout", "data": None, "detail": f"no result in {timeout:.0f} s"}


SYSTEMS: dict[str, Callable[..., dict[str, Any]]] = {"tinyfish": tinyfish, "firecrawl_cloud": firecrawl_cloud}


def run_task(system: str, task: Task, key: str, timeout: float, send: Callable[..., Any] = call,
             read: Callable[[str], str] = get) -> dict[str, Any]:
    out: dict[str, Any] = {"system": system, "id": task.id, "passed": False, "status": "error"}
    started = time.monotonic()
    try:
        reply = SYSTEMS[system](task, key, timeout, send)
    except urllib.error.HTTPError as error:
        reply = {"status": "error", "data": None, "detail": f"HTTP {error.code}"}
    except Exception as error:  # noqa: BLE001 - a failed task, and reported
        reply = {"status": "error", "data": None, "detail": f"{type(error).__name__}: {error}"[:300]}
    out["seconds"] = round(time.monotonic() - started, 1)
    data = reply.pop("data")
    out.update(reply, got=[] if data is None else values_of(task, data))
    out["detail"] = str(out.get("detail", "")).replace(key, "***")
    try:
        expected = task.expect(read)
    except Exception as error:  # noqa: BLE001
        out["checker_error"] = f"{type(error).__name__}: {error}"[:300]
        return out
    out["expected"] = expected
    if isinstance(expected, list):
        precision, recall = score(expected, out["got"])
        out.update(precision=round(precision, 3), recall=round(recall, 3), passed=precision >= 0.98 and recall >= 0.98)
    else:
        out["passed"] = out["status"] == "completed" and right_value(str(expected), out["got"])
    return out


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--system", action="append", choices=sorted(SYSTEMS))
    parser.add_argument("--task", action="append")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--timeout", type=float, default=300.0)
    args = parser.parse_args(argv)
    done = set()
    if args.out and args.out.exists():
        done = {(r["system"], r["id"]) for r in map(json.loads, args.out.read_text().splitlines())}
    for system in args.system or sorted(SYSTEMS):
        key = os.environ.get(KEYS[system], "")
        if not key:
            print(f"{system}: skipped, {KEYS[system]} is not set")
            continue
        for task in TASKS:
            if (args.task and task.id not in args.task) or (system, task.id) in done:
                continue
            line = json.dumps(run_task(system, task, key, args.timeout), default=str)
            print(line[:300])
            if args.out:
                with args.out.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")


if __name__ == "__main__":
    main()
