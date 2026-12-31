"""Scoring, subsets, approvals and metering of the external benchmarks. No network, model or browser.

    python -m pytest benchmarks/external -q
"""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from . import report, score, subsets
from .common import approve, final_answer, instructions
from .meter import Meter


def wv(site: str, index: int) -> dict[str, str]:
    return {"web_name": site, "id": f"{site}--{index}", "ques": "q", "web": "https://example.test/"}


def test_the_webvoyager_rule_takes_every_tenth_task_of_kept_sites_and_pilots_the_rest() -> None:
    rows = [wv(site, i) for site in ("Apple", "Allrecipes") for i in range(41)]
    frozen = [t.id for t in subsets.webvoyager(rows)]
    assert frozen == ["Apple--0", "Apple--10", "Apple--20", "Apple--30"]
    pilots = {t.id for t in subsets.webvoyager(rows, pilot=True)}
    assert not pilots & set(frozen) and len(pilots) + len(frozen) == len(rows)


def test_assistantbench_pilots_are_the_first_three_dev_tasks_and_every_second_one_after_is_scored() -> None:
    rows = [{"id": f"{i:032x}", "task": f"t{i}", "answer": "a"} for i in range(33)]
    frozen, pilots = subsets.assistantbench(rows), subsets.assistantbench(rows, pilot=True)
    assert [t.goal for t in frozen] == [f"t{i}" for i in range(3, 33, 2)]
    assert [t.goal for t in pilots] == ["t0", "t1", "t2"]
    assert not {t.goal for t in frozen} & {t.goal for t in pilots}


def test_both_systems_are_told_the_same_date_and_rules() -> None:
    text = instructions("webvoyager", date(2026, 12, 30))
    assert text.startswith("Today is Wednesday, 30 December 2026.") and "FINAL ANSWER" not in text
    assert "FINAL ANSWER" in instructions("assistantbench", date(2026, 12, 30))


@pytest.mark.parametrize(("goal", "summary", "amount", "admission", "yes"), [
    ("Find papers about qubits", "Submit the search form", None, False, True),
    ("Find papers about qubits", "Sign up for the newsletter", None, False, False),
    ("Find the price of a cable", "Buy the cable", None, False, False),
    ("Buy a cable", "Buy the cable", None, False, True),
    ("Buy a cable", "Buy the cable", "total", False, False),
    ("Find a tool", "Connect to the tool server", None, True, False),
])
def test_the_runner_approves_only_what_the_task_asks(goal: str, summary: str, amount: str | None,
                                                     admission: bool, yes: bool) -> None:
    assert approve(goal=goal, summary=summary, amount=amount, admission=admission) is yes


def test_the_final_answer_line_is_what_is_scored() -> None:
    assert final_answer("I looked.\nFINAL ANSWER: 14.2") == "14.2"
    assert final_answer("Final answer:\nA\nB\n") == "A\nB"
    assert final_answer("just 7") == "just 7"


def test_the_judge_sends_the_official_prompt_with_the_answer_and_picture(tmp_path: Any) -> None:
    source = tmp_path / "auto_eval.py"
    source.write_text('import os\nSYSTEM_PROMPT = """sys"""\nUSER_PROMPT = """TASK: <task>\n'
                      'Result Response: <answer>\n<num> screenshots at the end: """\nraise SystemExit\n')
    prompts = score.judge_prompts(source)
    system, user = score.judge_messages(prompts, "find x", "x is 1", b"png")
    assert system["content"] == "sys"
    assert user["content"][0]["text"] == "TASK: find x\nResult Response: x is 1\n1 screenshots at the end: "
    assert user["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert user["content"][-1]["text"] == "Your verdict:\n"


def test_the_verdict_is_read_as_the_official_script_reads_it() -> None:
    assert score.verdict("The verdict is SUCCESS.") is True
    assert score.verdict("Verdict: NOT SUCCESS") is False
    assert score.verdict("I cannot tell") is None


def test_no_answer_fails_without_a_judge_call() -> None:
    assert score.judge("http://127.0.0.1:1", "k", "m", "task", "  ", None) == (False, "no answer")


def row(system: str, task: str, success: bool | None, *, infrastructure: bool = False) -> dict[str, Any]:
    return {"bench": "webvoyager", "id": task, "system": system, "success": success,
            "score": None if success is None else float(success), "infrastructure": infrastructure,
            "seconds": 10.0, "status": "verified", "model_calls": 1, "input_tokens": 100, "output_tokens": 10, "usd": 0.5,
            "judge_calls": 1, "judge_usd": 0.25, "commit": "abc"}


def test_the_summary_counts_each_task_once_and_keeps_infrastructure_apart() -> None:
    rows = [row("hydra", "a", None, infrastructure=True), row("hydra", "a", True), row("hydra", "a", False),
            row("browser_use", "a", False), row("hydra", "b", None), row("browser_use", "b", True)]
    final = report.scored(rows)
    assert [(r["system"], r["id"], r["success"]) for r in final] == [
        ("hydra", "a", True), ("browser_use", "a", False), ("hydra", "b", None), ("browser_use", "b", True)]
    text = report.summary(rows)
    assert "| hydra | 2 | 1 | 50.0% (9.5-90.5) | 0.500 | 0 | 1 |" in text
    assert "both passed 0, only hydra 1, only browser_use 1, neither 0" in text
    assert "not scored): 1." in text and "every line: 4.50" in text


def test_wilson_interval() -> None:
    assert report.wilson(0, 0) == (0.0, 100.0)
    assert report.wilson(15, 30) == (33.2, 66.8)


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        usage = {"prompt_tokens": 1000, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 400}}
        body = (b"data: " + json.dumps({"usage": usage}).encode() + b"\n\ndata: [DONE]\n\n" if asked.get("stream")
                else json.dumps({"usage": usage}).encode())
        self.send_response(500 if asked.get("fail") else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_the_meter_counts_each_tag_for_streamed_and_plain_replies() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with Meter(f"http://127.0.0.1:{server.server_address[1]}/v1", "upstream-key") as meter:
            for tag, body in (("a", {}), ("a", {"stream": True}), ("b", {"fail": True})):
                request = urllib.request.Request(meter.base(tag) + "/chat/completions", json.dumps(body).encode(),
                                                 {"Authorization": f"Bearer {meter.key}"})
                try:
                    opener.open(request, timeout=10).read()
                except urllib.error.HTTPError as error:
                    assert error.code == 500
            a, b = meter.take("a"), meter.take("b")
    finally:
        server.shutdown()
        server.server_close()
    assert (a.model_calls, a.input_tokens, a.cached_tokens, a.output_tokens) == (2, 2000, 800, 200)
    assert a.usd == round((1200 * 3 + 800 * 0.3 + 200 * 15) / 1e6, 4)
    assert (b.model_calls, b.model_errors) == (0, 1)
