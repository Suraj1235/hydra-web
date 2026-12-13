"""The capability-lift BASELINE: a model with a plain browser and nothing else.

The north-star claim is that even a weak tool-calling model, plugged into
Hydra, is supercharged on the live web. A claim of lift needs the row it lifts
from -- the SAME model driving an ordinary browser tool -- or "Gemma + Hydra
scored 12/19" says nothing about Hydra. This module is that row.

It is deliberately competent, not a straw man. It holds what a typical browser
tool hands a model: the page's visible text (child frames included), a
numbered list of interactive elements, and the usual verbs -- goto, click,
type, select, press, scroll, back, wait, upload, drag, a reply for the next
prompt dialog, switch tab, done. What it does NOT have is everything Hydra
adds: no acquisition ladder (no API discovery, no static fetch, no reader
proxy, no archive), no compiled tool catalog, no shadow-root piercing, no PDF
reading, no walls handling, no answer grounding. Each gap between the two rows
is therefore a piece of Hydra earning (or failing to earn) its keep.

The decision protocol is the one Hydra's driver uses -- one JSON object in
plain text, no native function calling -- and the call goes through the same
`llm_policy.async_call_llm`, so both rows are driven by the identical model,
counted by the identical `llm_calls` / token accumulator.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List, Optional

#: The page text the model sees per turn. ~12k chars is the driver window Hydra
#: renders too (render-window memory), so neither row reads more of a page.
TEXT_LIMIT = 12_000
ELEMENT_LIMIT = 150
HISTORY_TURNS = 12

_INDEX_JS = r"""
() => {
  const sel = 'a[href], button, input, select, textarea, [role=button], [role=link], [role=checkbox], [role=tab], [onclick], [draggable=true], summary, label[for]';
  const out = [];
  document.querySelectorAll('[data-cov-id]').forEach(e => e.removeAttribute('data-cov-id'));
  let n = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    const fileInput = el.tagName === 'INPUT' && el.type === 'file';
    if (!fileInput && (r.width === 0 || r.height === 0 || st.visibility === 'hidden' || st.display === 'none')) continue;
    el.setAttribute('data-cov-id', String(n));
    const name = (el.getAttribute('aria-label') || el.innerText || el.value || el.placeholder || el.name || el.id || el.getAttribute('href') || '').trim().replace(/\s+/g, ' ').slice(0, 80);
    let extra = '';
    if (el.tagName === 'SELECT') extra = ' options=[' + [...el.options].map(o => o.value + ':' + o.text.trim()).slice(0, 12).join(' | ') + ']';
    if (el.tagName === 'INPUT') extra = ' type=' + (el.type || 'text') + (el.name ? ' name=' + el.name : '');
    out.push('[' + n + '] <' + el.tagName.toLowerCase() + extra + '> ' + name);
    n += 1;
    if (n >= %d) break;
  }
  return out;
}
""" % ELEMENT_LIMIT

_PROMPT = """You are operating a web browser to accomplish a goal. Each turn you see the
current page and choose ONE action. Reply with ONE JSON object and nothing else.

Actions:
  {{"action": "goto", "url": "https://..."}}           (to search the web, goto a search engine URL)
  {{"action": "click", "id": N}}
  {{"action": "type", "id": N, "text": "...", "submit": false}}   (submit=true presses Enter after)
  {{"action": "select", "id": N, "option": "value or visible text"}}
  {{"action": "press", "key": "Enter"}}
  {{"action": "scroll", "direction": "down"}}           (or "up")
  {{"action": "back"}}
  {{"action": "wait", "seconds": 2}}
  {{"action": "upload", "id": N, "path": "C:\\\\path\\\\file.txt"}}
  {{"action": "drag", "from_id": N, "to_id": M}}
  {{"action": "dialog", "text": "..."}}                 (reply used for the NEXT JS prompt dialog; dialogs are accepted)
  {{"action": "switch_tab", "index": 0}}
  {{"action": "done", "answer": "your final answer, stated briefly"}}

GOAL: {goal}

RECENT ACTIONS:
{history}

CURRENT PAGE
url: {url}
title: {title}
tabs: {tabs}
interactive elements:
{elements}

visible text:
{text}
"""


def parse_decision(text: str) -> Optional[Dict[str, Any]]:
    """The first JSON object in the reply that names an action."""
    decoder = json.JSONDecoder()
    raw = text or ""
    for i, ch in enumerate(raw):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(raw[i:])
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("action"), str):
            return obj
    return None


class PlainBrowserAgent:
    def __init__(self, *, max_steps: int = 26, wall_budget_seconds: float = 420, headless: bool = True):
        self.max_steps = max_steps
        self.wall_budget_seconds = wall_budget_seconds
        self.headless = headless
        self._dialog_reply: Optional[str] = None

    async def _observe(self, page) -> Dict[str, Any]:
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10_000)
        except Exception:  # noqa: BLE001 - a slow page is observed as it stands
            pass
        texts: List[str] = []
        for frame in page.frames:
            try:
                body = await frame.evaluate("() => document.body ? document.body.innerText : ''")
            except Exception:  # noqa: BLE001 - detached/cross-origin frames read as empty
                body = ""
            if body and body.strip():
                texts.append(body.strip() if frame == page.main_frame else f"[frame {frame.name or frame.url}]\n{body.strip()}")
        try:
            elements = await page.evaluate(_INDEX_JS)
        except Exception:  # noqa: BLE001
            elements = []
        try:
            title = await page.title()
        except Exception:  # noqa: BLE001
            title = ""
        return {"url": page.url, "title": title, "text": "\n\n".join(texts)[:TEXT_LIMIT], "elements": elements}

    async def _act(self, ctx, page, d: Dict[str, Any]):
        """Execute one decision; returns (page, result_text)."""
        act = d.get("action")

        def loc(key: str = "id"):
            return page.locator(f'[data-cov-id="{int(d[key])}"]').first

        if act == "goto":
            await page.goto(str(d["url"]), wait_until="domcontentloaded", timeout=30_000)
        elif act == "click":
            await loc().click(timeout=10_000)
            await page.wait_for_timeout(800)
        elif act == "type":
            await loc().fill(str(d.get("text", "")), timeout=10_000)
            if d.get("submit"):
                await loc().press("Enter")
                await page.wait_for_timeout(800)
        elif act == "select":
            option = str(d.get("option", ""))
            try:
                await loc().select_option(value=option, timeout=5_000)
            except Exception:  # noqa: BLE001 - the model may name the label instead
                await loc().select_option(label=option, timeout=5_000)
        elif act == "press":
            await page.keyboard.press(str(d.get("key", "Enter")))
            await page.wait_for_timeout(500)
        elif act == "scroll":
            await page.mouse.wheel(0, -2500 if d.get("direction") == "up" else 2500)
            await page.wait_for_timeout(1000)
        elif act == "back":
            await page.go_back(wait_until="domcontentloaded", timeout=20_000)
        elif act == "wait":
            await page.wait_for_timeout(min(float(d.get("seconds", 2)), 10) * 1000)
        elif act == "upload":
            await loc().set_input_files(str(d["path"]), timeout=10_000)
        elif act == "drag":
            await loc("from_id").drag_to(loc("to_id"), timeout=10_000)
        elif act == "dialog":
            self._dialog_reply = str(d.get("text", ""))
            return page, f"next prompt dialog will be answered with {self._dialog_reply!r}"
        elif act == "switch_tab":
            pages = ctx.pages
            page = pages[max(0, min(int(d.get("index", 0)), len(pages) - 1))]
            await page.bring_to_front()
        else:
            return page, f"unknown action {act!r}"
        return page, "ok"

    async def run(self, goal: str) -> Dict[str, Any]:
        from playwright.async_api import async_playwright

        from hydra_aci import llm_policy

        t0 = time.perf_counter()
        trace: List[Dict[str, Any]] = []
        answer = ""
        status = "max_steps_reached"
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=self.headless)
            ctx = await browser.new_context(accept_downloads=False)

            async def on_dialog(dialog):
                if dialog.type == "prompt" and self._dialog_reply is not None:
                    await dialog.accept(self._dialog_reply)
                    self._dialog_reply = None
                else:
                    await dialog.accept()

            ctx.on("page", lambda p: p.on("dialog", on_dialog))
            page = await ctx.new_page()
            page.on("dialog", on_dialog)
            try:
                for step in range(self.max_steps):
                    if time.perf_counter() - t0 > self.wall_budget_seconds:
                        status = "wall_budget_exhausted"
                        break
                    page = ctx.pages[-1] if page.is_closed() and ctx.pages else page
                    obs = await self._observe(page)
                    history = "\n".join(
                        f"{i + 1}. {json.dumps(t['decision'], ensure_ascii=False)[:200]} -> {t['result'][:200]}"
                        for i, t in enumerate(trace[-HISTORY_TURNS:])
                    ) or "(none yet)"
                    prompt = _PROMPT.format(
                        goal=goal, history=history, url=obs["url"], title=obs["title"],
                        tabs=len(ctx.pages), elements="\n".join(obs["elements"]) or "(none)",
                        text=obs["text"] or "(empty)",
                    )
                    try:
                        reply = await llm_policy.async_call_llm(prompt)
                    except Exception as exc:  # noqa: BLE001 - a dead driver ends the run, recorded
                        trace.append({"decision": {}, "result": f"LLM call failed: {type(exc).__name__}"})
                        status = "driver_failed"
                        break
                    decision = parse_decision(reply)
                    if decision is None:
                        trace.append({"decision": {"unparseable": reply[:200]}, "result": "no JSON action found"})
                        continue
                    if decision["action"] == "done":
                        answer = str(decision.get("answer") or "")
                        trace.append({"decision": decision, "result": "done"})
                        status = "completed"
                        break
                    try:
                        page, result = await asyncio.wait_for(self._act(ctx, page, decision), timeout=60)
                    except Exception as exc:  # noqa: BLE001 - the model sees its own failure
                        result = f"error: {type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}"
                    trace.append({"decision": decision, "result": result})
            finally:
                await browser.close()
        return {
            "status": status,
            "stop_reason": status,
            "answer": answer,
            "trace": trace,
            "browser_launched": True,
            "wall_s": round(time.perf_counter() - t0, 1),
        }
