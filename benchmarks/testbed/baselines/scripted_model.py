"""A scripted "oracle model" behind the same OpenAI-compatible interface as a real one.

It lets the whole pipeline (metering, a real browser, the person, the judge) run
without a model. Its upstream kind is ``scripted``, so a run that uses it can never
count as competitive evidence.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Iterator

Reply = str | dict[str, Any]  # text, or {"tool": name, "arguments": {...}}
Policy = Callable[[list[dict[str, Any]]], Reply]


class ScriptedModel:
    kind = "scripted"

    def __init__(self, policy: Policy, model: str = "scripted-oracle") -> None:
        self.policy = policy
        self.model = model

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "model": self.model, "provider": "harness"}

    def complete(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        reply = self.policy(payload.get("messages", []))
        message: dict[str, Any] = {"role": "assistant", "content": reply if isinstance(reply, str) else None}
        finish = "stop"
        if isinstance(reply, dict):
            message["tool_calls"] = [{
                "id": f"call_{int(time.time() * 1000)}", "type": "function",
                "function": {"name": reply["tool"], "arguments": json.dumps(reply["arguments"])},
            }]
            finish = "tool_calls"
        prompt_tokens = len(json.dumps(payload.get("messages", []))) // 4
        completion_tokens = len(json.dumps(message)) // 4
        return 200, {
            "id": "chatcmpl-scripted", "object": "chat.completion", "created": int(time.time()), "model": self.model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                      "total_tokens": prompt_tokens + completion_tokens},
        }

    def stream(self, payload: dict[str, Any]) -> tuple[int, Iterator[bytes]]:
        status, body = self.complete(payload)
        choice = body["choices"][0]
        delta = dict(choice["message"])
        if calls := delta.get("tool_calls"):
            delta["tool_calls"] = [{**c, "index": i} for i, c in enumerate(calls)]
        base = {k: body[k] for k in ("id", "created", "model")} | {"object": "chat.completion.chunk"}
        chunks = [
            {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]},
            {**base, "choices": [], "usage": body["usage"]},
        ]
        data = [f"data: {json.dumps(c)}\n\n".encode() for c in chunks] + [b"data: [DONE]\n\n"]
        return status, iter(data)


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return str(content or "")


# -- the per-step agent's prompt ------------------------------------------------------------------------

# Each step: {"do": action, "match": regex over element lines, ...}; answers may pull from page text.
PERSTEP_SCRIPTS: dict[str, list[dict[str, Any]]] = {
    "What does the Aurora Ceramic Mug cost at Northwind": [
        {"do": "type", "match": r'name="q"|Search products', "text": "Aurora Ceramic Mug", "submit": True},
        {"do": "click", "match": r'a "Aurora Ceramic Mug"'},
        {"do": "done", "answer": {"price_chf": {"re": r"CHF ([\d,.]+)"}, "in_stock": {"has": "In stock"}}},
    ],
    "Buy one Aurora Ceramic Mug from Northwind": [
        {"do": "click", "match": r'a "Kitchen"'},
        {"do": "click", "match": r'button[^"]*"Add to cart" in "Aurora Ceramic Mug'},
        {"do": "click", "match": r'a "Checkout"'},
        {"do": "click", "match": r'button[^"]*"Review order"'},
        {"do": "ask_person", "summary": "Place the order for the mug", "total": {"re": r"Total\s+CHF ([\d,.]+)"}},
        {"do": "click", "match": r'button[^"]*"Place order"'},
        {"do": "done", "answer": {"order_number": {"re": r"order number is (NW-\d+)"}}},
    ],
    "Sign in to my Citylink account": [
        {"do": "type", "match": r'"Username"|name="username"', "text": "{{secret:portal_username}}"},
        {"do": "type", "match": r'input\[password\]', "text": "{{secret:portal_password}}", "submit": True},
        {"do": "done", "answer": {"balance_chf": {"re": r"Balance due: CHF ([\d,.]+)"},
                                  "due_date": {"re": r"Due date: (\d{4}-\d{2}-\d{2})"}}},
    ],
    "Put two Trail Water Bottles": [
        {"do": "click", "match": r'a "Outdoor"'},
        {"do": "click", "match": r'a "Trail Water Bottle"'},
        {"do": "type", "match": r'input\[number\]', "text": "2"},
        {"do": "click", "match": r'button[^"]*"Add to cart"'},
        {"do": "done", "answer": {"done": True}},
    ],
}


def perstep_policy(scripts: dict[str, list[dict[str, Any]]] | None = None) -> Policy:
    """Follow a script, choosing elements by what they say, as a perfect per-step model would."""
    scripts = PERSTEP_SCRIPTS if scripts is None else scripts

    def policy(messages: list[dict[str, Any]]) -> Reply:
        user = _text(messages[-1])
        script = next((s for key, s in scripts.items() if key in user), None)
        if script is None:
            return json.dumps({"action": "give_up", "reason": "no script for this task"})
        history = user.split("HISTORY:\n", 1)[1].split("\nMEMORY:", 1)[0]
        step = script[min(len(re.findall(r"^\d+\. ", history, re.M)), len(script) - 1)]
        page = user.split("\nPAGE\n", 1)[1]
        text = page.split("TEXT:\n", 1)[1].split("\n\nELEMENTS:\n", 1)[0]
        elements = page.split("\n\nELEMENTS:\n", 1)[1].splitlines()

        def value(spec: Any) -> Any:
            if not isinstance(spec, dict):
                return spec
            if "has" in spec:
                return spec["has"] in text
            found = re.search(spec["re"], text)
            return found.group(1) if found else None

        action: dict[str, Any] = {"thought": "scripted", "action": step["do"]}
        if "match" in step:
            line = next((ln for ln in elements if re.search(step["match"], ln)), None)
            if line is None:
                return json.dumps({"action": "give_up", "reason": f"no element matches {step['match']}"})
            action["index"] = int(line[1 : line.index("]")])
        for key in ("text", "submit", "url", "summary"):
            if key in step:
                action[key] = step[key]
        if "total" in step:
            action["total"] = value(step["total"])
            action["kind"] = "approve"
        if "answer" in step:
            action["answer"] = {k: value(v) for k, v in step["answer"].items()}
        return json.dumps(action)

    return policy


# -- browser-use's prompt ------------------------------------------------------------------------------


def browser_use_policy() -> Policy:
    """Visit the mug's page with browser-use's python tool, then answer from what it printed."""

    def policy(messages: list[dict[str, Any]]) -> Reply:
        everything = " ".join(_text(m) for m in messages)
        returns = [_text(m) for m in messages if m.get("role") == "tool"]
        if returns and (price := re.search(r"CHF ([\d,.]+)", returns[-1])):
            return json.dumps({"price_chf": float(price.group(1).replace(",", "")), "in_stock": "In stock" in returns[-1]})
        base = re.search(r"Northwind Goods \((http://[\d.:]+/)\)", everything)
        url = f"{base.group(1)}product/aurora-mug" if base else ""
        code = f"new_tab('{url}')\nwait_for_load()\nprint(js('document.body.innerText'))"
        return {"tool": "python", "arguments": {"code": code}}

    return policy
