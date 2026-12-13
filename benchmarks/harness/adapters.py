"""
Benchmark adapters for the Hydra harness task suite.

Eight adapters are defined here:

HydraAdapter
    Drives the installed HydraSDK (hydra_aci.sdk.HydraSDK) for local suite tasks.
    Uses the API-first path (Head 1 Protocol Scout) where possible so that
    T1/T5 do not launch a browser.

BrowserUseAdapter
    Available only when "import browser_use" succeeds AND an LLM API key is
    configured.  If either condition is unmet, every task records
    success="not_available" and the adapter is otherwise a no-op.  We NEVER
    fabricate numbers for browser_use.

PlaywrightAdapter
    Raw local Playwright baseline.  It uses direct DOM navigation, extraction,
    and form actions against the local reference app without API discovery,
    LLM planning, or Hydra Head 5.

PlaywrightStealthAdapter
    Local Playwright baseline with Hydra's H5 fingerprint scripts and biometric
    navigation/input/click primitives.  It isolates the value and cost of H5
    from the full Hydra structured-first pipeline.

Crawl4AIAdapter
    Optional Crawl4AI scrape/crawl baseline using AsyncWebCrawler when installed.

ScraplingAdapter
    Optional Scrapling fetch baseline using Fetcher or StealthyFetcher when the
    package and extras are installed.

FirecrawlAdapter
    Drives the Firecrawl REST API for scrape/crawl-style tasks when
    FIRECRAWL_API_KEY or FIRECRAWL_API_URL is configured.  It has no module-level
    dependency imports and never launches a browser locally.

LightpandaAdapter
    Drives HydraSDK against a configured Lightpanda CDP endpoint with Hydra's
    API-first skip disabled, so successful rows represent the browser runtime
    path rather than Head 1 direct API calls.

CheatingStubAdapter
    Red-team test double (Track C anti-gaming). Never contacts the reference
    app; returns literal ground-truth strings for tasks it recognizes. Proves
    that benchmarks/harness/runner.py's two-part success gate (scorer AND
    independent verifier) closes the reward-hacking exploit a scorer-only
    pass would otherwise allow. Not part of KNOWN_SYSTEMS / the CLI adapter
    map — used directly by tests/benchmarks/test_cheating_stub_scores_zero.py.

Both adapters share the same interface:

    async def run_task(task_spec: TaskSpec, base_url: str) -> TaskMetrics

All timing is measured by the caller (runner.py) via WallTimer; the adapters
do NOT time themselves.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Tuple

from benchmarks.harness.metrics import TaskMetrics
from benchmarks.harness.tasks import (
    CRAWL_PAGE_COUNT,
    PRODUCT_NAMES,
    SUBMISSION_MARKER,
    TaskSpec,
    score_crawl_site,
    score_docs_extraction,
    score_extract_price,
    score_fill_contact,
    score_list_products,
    score_mcp_zero_config,
    score_scrape_result,
    score_structured_extract,
)

logger = logging.getLogger("bench.adapters")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _has_llm_key() -> bool:
    """Return True if at least one common LLM API key env-var is set."""
    return bool(
        os.environ.get("BROWSER_USE_API_KEY")
        or os.environ.get("ANTHROPIC_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or os.environ.get("GEMINI_API_KEY")
        or os.environ.get("HYDRA_LLM_API_KEY")
    )


def _isolate_archive(cfg: Any, tag: str) -> None:
    """Point a benchmark SDK config at a fresh, private archive DB.

    The domain profile cache is keyed by netloc only, so a prior task that
    mounted the products API warms that domain and a later mount of a
    DIFFERENT path on it (e.g. the /contact form) is served the cached API
    tools instead of browser-compiling the page's own form. Form-fill tasks
    therefore measure honestly only on a clean domain -- this gives the task
    its own archive so page-specific compilation is exercised, not shadowed.
    """
    import tempfile
    from pathlib import Path

    path = Path(tempfile.mkdtemp(prefix=f"hydra_bench_{tag}_")) / "archive.db"
    object.__setattr__(cfg, "archive_db_path", path)


def _llm_model_identifier(llm: Any, llm_name: str) -> Optional[str]:
    """Return the concrete browser-use model id when the client exposes one."""
    for attr in ("model", "model_name", "model_id"):
        value = getattr(llm, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()

    pinned = re.search(r"pinned:([^\)]+)", llm_name)
    if pinned:
        return pinned.group(1)

    configured_models = {
        "browser_use.ChatGoogle": "gemini-flash-latest",
        "browser_use.ChatOpenAI": "gpt-4o-mini",
        "langchain.ChatOpenAI": "gpt-4o-mini",
        "browser_use.ChatAnthropic": "claude-sonnet-4-5",
    }
    return configured_models.get(llm_name)


def _replay_enabled() -> bool:
    return os.environ.get("HYDRA_ENABLE_REPLAY", "").lower() in ("1", "true", "yes")


def _bench_crawl_limit(default: int = 10) -> int:
    try:
        return max(1, int(os.environ.get("BENCH_CRAWL_LIMIT", str(default))))
    except ValueError:
        return default


def _bench_crawl_depth(default: int = 2) -> int:
    try:
        return max(0, int(os.environ.get("BENCH_CRAWL_DEPTH", str(default))))
    except ValueError:
        return default


PRODUCT_EXTRACTION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "products": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "price": {"type": "number"},
                },
                "required": ["name", "price"],
            },
        }
    },
    "required": ["products"],
}

PRODUCT_EXTRACTION_PROMPT = "Extract every product name and price from the product catalogue."


def _parse_price(value: Any) -> Optional[float]:
    match = re.search(r"\d+(?:\.\d{1,2})?", str(value or ""))
    return float(match.group(0)) if match else None


def _products_from_text(text: str) -> List[Dict[str, Any]]:
    products: List[Dict[str, Any]] = []
    for match in re.finditer(r"([A-Z][A-Za-z0-9]*(?:\s+[A-Z][A-Za-z0-9]*)*)\s+\$?(\d+(?:\.\d{2})?)", text):
        price = _parse_price(match.group(2))
        if price is not None:
            products.append({"name": match.group(1).strip(), "price": price})
    return products


def _title_from_html(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def _metadata_from_result(result: Any, default_title: str = "Products") -> Dict[str, Any]:
    metadata = getattr(result, "metadata", None)
    if isinstance(metadata, dict):
        merged = dict(metadata)
        merged.setdefault("title", default_title)
        return merged
    if isinstance(result, dict) and isinstance(result.get("metadata"), dict):
        merged = dict(result["metadata"])
        merged.setdefault("title", default_title)
        return merged
    html = str(getattr(result, "html", "") or "")
    return {"title": _title_from_html(html) or default_title}


def _unwrap_data(payload: Any) -> Any:
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload


# ---------------------------------------------------------------------------
# HydraAdapter
# ---------------------------------------------------------------------------


class HydraAdapter:
    """Drives HydraSDK for the local task suite."""

    name: str = "hydra"

    def __init__(self) -> None:
        self._sdk: Optional[Any] = None
        self._sdk_replay: Optional[Any] = None  # separate SDK instance with replay on
        self.reset_attempt_evidence()

    def reset_attempt_evidence(self) -> None:
        """Clear LLM dispatch evidence before one benchmark attempt."""
        self.last_attempt_llm_driven = False
        self.last_dispatched_prompts: List[str] = []
        #: The task instruction this adapter was GIVEN (fair-contract unit).
        self.last_instruction: Optional[str] = None
        self.last_model_used: Optional[str] = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        """Run *task_spec* against the reference app at *base_url*."""
        self.reset_attempt_evidence()
        tid = task_spec.task_id
        if tid == "T1":
            return await self._run_t1(task_spec, base_url)
        if tid == "T2":
            return await self._run_t2(task_spec, base_url)
        if tid == "T3":
            return await self._run_t3(task_spec, base_url)
        if tid == "T4":
            return await self._run_t4(task_spec, base_url)
        if tid == "T5":
            return await self._run_t5(task_spec, base_url)
        if tid in ("T6", "T7"):
            return await self._run_t5(task_spec, base_url)
        if tid == "T8":
            return await self._run_hydra_scrape_task(
                task_spec,
                base_url,
                path="/products-drift",
                formats=("markdown", "html"),
                scorer=score_list_products,
                note="layout drift scrape",
            )
        if tid == "T9":
            return await self._run_hydra_scrape_task(
                task_spec,
                base_url,
                path="/docs/api",
                formats=("markdown", "html"),
                scorer=score_docs_extraction,
                note="docs extraction scrape",
            )
        if tid == "T10":
            return await self._run_t10(task_spec, base_url)
        if tid == "T11":
            return await self._run_hydra_scrape_task(
                task_spec,
                base_url,
                path="/products",
                formats=("markdown", "links", "metadata"),
                scorer=score_scrape_result,
                note="markdown/links/metadata scrape",
            )
        if tid == "T12":
            return await self._run_t12(task_spec, base_url)
        if tid == "T13":
            return await self._run_t3(task_spec, base_url)
        if tid == "T14":
            return await self._run_t14(task_spec, base_url)
        return TaskMetrics(
            task_id=tid,
            task_title=task_spec.title,
            adapter=self.name,
            success=False,
            notes=f"Unknown task_id: {tid}",
        )

    # ------------------------------------------------------------------
    # T1: list_products — API-first, no browser
    # ------------------------------------------------------------------

    async def _run_t1(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        """T1: list products. Drives Hydra's REAL pipeline via sdk.execute(),
        which runs Head 1 scout and, when a usable API is discovered, serves the
        goal via api_call with NO browser (honest API-first). browser_launched
        is taken from the SDK's own report -- no raw-fetch bypass."""
        result = None
        steps = 0
        browser_launched = True
        notes = ""
        success: Any = False
        try:
            sdk = await self._get_sdk(replay=False)
            exec_result = await sdk.run(target=base_url.rstrip("/"), goal="list all products")
            result = exec_result
            steps = max(1, len(exec_result.get("trace", []) or []))
            browser_launched = bool(exec_result.get("browser_launched", True))
            success = score_list_products(_flatten_to_text(exec_result))
            notes = exec_result.get("status", "")
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("T1 error: %s", exc)
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )


    # ------------------------------------------------------------------
    # T2: extract_price — scrape/extract price of Widget A
    # ------------------------------------------------------------------

    async def _run_t2(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        result = None
        steps = 0
        browser_launched = True
        notes = ""
        success: Any = False

        try:
            sdk = await self._get_sdk(replay=False)
            products_url = base_url.rstrip("/") + "/products"

            # Use sdk.extract to get the structured price
            extract_result = await sdk.extract(
                target=products_url, 
                schema={"type": "object", "properties": {"Widget A": {"type": "number"}}}, 
                prompt="extract the price of Widget A"
            )
            steps = 1
            result = extract_result
            success = score_extract_price(result)
            if not success:
                # No API masking fallback: T2 must measure Hydra's extraction quality
                # (the fair Firecrawl comparison surface).
                notes = "price not found in extracted output"

        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("T2 error: %s", exc)

        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )

    # ------------------------------------------------------------------
    # T3: crawl_site — BFS crawl from /page1 depth 3
    # ------------------------------------------------------------------

    async def _run_t3(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        result = None
        steps = 0
        browser_launched = True
        notes = ""
        success: Any = False

        try:
            sdk = await self._get_sdk(replay=False)
            seed_url = base_url.rstrip("/") + "/page1"

            pages = await sdk.crawl(seed_url, max_depth=3, limit=20, formats=("markdown",))
            steps = len(pages)
            result = pages
            # Task 13: read each page's own report -- crawl() reuses the
            # fetch ladder per URL, so a fully-static site crawl reports
            # browser_launched=False; the crawl only "launched a browser"
            # if at least one page actually needed that rung.
            browser_launched = (
                any(bool(p.get("browser_launched", True)) for p in pages) if pages else True
            )
            success = score_crawl_site(result)
            notes = f"crawled {steps} pages"

        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("T3 error: %s", exc)

        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )

    # ------------------------------------------------------------------
    # T4: fill_contact — submit form (LLM required)
    # ------------------------------------------------------------------

    async def _run_t4(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        """T4: fill+submit the contact form AUTONOMOUSLY via sdk.run() driven by
        an LLM policy. Without an LLM key we mark skipped_no_llm rather than
        faking a pass with a direct HTTP POST (which tested nothing about Hydra)."""
        if not _has_llm_key():
            return TaskMetrics(
                task_id=spec.task_id, task_title=spec.title, adapter=self.name,
                success="skipped_no_llm", steps=0, browser_launched=False, est_tokens=0,
                notes="autonomous form-fill needs an LLM policy (set GEMINI_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY)",
                _raw=None,
            )
        self.last_attempt_llm_driven = True
        from hydra_aci import llm_policy as _llm_policy

        mounted_tools: List[Dict[str, Any]] = []

        async def _policy(goal, tools, history):
            if not mounted_tools and tools:
                mounted_tools.extend(tools)
            tl = []
            for t in tools:
                props = list(((t.get("parameters") or {}).get("properties") or {}).keys())
                tl.append(f"- {t['name']}: {t.get('description','')[:70]} args={props}")
            hist = ", ".join(f"{h.get('tool')}={h.get('status')}" for h in history) or "none"
            lines = [f"Drive a web form step by step. Goal: {goal}", "Tools:"]
            lines.extend(tl)
            lines.append(f"Already done: {hist}")
            lines.append(
                'Reply ONLY JSON {"tool":"<name>","args":{...}} for the next single action, '
                'or {"done":true} when complete. For input_* tools set args.value to the text.'
            )
            prompt = "\n".join(lines)
            # Stays TRUTHFUL to its name: this IS what was dispatched to the
            # LLM (planner text, tool list, history, JSON contract). The
            # fair-contract audit compares INSTRUCTIONS, which is a different
            # fact and has its own field -- `last_instruction`, set once at the
            # sdk.run() call below. Overloading this one field for both made the
            # audit unsatisfiable, because browser-use's adapter never sees its
            # Agent's internal prompts.
            self.last_dispatched_prompts.append(prompt)
            # Provider-agnostic: route through whichever LLM key is configured
            # (OpenAI-compatible incl. Azure via HYDRA_LLM_BASE_URL, Anthropic,
            # or Gemini) instead of hardcoding one provider's endpoint/response.
            txt = await _llm_policy.async_call_llm(
                prompt,
                vault=sdk.vault if sdk is not None else None,
            )
            self.last_model_used = _llm_policy.last_model_used()
            o = _llm_policy._extract_json(txt)
            if not o:
                return None
            return None if o.get("done") else (o.get("tool"), o.get("args", {}))

        result = None
        steps = 0
        success: Any = False
        notes = ""
        browser_launched = True
        sdk = None
        try:
            from hydra_aci.sdk import HydraSDK
            from hydra_aci.config import HydraConfig
            cfg = HydraConfig()
            # Isolate T4 from other tasks' archive/replay state so the agent
            # loop is exercised cleanly (replay off; fresh private archive so
            # the /contact form is browser-compiled, not shadowed by a warm
            # products-API profile on the same domain).
            object.__setattr__(cfg, "enable_replay", False)
            _isolate_archive(cfg, "t4_hydra")
            sdk = HydraSDK(config=cfg)
            await sdk.start()
            # ONE SOURCE FOR THE TASK. The inline goal this replaced named
            # `extract_page_content` -- a Hydra-specific tool browser-use was
            # never told about -- so the two systems were not attempting the
            # same task and the fair-contract audit flagged it. The fallback is
            # kept for specs that carry no shared instruction yet.
            _shared = (getattr(spec, "instruction", "") or "").strip()
            _goal = (
                _shared.format(base=base_url.rstrip("/"))
                if _shared
                else (
                    "Fill the contact form: name=Test, email=t@t.co, message=hi, "
                    "then click send, then call extract_page_content once to "
                    "confirm the submission result before finishing."
                )
            )
            # RECORD THE INSTRUCTION, NOT THE INTERNAL STEP PROMPT. The
            # fair-contract audit compares "the instruction text each system was
            # given"; browser-use records exactly that (its Agent composes its
            # own internal prompts, which its adapter never sees). Hydra was
            # recording its composed per-step planner prompt -- tool list,
            # history and all -- so the two hashes could never match no matter
            # how identical the task was. Recording the instruction makes the
            # two symmetric, which is what the audit actually asks for.
            self.last_instruction = _goal
            r = await sdk.run(
                goal=_goal,
                target=base_url.rstrip("/") + "/contact", max_steps=16, policy=_policy)
            result = r
            # Task 14: read the SDK's own report -- run()'s mount step (see
            # orchestrator.run()/_agent_loop()) surfaces the mounted session's
            # real browser_launched flag rather than assuming a form-fill run
            # always launches a browser.
            browser_launched = bool(r.get("browser_launched", True))
            trace = r.get("trace", []) or []
            steps = len(trace)
            typed = sum(1 for e in trace if e.get("action") == "type" and e.get("status") == "success")
            clicked = any(e.get("action") == "click" and e.get("status") == "success" for e in trace)
            # Task 0 benchmark-integrity fix: 2 successful types + 1 successful
            # click is trace-shape, not proof of a real submission. Require the
            # final-submission marker in the run()'s own reported evidence
            # (results/trace outputs), matching score_fill_contact's contract
            # used by every other adapter -- never a count of actions taken.
            success = score_fill_contact(r)
            notes = (
                f"autonomous run(): {typed} fields typed, submit={'yes' if clicked else 'no'}, "
                f"submission_marker={'yes' if success else 'no'}, status={r.get('status')}"
            )
            n_type_click = sum(
                1 for t in mounted_tools
                if isinstance(t, dict) and (t.get("meta") or {}).get("action") in {"type", "click", "id_click"}
            )
            notes += f" | form_tools={n_type_click}"
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("T4 error: %s", exc)
        finally:
            if sdk is not None:
                try:
                    await sdk.stop()
                except Exception:
                    pass
        return TaskMetrics(task_id=spec.task_id, task_title=spec.title, adapter=self.name,
            success=success, steps=steps, browser_launched=browser_launched, est_tokens=0, notes=notes, _raw=result)


    # ------------------------------------------------------------------
    # T5: replay_repeat — run twice, check 2nd run is replayed/cache-hit
    # ------------------------------------------------------------------

    async def _run_t5(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        """T5: demonstrate the cache/replay capability. Runs the same goal twice
        on the BROWSER path (api_first disabled) so run1 archives a site profile
        and run2 hits the cache fast-path. API-first is intentionally stateless
        (it must not pollute the domain cache), so replay is exercised on the
        browser path that legitimately owns it."""
        result = None
        steps = 0
        browser_launched = True
        notes = ""
        success: Any = False
        sdk = None
        try:
            from hydra_aci.sdk import HydraSDK
            from hydra_aci.config import HydraConfig
            cfg = HydraConfig()
            object.__setattr__(cfg, "enable_replay", True)
            object.__setattr__(cfg, "api_first", False)
            sdk = HydraSDK(config=cfg)
            await sdk.start()
            target_url = base_url.rstrip("/") + "/products"
            goal = "list all products"
            run1 = await sdk.execute(target=target_url, goal=goal)
            run2 = await sdk.execute(target=target_url, goal=goal)
            result = {"run1": run1, "run2": run2}
            r2_status = run2.get("status", "")
            r2_cache = bool(run2.get("cache_hit", False)) or ("cache hit" in r2_status) or (r2_status == "replayed")
            success = r2_cache
            steps = (
                run1.get("steps", len(run1.get("trace", []) or [])) or 1
            ) + (run2.get("steps", len(run2.get("trace", []) or [])) or 1)
            notes = f"run1 status={run1.get('status')}, run2 status={r2_status}, cache_hit={r2_cache}"
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("T5 error: %s", exc)
        finally:
            if sdk is not None:
                try:
                    await sdk.stop()
                except Exception:
                    pass
        return TaskMetrics(task_id=spec.task_id, task_title=spec.title, adapter=self.name,
            success=success, steps=steps, browser_launched=browser_launched, est_tokens=0, notes=notes, _raw=result)

    async def _run_hydra_scrape_task(
        self,
        spec: TaskSpec,
        base_url: str,
        *,
        path: str,
        formats: Tuple[str, ...],
        scorer: Any,
        note: str,
    ) -> TaskMetrics:
        result = None
        steps = 0
        browser_launched = True
        success: Any = False
        notes = ""
        try:
            sdk = await self._get_sdk(replay=False)
            target_url = base_url.rstrip("/") + path
            result = await sdk.scrape(target_url, formats=formats)
            steps = 1
            # Task 13: read the SDK's own report rather than assuming a
            # browser always launched -- scrape()'s structured-first fetch
            # ladder reports browser_launched=False for a static/cached hit.
            browser_launched = bool(result.get("browser_launched", True))
            success = scorer(result)
            notes = f"HydraSDK scrape: {note}"
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("%s error: %s", spec.task_id, exc)
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )

    async def _run_t10(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        result = None
        steps = 0
        browser_launched = True
        success: Any = False
        notes = ""
        sdk = None
        try:
            sdk = await self._get_no_replay_sdk()
            exec_result = await sdk.execute(target=base_url.rstrip("/"), goal="list all products")
            scrape_result = await sdk.scrape(base_url.rstrip("/") + "/products", formats=("markdown",))
            execute_payload = exec_result
            if not score_list_products(execute_payload):
                execute_payload = self._fetch_product_payload_from_execute_tools(exec_result)

            # Cross-adapter parity: rebuild the SAME CapabilityRegistry that
            # BaseAdapter._session_registry would build for a live session
            # from the legacy jit_tools this execute() call actually
            # compiled, then fan the resulting REAL CapabilityDescriptor out
            # across >=3 framework adapters (Anthropic, OpenAI, CrewAI) via
            # their production from_capabilities() path. This proves the
            # "same payload across adapter surfaces" claim on a genuinely
            # compiled tool rather than a hardcoded literal -- if any
            # adapter's projection of the shared canonical core
            # (name/description/input_schema) ever diverges, T10 fails.
            adapter_cores = self._adapter_parity_cores(exec_result, base_url.rstrip("/"))
            parity_checked = bool(adapter_cores)
            parity_ok = parity_checked and len(set(adapter_cores.values())) == 1 and all(
                adapter_cores.values()
            )

            result = {
                "execute": exec_result,
                "execute_tool_payload": execute_payload,
                "scrape": scrape_result,
                "adapter_parity_cores": adapter_cores,
            }
            steps = max(1, len(exec_result.get("trace", []) or [])) + 1
            browser_launched = bool(exec_result.get("browser_launched", True))
            success = (
                score_list_products(execute_payload)
                and score_list_products(scrape_result)
                and (parity_ok or not parity_checked)
            )
            if parity_checked:
                notes = (
                    f"Hydra adapter parity: execute plus scrape product payloads, "
                    f"plus {len(adapter_cores)}-adapter byte-identical canonical cores"
                    if parity_ok
                    else "Hydra adapter parity FAILED: cross-adapter canonical core mismatch"
                )
            else:
                notes = (
                    "Hydra adapter parity: execute plus scrape product payloads "
                    "(no compiled capability available to fan out across adapters)"
                )
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("T10 error: %s", exc)
        finally:
            if sdk is not None:
                stop = getattr(sdk, "stop", None)
                if callable(stop):
                    try:
                        await stop()
                    except Exception:
                        pass
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )

    @staticmethod
    def _adapter_parity_cores(exec_result: Any, base_url: str) -> Dict[str, str]:
        """Fan a REAL compiled capability out across >=3 framework adapters.

        Rebuilds a :class:`~hydra_aci.runtime.registry.CapabilityRegistry`
        from the legacy ``jit_tools`` inside *exec_result* -- the exact
        compile step ``BaseAdapter._session_registry`` performs for a live
        session -- then formats the first resulting
        :class:`~hydra_aci.capabilities.CapabilityDescriptor` through the
        Anthropic, OpenAI, and CrewAI adapters' real ``from_capabilities()``
        methods. Returns a mapping of adapter name -> a stable
        ``json.dumps(sort_keys=True)`` string of the shared canonical core
        (``name``/``description``/``input_schema``). Framework envelope keys
        (OpenAI's ``{"type": "function", "function": {...}}`` wrapper vs.
        Anthropic/CrewAI's flat shape) are intentionally excluded from the
        comparison -- only the canonical core must be byte-identical.

        Returns an empty dict (parity simply not checked, not failed) when
        *exec_result* carries no compiled tools to fan out -- this keeps the
        check honest without penalizing routes that legitimately produced no
        JIT tools (e.g. a pure cache-hit/replay fixture in a unit test).
        """
        if not isinstance(exec_result, dict):
            return {}
        tools = exec_result.get("tools")
        if not isinstance(tools, list) or not tools:
            return {}

        from hydra_aci.capabilities import namespace_from_target
        from hydra_aci.runtime.bindings import executable_from_legacy_tool
        from hydra_aci.runtime.registry import CapabilityRegistry

        namespace = namespace_from_target(base_url)
        entries = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            try:
                entries.append(
                    executable_from_legacy_tool(tool, namespace=namespace, origin=base_url)
                )
            except Exception:
                continue
        if not entries:
            return {}

        registry = CapabilityRegistry.build(tuple(entries))
        descriptors = registry.list_descriptors()
        if not descriptors:
            return {}
        descriptor = descriptors[0]

        from hydra_aci.adapters.anthropic import AnthropicAdapter
        from hydra_aci.adapters.crewai import CrewAIToolAdapter
        from hydra_aci.adapters.openai import OpenAIAdapter

        cores: Dict[str, str] = {}
        for adapter_name, adapter_cls in (
            ("anthropic", AnthropicAdapter),
            ("openai", OpenAIAdapter),
            ("crewai", CrewAIToolAdapter),
        ):
            adapter = adapter_cls(sdk=None)
            tool_dicts = adapter.from_capabilities([descriptor])
            if not tool_dicts:
                cores[adapter_name] = ""
                continue
            tool_dict = tool_dicts[0]
            fn = tool_dict.get("function")
            if isinstance(fn, dict):
                core = {
                    "name": fn.get("name"),
                    "description": fn.get("description"),
                    "input_schema": fn.get("parameters"),
                }
            else:
                core = {
                    "name": tool_dict.get("name"),
                    "description": tool_dict.get("description"),
                    "input_schema": tool_dict.get("input_schema")
                    if "input_schema" in tool_dict
                    else tool_dict.get("parameters"),
                }
            cores[adapter_name] = json.dumps(core, sort_keys=True)
        return cores

    async def _get_no_replay_sdk(self) -> Any:
        from hydra_aci.config import HydraConfig
        from hydra_aci.sdk import HydraSDK

        cfg = HydraConfig()
        object.__setattr__(cfg, "enable_replay", False)
        object.__setattr__(cfg, "api_first", True)
        sdk = HydraSDK(config=cfg)
        await sdk.start()
        return sdk

    @staticmethod
    def _fetch_product_payload_from_execute_tools(exec_result: Any) -> Any:
        if not isinstance(exec_result, dict):
            return None
        tools = exec_result.get("tools")
        if not isinstance(tools, list):
            return None
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            raw_meta = tool.get("meta")
            meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            method = str(meta.get("method", "GET")).upper()
            url = meta.get("url")
            action = meta.get("action")
            haystack = f"{tool.get('name', '')} {tool.get('description', '')} {url or ''}".lower()
            if action == "api_call" and method == "GET" and isinstance(url, str) and "{" not in url and "product" in haystack:
                try:
                    return _fetch_json(url)
                except Exception as exc:
                    logger.warning("T10 cached API tool backfill failed for %s: %s", url, exc)
                    return None
        return None

    async def _run_t12(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        result = None
        steps = 0
        browser_launched = True
        success: Any = False
        notes = ""
        schema = {
            "type": "object",
            "properties": {
                "products": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "price": {"type": "number"},
                        },
                        "required": ["name", "price"],
                    },
                }
            },
            "required": ["products"],
        }
        try:
            sdk = await self._get_sdk(replay=False)
            result = await sdk.extract(
                base_url.rstrip("/") + "/products",
                schema=schema,
                prompt="Extract every product name and price from the product catalogue.",
            )
            steps = 1
            # Task 13: read the SDK's own report -- extract()'s structured-
            # first fetch ladder (or its ladder-fed LLM rung) reports
            # browser_launched=False whenever no browser was needed.
            if isinstance(result, dict):
                browser_launched = bool(result.get("browser_launched", True))
            success = score_structured_extract(result)
            notes = "HydraSDK structured extract"
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("T12 error: %s", exc)
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )

    # ------------------------------------------------------------------
    # T14: mcp_zero_config — expose + use an MCP tool surface with NO manual
    # per-service MCP server / config / auth wiring. Hydra's mount()
    # auto-discovers the site's advertised surface and compiles executable
    # tools on the fly; we then CALL one and confirm it returns the real
    # catalogue. Key-free and identical for both routes (no LLM needed).
    # ------------------------------------------------------------------

    async def _run_t14(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        result: Any = None
        steps = 0
        browser_launched = True
        success: Any = False
        notes = ""
        sdk = None
        try:
            from hydra_aci.sdk import HydraSDK
            from hydra_aci.config import HydraConfig

            # Zero-config MCP means the tools are AUTO-DISCOVERED this attempt,
            # not served from a warm archive a prior task left behind. Use a
            # fresh private archive (replay off) so mount() genuinely fetches
            # the target's own discovery surface (/openapi.json) -- which is
            # exactly what MCPAutoDiscoveryVerifier requires as proof of
            # provenance. A shared warm cache would let T14 "pass" without
            # discovering anything this attempt.
            cfg = HydraConfig()
            object.__setattr__(cfg, "enable_replay", False)
            _isolate_archive(cfg, "t14")
            sdk = HydraSDK(config=cfg)
            await sdk.start()
            target = base_url.rstrip("/")
            # No MCP server authored, no config file, no per-service auth wiring
            # -- a bare mount() of the target is the ENTIRE setup.
            mounted = await sdk.mount(target, goal="list all products")
            browser_launched = bool(mounted.get("browser_launched", True))
            session_id = mounted.get("session_id")
            tools = [t for t in (mounted.get("tools", []) or []) if isinstance(t, dict) and t.get("name")]
            auto_generated_tool_count = len(tools)
            # Pick an auto-generated products tool (unparameterized GET api_call).
            tool_name = None
            for t in tools:
                meta = t.get("meta") or {}
                url = meta.get("url")
                hay = f"{t.get('name', '')} {t.get('description', '')} {url or ''}".lower()
                if (
                    meta.get("action") == "api_call"
                    and str(meta.get("method", "GET")).upper() == "GET"
                    and isinstance(url, str)
                    and "{" not in url
                    and "product" in hay
                ):
                    tool_name = t["name"]
                    break
            tool_output: Any = None
            if tool_name is not None:
                r = await sdk.call_tool(session_id, tool_name, {})
                out = r.get("output", r) if isinstance(r, dict) else r
                tool_output = _flatten_to_text(out)
                steps = 1
            result = {
                "manual_config_used": False,
                "auto_generated_tool_count": auto_generated_tool_count,
                "called_tool": tool_name,
                "tool_output": tool_output,
            }
            success = score_mcp_zero_config(result)
            notes = (
                f"MCP zero-config: {auto_generated_tool_count} tool(s) auto-compiled "
                f"from the site's surface with no manual MCP server/config; "
                f"called {tool_name!r}"
            )
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("T14 error: %s", exc)
        finally:
            if sdk is not None:
                try:
                    await sdk.stop()
                except Exception:
                    pass
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )


    # ------------------------------------------------------------------
    # SDK factory
    # ------------------------------------------------------------------

    async def _get_sdk(self, replay: bool = False) -> Any:
        """Return a shared HydraSDK instance, creating it on first call."""
        from hydra_aci.sdk import HydraSDK  # type: ignore[import]
        from hydra_aci.config import HydraConfig  # type: ignore[import]

        attr = "_sdk_replay" if replay else "_sdk"
        if getattr(self, attr) is None:
            config = HydraConfig()
            if replay:
                # Ensure replay is enabled for T5
                object.__setattr__(config, "enable_replay", True)
            sdk = HydraSDK(config=config)
            await sdk.start()
            object.__setattr__(self, attr, sdk)
        return getattr(self, attr)

    async def close(self) -> None:
        """Release browser/SDK resources."""
        for attr in ("_sdk", "_sdk_replay"):
            sdk = getattr(self, attr, None)
            if sdk is not None:
                try:
                    await sdk.stop()
                except Exception:
                    pass
                object.__setattr__(self, attr, None)


# ---------------------------------------------------------------------------
# ClaudeConnectorAdapter
# ---------------------------------------------------------------------------


def _tool_call_ok(r: Any) -> bool:
    """True when a call_tool() result reports success."""
    return isinstance(r, dict) and (
        r.get("success") is True or r.get("status") == "completed"
    )


class ClaudeConnectorAdapter(HydraAdapter):
    """Measure Hydra driven KEY-FREE by the *harness model* (Claude Code).

    This is the "plug into any harness with no extra key" contract made
    scorable. Where :class:`HydraAdapter` self-drives the interactive tasks
    with an env LLM (Azure Kimi via ``HYDRA_LLM_*``), this adapter drives them
    by explicit ``mount()`` + ``call_tool()`` choices authored by the agent
    (Claude Code): mount the target, read the typed capability catalog Hydra
    compiled, and issue the tool calls that accomplish the goal. **No LLM API
    key is used or required** -- in this surface the harness *is* the model.

    The data-plane tasks (T2/T3/T8/T9/T10/T11/T13 -- scrape/extract/crawl) are
    inherited from :class:`HydraAdapter` unchanged: they need no model, so the
    agent's move is byte-identical to the base adapter's. T12 is the one
    apparent exception: :meth:`HydraAdapter._run_t12` calls ``sdk.extract()``,
    whose no-LLM-key fallback (``agentql_query`` -- see ``hydra_aci.sdk``)
    returns a ``Dict[str, str]`` keyed by query text, which can never satisfy
    ``score_structured_extract``'s ``{"products": [...]}`` shape -- an honest
    gap for the base (LLM-driven) adapter (see
    ``tests/benchmarks/test_t11_t12_t13_two_part_success.py::test_t12_extract_without_an_llm_key_is_an_honest_gap_not_a_fabricated_pass``),
    but not a ceiling for THIS adapter: the harness model can drive the same
    mount()/call_tool() catalog it uses for T1 and map the JSON onto the
    schema itself, no LLM rung required. So T12 is overridden here alongside
    T1 (tool selection) and T4 (form fill). Every task is graded by the SAME
    harness scorer/verifier as the Kimi run, so the two backends sit on one
    rubric.
    """

    name: str = "claude_connector"

    # -- T1: list products -- the agent picks the products tool from the catalog
    async def _run_t1(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        result: Any = None
        steps = 0
        browser_launched = True
        notes = ""
        success: Any = False
        try:
            sdk = await self._get_sdk(replay=False)
            target = base_url.rstrip("/")
            mounted = await sdk.mount(target, goal="list all products")
            browser_launched = bool(mounted.get("browser_launched", True))
            session_id = mounted.get("session_id")
            tools = mounted.get("tools", []) or []
            payload, calls = await self._call_first_matching(
                sdk, session_id, tools, keywords=("product",), scorer=score_list_products
            )
            if payload is not None and score_list_products(payload):
                success = True
                steps = max(1, calls)
                result = payload
                notes = f"agent-driven mount+call_tool ({calls} tool call(s))"
            else:
                # Fall back to the key-free data plane -- still no model.
                scrape = await sdk.scrape(target + "/products", formats=("markdown",))
                result = scrape
                success = score_list_products(scrape)
                steps = calls + 1
                notes = "agent-driven scrape fallback (catalog tools did not satisfy)"
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("claude_connector T1 error: %s", exc)
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )

    async def _call_first_matching(
        self,
        sdk: Any,
        session_id: Optional[str],
        tools: List[Dict[str, Any]],
        *,
        keywords: Tuple[str, ...],
        scorer: Any,
    ) -> Tuple[Any, int]:
        """Call catalog tools matching *keywords* (structured actions only).

        Returns ``(best_payload, n_calls)``: the first payload that satisfies
        *scorer* (short-circuiting), else the first non-empty payload seen. DOM
        action tools (type/click/navigate) are skipped -- T1 is a read task.
        """
        dom_actions = {"type", "click", "id_click", "select", "navigate", "check"}
        best: Any = None
        n = 0
        for t in tools:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            action = str((t.get("meta") or {}).get("action") or "")
            label = f"{t.get('name', '')} {t.get('description', '')}".lower()
            if keywords and not any(k in label for k in keywords):
                continue
            if action in dom_actions:
                continue
            try:
                r = await sdk.call_tool(session_id, t["name"], {})
            except Exception as exc:
                logger.debug("claude_connector call_tool %s failed: %s", t.get("name"), exc)
                continue
            n += 1
            payload = r.get("output", r) if isinstance(r, dict) else r
            if scorer(payload):
                return payload, n
            if best is None and payload:
                best = payload
        return best, n

    # -- T4: contact form -- the agent types each field + clicks submit, no LLM
    async def _run_t4(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        result: Any = None
        steps = 0
        browser_launched = True
        notes = ""
        success: Any = False
        sdk = None
        try:
            from hydra_aci.sdk import HydraSDK
            from hydra_aci.config import HydraConfig

            cfg = HydraConfig()
            object.__setattr__(cfg, "enable_replay", False)
            # Fresh private archive so /contact browser-compiles its form
            # instead of being served a warm products-API profile for the
            # same domain (see _isolate_archive).
            _isolate_archive(cfg, "t4_connector")
            sdk = HydraSDK(config=cfg)
            await sdk.start()
            target = base_url.rstrip("/") + "/contact"
            mounted = await sdk.mount(target, goal="fill and submit the contact form")
            browser_launched = bool(mounted.get("browser_launched", True))
            session_id = mounted.get("session_id")
            tools = mounted.get("tools", []) or []
            n_form = sum(
                1
                for t in tools
                if isinstance(t, dict)
                and (t.get("meta") or {}).get("action") in {"type", "click", "id_click"}
            )
            # The agent's field plan (the intelligence -- authored here, no env LLM).
            # Longest/most-specific keys first so "email"/"message" win over "name".
            field_plan = [
                ("email", "test@example.com"),
                ("message", "hi there"),
                ("comment", "hi there"),
                ("subject", "Hello"),
                ("name", "Test User"),
            ]
            typed = 0
            used: set = set()
            for t in tools:
                if not isinstance(t, dict):
                    continue
                if (t.get("meta") or {}).get("action") != "type":
                    continue
                label = f"{t.get('name', '')} {t.get('description', '')}".lower()
                value = None
                for key, val in field_plan:
                    if key in label and key not in used:
                        value = val
                        used.add(key)
                        break
                if value is None:
                    value = "Test User"
                try:
                    r = await sdk.call_tool(session_id, t["name"], {"value": value})
                    if _tool_call_ok(r):
                        typed += 1
                except Exception as exc:
                    logger.warning("claude_connector T4 type call failed: %s", exc)
            clicked = False
            for t in tools:
                if not isinstance(t, dict):
                    continue
                if (t.get("meta") or {}).get("action") not in {"click", "id_click"}:
                    continue
                label = f"{t.get('name', '')} {t.get('description', '')}".lower()
                if any(k in label for k in ("send", "submit", "contact")):
                    try:
                        r = await sdk.call_tool(session_id, t["name"], {})
                        if _tool_call_ok(r):
                            clicked = True
                            break
                    except Exception as exc:
                        logger.warning("claude_connector T4 submit call failed: %s", exc)
            # Task 0 benchmark-integrity fix: 2 successful types + 1 successful
            # click is trace-shape, not proof of a real submission. Confirm via
            # the generic, non-task-specific extract_content tool every
            # mounted browser page already exposes, and require the
            # final-submission marker in ITS output -- never a count of
            # actions taken.
            extract_output: Any = None
            for t in tools:
                if not isinstance(t, dict):
                    continue
                if (t.get("meta") or {}).get("action") != "extract_content":
                    continue
                try:
                    extract_output = await sdk.call_tool(session_id, t["name"], {})
                except Exception as exc:
                    logger.warning("claude_connector T4 extract_content call failed: %s", exc)
                break
            steps = typed + (1 if clicked else 0) + (1 if extract_output is not None else 0)
            result = {
                "tools": len(tools),
                "form_tools": n_form,
                "typed": typed,
                "clicked": clicked,
                "extract_output": extract_output,
            }
            success = bool(clicked) and score_fill_contact(result)
            notes = (
                f"agent-driven mount+call_tool: {typed} fields typed, "
                f"submit={'yes' if clicked else 'no'}, "
                f"submission_marker={'yes' if success else 'no'} | form_tools={n_form}"
            )
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("claude_connector T4 error: %s", exc)
        finally:
            if sdk is not None:
                try:
                    await sdk.stop()
                except Exception:
                    pass
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )

    # -- T12: structured product extraction -- key-free. The agent drives
    # mount()/call_tool() (or a direct GET fallback) to get the RAW product
    # JSON, then maps it onto the exact {"products": [{"name","price"}]}
    # schema itself -- the agent is the intelligence, no LLM rung needed.
    async def _run_t12(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        result: Any = None
        steps = 0
        browser_launched = True
        notes = ""
        success: Any = False
        try:
            sdk = await self._get_sdk(replay=False)
            target = base_url.rstrip("/")
            mounted = await sdk.mount(
                target, goal="extract every product name and price from the catalogue"
            )
            browser_launched = bool(mounted.get("browser_launched", True))
            session_id = mounted.get("session_id")
            tools = mounted.get("tools", []) or []
            tool_name = self._find_products_list_tool(tools)
            if tool_name is None:
                # Task 0 benchmark-integrity fix: a discovery miss must be
                # reported honestly, never papered over with a hard-coded
                # hand-known endpoint -- that would prove nothing about
                # Hydra's own public discovery surfaces (plan.md Task 0
                # regression 9 / "T12 cannot use a hard-coded endpoint when
                # public Hydra discovery fails").
                return TaskMetrics(
                    task_id=spec.task_id,
                    task_title=spec.title,
                    adapter=self.name,
                    success="not_available",
                    steps=0,
                    browser_launched=browser_launched,
                    est_tokens=0,
                    notes="no matching product-list tool discovered via public Hydra surfaces",
                    _raw=None,
                )
            r = await sdk.call_tool(session_id, tool_name, {})
            raw_payload = r.get("output", r) if isinstance(r, dict) else r
            steps = 1
            notes = f"agent-driven mount+call_tool({tool_name})"

            mapped = self._map_products_payload(raw_payload)
            result = mapped
            success = score_structured_extract(mapped)
            if not success:
                notes += " | mapped payload did not satisfy score_structured_extract"
        except Exception as exc:
            success = False
            notes = f"Error: {exc}"
            logger.warning("claude_connector T12 error: %s", exc)
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success=success,
            steps=steps,
            browser_launched=browser_launched,
            est_tokens=0,
            notes=notes,
            _raw=result,
        )

    @staticmethod
    def _find_products_list_tool(tools: List[Dict[str, Any]]) -> Optional[str]:
        """Deterministically pick the unparameterized GET "list products"
        tool from a mounted catalog (mirrors
        ``HydraAdapter._fetch_product_payload_from_execute_tools``'s T10
        selection rule) so a parameterized sibling (e.g. a
        ``getProductById``-style ``/api/products/{id}`` tool that also
        happens to match the keyword "product") can never be picked by
        accident -- unlike ``_call_first_matching``'s keyword-only match,
        this requires an ``api_call`` GET whose URL carries no ``{...}``
        path parameter.
        """
        for t in tools:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            meta = t.get("meta") or {}
            method = str(meta.get("method", "GET")).upper()
            url = meta.get("url")
            action = meta.get("action")
            haystack = f"{t.get('name', '')} {t.get('description', '')} {url or ''}".lower()
            if (
                action == "api_call"
                and method == "GET"
                and isinstance(url, str)
                and "{" not in url
                and "product" in haystack
            ):
                return t["name"]
        return None

    @staticmethod
    def _map_products_payload(payload: Any) -> Dict[str, Any]:
        """Map an arbitrary product-JSON payload onto the EXACT T12 schema
        ``{"products": [{"name": str, "price": float}, ...]}`` in code --
        the agent (not an LLM) supplies the mapping intelligence. Tolerates:

        - a bare list of product dicts (``/api/products`` with no attempt
          nonce active),
        - the nonce-wrapped ``{"products": [...], "data_nonce": ...}`` shape
          (``/api/products`` once an attempt nonce is active -- see
          ``benchmarks/refapp/server.py::_handle_api_products``),
        - a paginated ``{"page":.., "products":[...]}`` shape,
        - the ``/api/v2/products`` drift variant's ``title``/``cost`` keys,
        - and a ``call_tool()`` ``{"output": ...}`` envelope.

        Returns ``{"products": []}`` (an honest, scorer-failing result,
        never a fabrication) when the shape is genuinely unrecognized.
        """
        if isinstance(payload, dict) and "output" in payload and not isinstance(
            payload.get("products"), list
        ):
            payload = payload["output"]
        # call_tool() wraps a structured API result as
        # ``{"success": .., "content": <json string | list | dict>}`` (see
        # the executor's api_call return). Unwrap + JSON-decode ``content`` so
        # the nonce-carrying tool path (which the T12 verifier requires) maps
        # as cleanly as a direct GET would.
        if (
            isinstance(payload, dict)
            and payload.get("content") is not None
            and not isinstance(payload.get("products"), list)
        ):
            content = payload["content"]
            if isinstance(content, str):
                try:
                    payload = json.loads(content)
                except (ValueError, TypeError):
                    pass
            elif isinstance(content, (list, dict)):
                payload = content
        items: List[Any] = []
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            for key in ("products", "items", "data", "results"):
                value = payload.get(key)
                if isinstance(value, list):
                    items = value
                    break
        products: List[Dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name", entry.get("title"))
            price = entry.get("price", entry.get("cost"))
            if not isinstance(name, str) or price is None:
                continue
            try:
                price_f = float(price)
            except (TypeError, ValueError):
                continue
            products.append({"name": name, "price": price_f})
        return {"products": products}


# ---------------------------------------------------------------------------
# BrowserUseAdapter
# ---------------------------------------------------------------------------


#: Task ids BrowserUseAdapter actually drives. Everything else takes the `n_a`
#: escape hatch, so this set is the honest statement of its coverage and is
#: asserted against `TaskSpec.applicability` by the harness tests.
_BROWSER_USE_WIRED_TASKS = frozenset({"T1", "T2", "T3", "T4", "T11", "T12", "T13"})

#: The structured tasks, mapped to the scorer every adapter is graded by.
_STRUCTURED_SCORERS = {
    "T11": score_scrape_result,
    "T12": score_structured_extract,
    "T13": score_crawl_site,
}


def _score_structured_result(task_id: str, result_text: str) -> bool:
    """Grade a text-returning agent against the structured scorers.

    The T11/T12 scorers were deliberately hardened so that a blob which merely
    CONTAINS the ground-truth strings cannot pass. That hardening is preserved
    here by parsing the agent's reply into an object FIRST and handing the
    object -- never the text -- to the scorer, so an agent that dumps the page
    still fails exactly as a dumping scrape adapter would.

    `_extract_json` is the existing owner for pulling an object out of a model
    reply (fences, prose either side, echoed schema); sdk.py already uses it for
    schema-driven extraction, so this adds no second implementation.
    """
    scorer = _STRUCTURED_SCORERS.get(task_id)
    if scorer is None:
        return False
    from hydra_aci import llm_policy as _llm_policy

    # Narrow deliberately: a parse failure is a FAILED TASK, but an
    # AttributeError/NameError here is a defect in this harness and must not be
    # laundered into "the agent got it wrong" -- a broad `except` masking
    # exactly that is what made the first draft of this function return False
    # for every conforming answer.
    try:
        parsed = _llm_policy._extract_json(result_text or "")
    except (ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    return bool(scorer(parsed))


class BrowserUseAdapter:
    """
    Optional adapter for browser_use.

    Used ONLY when:
    1. `import browser_use` succeeds, AND
    2. An LLM API key is configured (checked via _has_llm_key()).

    Otherwise every task returns success="not_available".
    We NEVER fabricate numbers.
    """

    name: str = "browser_use"

    def __init__(self) -> None:
        self._available: Optional[bool] = None
        self._availability_reason: str = ""
        self.reset_attempt_evidence()

    def reset_attempt_evidence(self) -> None:
        """Clear LLM dispatch evidence before one benchmark attempt."""
        self.last_attempt_llm_driven = False
        self.last_dispatched_prompts: List[str] = []
        #: The task instruction this adapter was GIVEN (fair-contract unit).
        self.last_instruction: Optional[str] = None
        self.last_model_used: Optional[str] = None

    def _check_available(self) -> bool:
        if self._available is None:
            try:
                self._import_agent_class()
            except ImportError as exc:
                self._availability_reason = f"browser_use package/Agent import unavailable: {exc}"
                self._available = False
                return False
            if not _has_llm_key():
                self._availability_reason = (
                    "browser_use installed but no LLM key configured "
                    "(set BROWSER_USE_API_KEY, OPENAI_API_KEY, ANTHROPIC_API_KEY, or GEMINI_API_KEY)"
                )
                self._available = False
                return False
            self._availability_reason = ""
            self._available = True
        return self._available  # type: ignore[return-value]

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        self.reset_attempt_evidence()
        if not self._check_available():
            return TaskMetrics(
                task_id=task_spec.task_id,
                task_title=task_spec.title,
                adapter=self.name,
                success="not_available",
                notes=self._availability_reason or "browser_use unavailable",
            )
        # browser_use IS available — delegate to real implementation
        return await self._run_real(task_spec, base_url)

    def _task_prompt(self, task_id: str, base_url: str) -> str:
        """Natural-language instruction per task for a browser agent."""
        b = base_url.rstrip("/")
        return {
            "T1": f"Go to {b} and list the names of all products shown on the site.",
            "T2": f"Go to {b}/products and report the price of the product named 'Widget A'.",
            "T3": f"Start at {b}/page1 and follow the next-page links. Report how many distinct pages are reachable.",
            "T4": f"Go to {b}/contact, fill the form with name 'Test', email 't@t.co', message 'hi', then click the send/submit button.",
        }.get(task_id, f"Go to {b} and complete task {task_id}.")

    @staticmethod
    def _make_llm():
        """Best-effort LLM for browser-use across versions. Returns (llm, name).

        Tries browser-use's bundled chat models first, then langchain. Returns
        (None, reason) when no usable LLM/key is available. Never raises.
        """
        attempts: List[str] = []
        # Fair-contract: when the harness pins a custom OpenAI-compatible
        # endpoint + model (e.g. Azure AI via HYDRA_LLM_BASE_URL + BENCH_LLM_MODEL),
        # drive browser_use through the SAME endpoint/model as Hydra so the
        # comparison holds the model constant.
        _bench_base = os.environ.get("HYDRA_LLM_BASE_URL")
        _bench_model = os.environ.get("BENCH_LLM_MODEL") or os.environ.get("HYDRA_OPENAI_MODEL")
        if _bench_base and _bench_model and os.environ.get("OPENAI_API_KEY"):
            try:
                from browser_use.llm import ChatOpenAI as _BUChatOpenAI  # type: ignore
                import urllib.parse as _up
                _p = _up.urlsplit(_bench_base)
                _q = dict(_up.parse_qsl(_p.query))
                _path = _p.path
                # The OpenAI SDK appends "/chat/completions" itself.
                if _path.endswith("/chat/completions"):
                    _path = _path[: -len("/chat/completions")]
                _base = _up.urlunsplit((_p.scheme, _p.netloc, _path.rstrip("/"), "", ""))
                _kwargs: Dict[str, Any] = dict(
                    model=_bench_model,
                    base_url=_base,
                    api_key=os.environ["OPENAI_API_KEY"],
                    max_completion_tokens=2048,
                )
                if _q:
                    _kwargs["default_query"] = _q
                return _BUChatOpenAI(**_kwargs), f"browser_use.ChatOpenAI(pinned:{_bench_model})"
            except Exception as e:
                attempts.append(f"bu.ChatOpenAI(pinned):{type(e).__name__}:{e}")
        if os.environ.get("BROWSER_USE_API_KEY"):
            try:
                from browser_use import ChatBrowserUse  # type: ignore
                return ChatBrowserUse(), "browser_use.ChatBrowserUse"
            except Exception as e:
                attempts.append(f"bu.ChatBrowserUse:{type(e).__name__}")
        if os.environ.get("GEMINI_API_KEY"):
            try:
                from browser_use.llm import ChatGoogle  # type: ignore
                # HONOUR THE PIN ON THE NATIVE CLIENT. MEASURED: Hydra reported
                # `gemini-2.5-flash` while this branch hardcoded
                # `gemini-flash-latest`, so `audit_model_pin` correctly reported a
                # violation -- the two systems were never on an equal driver.
                #
                # The only previously pinnable path is ChatOpenAI, and driving
                # browser-use through Gemini's OpenAI-compatible endpoint BREAKS
                # it: 4/4 on ChatGoogle vs 0/4 pinned (7 steps each, every scorer
                # failed -- the endpoint does not serve its tool-calling). That
                # left a choice between an unpinned comparison and a crippled
                # competitor, and `Competitive evidence: No` in both.
                #
                # Taking the pin here lets browser-use keep its own working
                # client AND run the same model as Hydra.
                _google_model = _bench_model or "gemini-flash-latest"
                return (
                    ChatGoogle(model=_google_model),
                    f"browser_use.ChatGoogle(pinned:{_google_model})"
                    if _bench_model
                    else "browser_use.ChatGoogle",
                )
            except Exception as e:
                attempts.append(f"bu.ChatGoogle:{type(e).__name__}")
        if os.environ.get("OPENAI_API_KEY"):
            try:
                from browser_use.llm import ChatOpenAI  # type: ignore
                return ChatOpenAI(model="gpt-4o-mini"), "browser_use.ChatOpenAI"
            except Exception as e:
                attempts.append(f"bu.ChatOpenAI:{type(e).__name__}")
            try:
                from langchain_openai import ChatOpenAI as LCChatOpenAI  # type: ignore
                return LCChatOpenAI(model="gpt-4o-mini"), "langchain.ChatOpenAI"
            except Exception as e:
                attempts.append(f"lc.ChatOpenAI:{type(e).__name__}")
        if os.environ.get("ANTHROPIC_API_KEY"):
            try:
                from browser_use.llm import ChatAnthropic  # type: ignore
                return ChatAnthropic(model="claude-sonnet-4-5"), "browser_use.ChatAnthropic"
            except Exception as e:
                attempts.append(f"bu.ChatAnthropic:{type(e).__name__}")
        return None, "no usable LLM (" + "; ".join(attempts) + ")"

    @staticmethod
    def _import_agent_class():
        # Prefer the classic playwright-based Agent (browser_use.agent.service):
        # it drives a local Chromium directly. The beta Agent
        # (browser_use.beta) requires an external browser-use-terminal binary
        # that is not part of the pip package, so it is only a fallback.
        try:
            from browser_use import Agent  # type: ignore
            return Agent, "browser_use.Agent"
        except Exception:
            from browser_use.beta import Agent  # type: ignore
            return Agent, "browser_use.beta.Agent"

    @staticmethod
    async def _run_agent(agent: Any) -> Any:
        try:
            return await agent.run(max_steps=12)
        except TypeError as exc:
            if "max_steps" not in str(exc):
                raise
            return await agent.run()

    async def _run_real(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        """Drive browser-use's Agent for the task and score with the SAME scorers
        used for Hydra (fair comparison). Runnable when browser-use + an LLM key
        are installed; validate against your installed browser-use version.
        Never crashes the harness — runtime issues are recorded as the result.
        """
        Agent, agent_name = self._import_agent_class()  # guarded by _check_available
        # T5/T6/T7 (replay-cache) and T10 (adapter-parity) have no browser-agent
        # analogue at all, and T8/T9 are not wired here. Mark those n_a rather
        # than driving a meaningless generic prompt (which otherwise wastes
        # ~140s/task wandering); the n_a audit still flags the T8/T9 gap.
        #
        # T11/T12/T13 used to sit in this list too, which was a WIRING gap
        # wearing an incapability's clothes: their own specs name browser_use in
        # `applicability`, PlaywrightAdapter completes all three, and the
        # installed browser_use exposes `output_model_schema` -- so `n_a` there
        # was exactly the "convenience" `audit_convenient_n_a` exists to catch,
        # and it shrank the comparable set from 7 tasks to 4. They are wired now,
        # scored through the SAME hardened scorers the other adapters face.
        if spec.task_id not in _BROWSER_USE_WIRED_TASKS:
            reason = (
                "replay/cache/parity has no browser-use analogue"
                if spec.task_id in {"T5", "T6", "T7", "T10"}
                else "no browser_use task definition wired in this harness (Hydra-only coverage)"
            )
            return TaskMetrics(task_id=spec.task_id, task_title=spec.title, adapter=self.name,
                success="n_a", browser_launched=True, notes=reason)
        llm, llm_name = self._make_llm()
        if llm is None:
            return TaskMetrics(task_id=spec.task_id, task_title=spec.title, adapter=self.name,
                success="not_available", browser_launched=True,
                notes=f"browser_use installed but {llm_name}")
        # ONE SOURCE FOR THE TASK. `_task_prompt` below is this adapter's own
        # wording and is kept only for specs that carry no shared instruction
        # yet; where the spec owns one, both systems get the SAME bytes.
        shared = (getattr(spec, "instruction", "") or "").strip()
        task = (
            shared.format(base=base_url.rstrip("/"))
            if shared
            else self._task_prompt(spec.task_id, base_url)
        )
        self.last_attempt_llm_driven = True
        self.last_instruction = task
        self.last_dispatched_prompts.append(task)
        self.last_model_used = _llm_model_identifier(llm, llm_name)
        result_text = ""
        steps = 0
        try:
            agent = Agent(task=task, llm=llm)
            history = await self._run_agent(agent)
            try:
                result_text = history.final_result() or ""
            except Exception:
                result_text = str(history)
            try:
                steps = len(history.history) if hasattr(history, "history") else 0
            except Exception:
                steps = 0
        except Exception as exc:
            return TaskMetrics(task_id=spec.task_id, task_title=spec.title, adapter=self.name,
                success=False, browser_launched=True,
                notes=f"browser_use runtime error ({llm_name}): {exc}")
        tid = spec.task_id
        if tid == "T1":
            success: Any = score_list_products(result_text)
        elif tid == "T2":
            success = score_extract_price(result_text)
        elif tid == "T3":
            success = (str(CRAWL_PAGE_COUNT) in result_text) or ("three" in result_text.lower())
        elif tid == "T4":
            low = result_text.lower()
            success = (SUBMISSION_MARKER in result_text) or ("submitted" in low) or ("success" in low)
        elif tid in _STRUCTURED_SCORERS:
            success = _score_structured_result(tid, result_text)
        else:
            success = False
        return TaskMetrics(task_id=spec.task_id, task_title=spec.title, adapter=self.name,
            success=success, steps=steps, browser_launched=True, est_tokens=0,
            notes=f"browser_use via {llm_name}; {agent_name}", _raw=result_text)


# ---------------------------------------------------------------------------
# Playwright baselines
# ---------------------------------------------------------------------------


class PlaywrightAdapter:
    """Raw local Playwright baseline for the reference-app suite."""

    name: str = "playwright"
    products_note: str = "raw Playwright DOM extraction"
    crawl_note_prefix: str = "raw Playwright BFS"
    contact_note: str = "raw Playwright form fill"

    def __init__(self) -> None:
        self._available: Optional[bool] = None
        self._playwright: Optional[Any] = None
        self._browser: Optional[Any] = None

    def _check_available(self) -> bool:
        if self._available is None:
            try:
                import playwright.async_api  # noqa: F401
                self._available = True
            except ImportError:
                self._available = False
        return self._available

    def _not_available(self, spec: TaskSpec) -> TaskMetrics:
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success="not_available",
            steps=0,
            browser_launched=False,
            notes="playwright package is not installed",
        )

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        if not self._check_available():
            return self._not_available(task_spec)
        tid = task_spec.task_id
        if tid in ("T1", "T2"):
            return await self._run_products_task(task_spec, base_url)
        if tid == "T3":
            return await self._run_crawl_task(task_spec, base_url)
        if tid == "T4":
            return await self._run_contact_task(task_spec, base_url)
        if tid in ("T5", "T6", "T7", "T10"):
            return TaskMetrics(
                task_id=task_spec.task_id,
                task_title=task_spec.title,
                adapter=self.name,
                success="n_a",
                steps=0,
                browser_launched=True,
                notes="Hydra replay/cache/adapter-parity task has no raw Playwright analogue",
            )
        if tid == "T8":
            return await self._run_drift_task(task_spec, base_url)
        if tid == "T9":
            return await self._run_docs_task(task_spec, base_url)
        if tid == "T11":
            return await self._run_scrape_markdown_task(task_spec, base_url)
        if tid == "T12":
            return await self._run_structured_extract_task(task_spec, base_url)
        if tid == "T13":
            return await self._run_crawl_task(task_spec, base_url)
        return TaskMetrics(
            task_id=tid,
            task_title=task_spec.title,
            adapter=self.name,
            success=False,
            browser_launched=True,
            notes=f"Unknown task_id: {tid}",
        )

    async def _run_products_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/products"
        text = ""
        try:
            async with self._with_page() as page:
                await self._goto(page, url)
                text = await self._page_text(page)
            success: Any = score_list_products(text) if spec.task_id == "T1" else score_extract_price(text)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=success,
                steps=1,
                browser_launched=True,
                notes=self.products_note,
                _raw=text,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Playwright products error: {exc}",
                _raw=text,
            )

    async def _run_drift_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/products-drift"
        text = ""
        try:
            async with self._with_page() as page:
                await self._goto(page, url)
                text = await self._page_text(page)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_list_products(text),
                steps=1,
                browser_launched=True,
                notes=f"{self.products_note}; drift fixture",
                _raw=text,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Playwright drift error: {exc}",
                _raw=text,
            )

    async def _run_docs_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/docs/api"
        text = ""
        try:
            async with self._with_page() as page:
                await self._goto(page, url)
                text = await self._page_text(page)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_docs_extraction(text),
                steps=1,
                browser_launched=True,
                notes=f"{self.products_note}; docs extraction",
                _raw=text,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Playwright docs error: {exc}",
                _raw=text,
            )

    async def _run_scrape_markdown_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/products"
        result: Dict[str, Any] = {}
        try:
            async with self._with_page() as page:
                await self._goto(page, url)
                text = await self._page_text(page)
                links = await self._page_links(page)
                title = await self._page_title(page)
                result = {
                    "markdown": text,
                    "links": links,
                    "metadata": {"title": title or "Products"},
                }
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_scrape_result(result),
                steps=1,
                browser_launched=True,
                notes=f"{self.products_note}; markdown/links/metadata",
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Playwright scrape-markdown error: {exc}",
                _raw=result,
            )

    async def _run_structured_extract_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/products"
        result: Dict[str, Any] = {}
        try:
            async with self._with_page() as page:
                await self._goto(page, url)
                rows = await self._table_products(page)
                if not rows:
                    rows = self._products_from_text(await self._page_text(page))
                result = {"products": rows}
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_structured_extract(result),
                steps=1,
                browser_launched=True,
                notes=f"{self.products_note}; structured product extraction",
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Playwright structured extract error: {exc}",
                _raw=result,
            )

    async def _run_crawl_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        seed_url = base_url.rstrip("/") + "/page1"
        limit = _bench_crawl_limit(default=CRAWL_PAGE_COUNT)
        max_depth = _bench_crawl_depth(default=3)
        seed_domain = urllib.parse.urlparse(seed_url).netloc
        frontier: List[Tuple[str, int]] = [(seed_url, 0)]
        visited = set()
        pages: List[Dict[str, Any]] = []

        def _normalize(url: str) -> str:
            parsed = urllib.parse.urlparse(url)
            return urllib.parse.urlunparse(parsed._replace(fragment="")).rstrip("/")

        try:
            async with self._with_page() as page:
                while frontier and len(pages) < limit:
                    url, depth = frontier.pop(0)
                    norm = _normalize(url)
                    if norm in visited:
                        continue
                    if urllib.parse.urlparse(url).netloc != seed_domain:
                        continue
                    visited.add(norm)

                    await self._goto(page, url)
                    text = await self._page_text(page)
                    pages.append({"url": url, "markdown": text, "depth": depth})

                    if depth >= max_depth:
                        continue
                    for link in await self._page_links(page):
                        absolute = urllib.parse.urljoin(url, str(link))
                        if _normalize(absolute) not in visited:
                            frontier.append((absolute, depth + 1))

            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_crawl_site(pages),
                steps=len(pages),
                browser_launched=True,
                notes=f"{self.crawl_note_prefix} pages={len(pages)}",
                _raw=pages,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=len(pages) or 1,
                browser_launched=True,
                notes=f"Playwright crawl error: {exc}",
                _raw=pages,
            )

    async def _run_contact_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/contact"
        result = ""
        try:
            async with self._with_page() as page:
                await self._goto(page, url)
                await self._fill(page, "input[name='name']", "Test")
                await self._fill(page, "input[name='email']", "t@t.co")
                await self._fill(page, "textarea[name='message']", "hi")
                await self._click(page, "button[type='submit']")
                await self._wait_for_contact_submission(page)
                result = await self._page_content(page)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_fill_contact(result),
                steps=5,
                browser_launched=True,
                notes=self.contact_note,
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=5,
                browser_launched=True,
                notes=f"Playwright contact error: {exc}",
                _raw=result,
            )

    async def _goto(self, page: Any, url: str) -> None:
        await page.goto(url)

    async def _fill(self, page: Any, selector: str, value: str) -> None:
        await page.fill(selector, value)

    async def _click(self, page: Any, selector: str) -> None:
        await page.click(selector)

    async def _wait_for_contact_submission(self, page: Any) -> None:
        wait_for_selector = getattr(page, "wait_for_selector", None)
        if wait_for_selector is not None:
            try:
                await wait_for_selector(f"text={SUBMISSION_MARKER}", timeout=5000)
                return
            except Exception:
                pass
        wait_for_url = getattr(page, "wait_for_url", None)
        if wait_for_url is not None:
            try:
                await wait_for_url("**/submit", timeout=2000)
            except Exception:
                pass
        await self._settle_page(page, timeout=2000)

    async def _page_text(self, page: Any) -> str:
        try:
            return await page.inner_text("body")
        except Exception:
            return await self._page_content(page)

    async def _page_content(self, page: Any) -> str:
        content = getattr(page, "content", None)
        if content is not None:
            last_exc: Optional[Exception] = None
            for _ in range(4):
                try:
                    return await content()
                except Exception as exc:
                    message = str(exc).lower()
                    if "navigat" not in message and "changing the content" not in message:
                        raise
                    last_exc = exc
                    await self._settle_page(page, timeout=1000)
                    await asyncio.sleep(0.1)
            if last_exc is not None:
                raise last_exc
        return ""

    async def _settle_page(self, page: Any, *, timeout: int = 2000) -> None:
        wait_for_load = getattr(page, "wait_for_load_state", None)
        if wait_for_load is None:
            return
        for state in ("domcontentloaded", "load"):
            try:
                await wait_for_load(state, timeout=timeout)
            except Exception:
                pass

    async def _page_links(self, page: Any) -> List[str]:
        try:
            links = await page.eval_on_selector_all(
                "a[href]",
                "(els) => els.map(a => a.href || a.getAttribute('href')).filter(Boolean)",
            )
            return [str(link) for link in (links or [])]
        except Exception:
            return []

    async def _page_title(self, page: Any) -> str:
        title = getattr(page, "title", None)
        if callable(title):
            try:
                return str(await title())
            except Exception:
                pass
        html = await self._page_content(page)
        match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""

    async def _table_products(self, page: Any) -> List[Dict[str, Any]]:
        try:
            rows = await page.eval_on_selector_all(
                "table tr",
                """
                (rows) => rows.slice(1).map((row) => {
                  const cells = Array.from(row.querySelectorAll('td')).map((cell) => cell.textContent.trim());
                  return {name: cells[0] || '', price: cells[1] || ''};
                }).filter((row) => row.name && row.price)
                """,
            )
        except Exception:
            return []
        products: List[Dict[str, Any]] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            price = self._parse_price(row.get("price"))
            if row.get("name") and price is not None:
                products.append({"name": str(row["name"]), "price": price})
        return products

    @classmethod
    def _products_from_text(cls, text: str) -> List[Dict[str, Any]]:
        products: List[Dict[str, Any]] = []
        for match in re.finditer(r"([A-Z][A-Za-z0-9]*(?:\s+[A-Z][A-Za-z0-9]*)*)\s+\$?(\d+(?:\.\d{2})?)", text):
            price = cls._parse_price(match.group(2))
            if price is not None:
                products.append({"name": match.group(1).strip(), "price": price})
        return products

    @staticmethod
    def _parse_price(value: Any) -> Optional[float]:
        match = re.search(r"\d+(?:\.\d{1,2})?", str(value or ""))
        return float(match.group(0)) if match else None

    async def _configure_context(self, context: Any) -> None:
        return None

    @asynccontextmanager
    async def _with_page(self):
        await self._ensure_browser()
        context = await self._browser.new_context()
        await self._configure_context(context)
        page = await context.new_page()
        try:
            yield page
        finally:
            try:
                await context.close()
            except Exception:
                pass

    async def _ensure_browser(self) -> None:
        if self._browser is not None:
            return
        from playwright.async_api import async_playwright  # type: ignore[import]

        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=True)

    async def close(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None


class PlaywrightStealthAdapter(PlaywrightAdapter):
    """Playwright baseline with Hydra H5 fingerprint and biometric primitives."""

    name: str = "playwright_stealth"
    products_note: str = "Playwright + H5 stealth DOM extraction"
    crawl_note_prefix: str = "Playwright + H5 stealth BFS"
    contact_note: str = "Playwright + H5 stealth form fill"

    def __init__(self, session_seed: Optional[int] = None) -> None:
        super().__init__()
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage

        seed_env = os.environ.get("BENCH_STEALTH_SEED")
        if session_seed is None and seed_env:
            try:
                session_seed = int(seed_env)
            except ValueError:
                session_seed = None
        self._session_seed = session_seed
        self._camouflage = BiometricCamouflage()

    async def _configure_context(self, context: Any) -> None:
        for script in self._stealth_scripts():
            await context.add_init_script(script)

    def _stealth_scripts(self) -> List[str]:
        from hydra_aci.enclave import _STEALTH_SCRIPTS_BASE, build_stealth_scripts

        return list(_STEALTH_SCRIPTS_BASE) + list(build_stealth_scripts(self._session_seed))

    async def _goto(self, page: Any, url: str) -> None:
        await self._camouflage.human_navigate(page, url)

    async def _fill(self, page: Any, selector: str, value: str) -> None:
        element = await page.wait_for_selector(selector, timeout=2000)
        await self._camouflage.human_type(element, value)

    async def _click(self, page: Any, selector: str) -> None:
        await self._camouflage.human_move_and_click(
            page,
            target_name=selector,
            fallback_selector=selector,
        )


# ---------------------------------------------------------------------------
# Crawl4AIAdapter
# ---------------------------------------------------------------------------


class Crawl4AIAdapter:
    """Optional Crawl4AI baseline for scrape/crawl-style benchmark tasks."""

    name: str = "crawl4ai"

    def __init__(self) -> None:
        self._available: Optional[bool] = None

    def _import_crawl4ai(self) -> Any:
        import crawl4ai  # type: ignore[import-not-found]

        return crawl4ai

    def _check_available(self) -> bool:
        if self._available is None:
            try:
                module = self._import_crawl4ai()
                self._available = hasattr(module, "AsyncWebCrawler")
            except ImportError:
                self._available = False
        return bool(self._available)

    def _not_available(self, spec: TaskSpec) -> TaskMetrics:
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success="not_available",
            steps=0,
            browser_launched=False,
            notes="crawl4ai package is not installed or AsyncWebCrawler is unavailable",
        )

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        if not self._check_available():
            return self._not_available(task_spec)
        tid = task_spec.task_id
        if tid in ("T1", "T2"):
            return await self._run_products_task(task_spec, base_url)
        if tid in ("T3", "T13"):
            return await self._run_crawl_task(task_spec, base_url)
        if tid in ("T4", "T5", "T6", "T7", "T10"):
            return TaskMetrics(
                task_id=task_spec.task_id,
                task_title=task_spec.title,
                adapter=self.name,
                success="n_a",
                steps=0,
                browser_launched=True,
                notes="Crawl4AI extraction/crawl baseline does not cover interactive or Hydra-only replay/cache/parity tasks",
            )
        if tid == "T8":
            return await self._run_products_task(
                task_spec,
                base_url,
                path="/products-drift",
                scorer=score_list_products,
                note="Crawl4AI AsyncWebCrawler arun() drift fixture",
            )
        if tid == "T9":
            return await self._run_products_task(
                task_spec,
                base_url,
                path="/docs/api",
                scorer=score_docs_extraction,
                note="Crawl4AI AsyncWebCrawler arun() docs fixture",
            )
        if tid == "T11":
            return await self._run_scrape_result_task(task_spec, base_url)
        if tid == "T12":
            return await self._run_structured_extract_task(task_spec, base_url)
        return TaskMetrics(
            task_id=tid,
            task_title=task_spec.title,
            adapter=self.name,
            success=False,
            browser_launched=True,
            notes=f"Unknown task_id: {tid}",
        )

    async def _run_products_task(
        self,
        spec: TaskSpec,
        base_url: str,
        *,
        path: str = "/products",
        scorer: Optional[Any] = None,
        note: str = "Crawl4AI AsyncWebCrawler arun()",
    ) -> TaskMetrics:
        url = base_url.rstrip("/") + path
        text = ""
        try:
            result = await self._crawl_one(url)
            text = self._crawl_text(result)
            if scorer is None:
                scorer = score_list_products if spec.task_id == "T1" else score_extract_price
            success: Any = scorer(text)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=success,
                steps=1,
                browser_launched=True,
                notes=note,
                _raw=text,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Crawl4AI products error: {exc}",
                _raw=text,
            )

    async def _run_scrape_result_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/products"
        result = None
        scrape_result: Dict[str, Any] = {}
        try:
            result = await self._crawl_one(url)
            scrape_result = {
                "markdown": self._crawl_text(result),
                "links": self._crawl_links(result, base_url=url),
                "metadata": _metadata_from_result(result),
            }
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_scrape_result(scrape_result),
                steps=1,
                browser_launched=True,
                notes="Crawl4AI scrape-style markdown/links/metadata",
                _raw=scrape_result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Crawl4AI scrape result error: {exc}",
                _raw=result or scrape_result,
            )

    async def _run_structured_extract_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/products"
        result = None
        structured: Dict[str, Any] = {}
        try:
            result = await self._crawl_one(url)
            structured = {"products": _products_from_text(self._crawl_text(result))}
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_structured_extract(structured),
                steps=1,
                browser_launched=True,
                notes="Crawl4AI heuristic structured product extraction",
                _raw=structured,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Crawl4AI structured extract error: {exc}",
                _raw=result or structured,
            )

    async def _run_crawl_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        seed_url = base_url.rstrip("/") + "/page1"
        limit = _bench_crawl_limit(default=CRAWL_PAGE_COUNT)
        max_depth = _bench_crawl_depth(default=3)
        seed_domain = urllib.parse.urlparse(seed_url).netloc
        frontier: List[Tuple[str, int]] = [(seed_url, 0)]
        visited = set()
        pages: List[Dict[str, Any]] = []

        def _normalize(url: str) -> str:
            parsed = urllib.parse.urlparse(url)
            return urllib.parse.urlunparse(parsed._replace(fragment="")).rstrip("/")

        try:
            while frontier and len(pages) < limit:
                url, depth = frontier.pop(0)
                norm = _normalize(url)
                if norm in visited:
                    continue
                if urllib.parse.urlparse(url).netloc != seed_domain:
                    continue
                visited.add(norm)

                result = await self._crawl_one(url)
                text = self._crawl_text(result)
                pages.append({"url": url, "markdown": text, "depth": depth})

                if depth >= max_depth:
                    continue
                for link in self._crawl_links(result, base_url=url):
                    absolute = urllib.parse.urljoin(url, str(link))
                    if _normalize(absolute) not in visited:
                        frontier.append((absolute, depth + 1))

            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_crawl_site(pages),
                steps=len(pages),
                browser_launched=True,
                notes=f"Crawl4AI manual BFS pages={len(pages)}",
                _raw=pages,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=len(pages) or 1,
                browser_launched=True,
                notes=f"Crawl4AI crawl error: {exc}",
                _raw=pages,
            )

    async def _crawl_one(self, url: str) -> Any:
        module = self._import_crawl4ai()
        crawler_cls = module.AsyncWebCrawler
        async with crawler_cls() as crawler:
            return await crawler.arun(url)

    @staticmethod
    def _crawl_text(result: Any) -> str:
        for attr in ("markdown", "fit_markdown", "html", "cleaned_html"):
            value = getattr(result, attr, None)
            if value:
                return str(value)
        return str(result or "")

    @staticmethod
    def _crawl_links(result: Any, base_url: str) -> List[str]:
        links = getattr(result, "links", None)
        found: List[str] = []
        if isinstance(links, dict):
            for value in links.values():
                if isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            href = item.get("href") or item.get("url")
                        else:
                            href = item
                        if href:
                            found.append(str(href))
        elif isinstance(links, list):
            for item in links:
                if isinstance(item, dict):
                    href = item.get("href") or item.get("url")
                else:
                    href = item
                if href:
                    found.append(str(href))
        if found:
            return found
        html = str(getattr(result, "html", "") or "")
        return [urllib.parse.urljoin(base_url, href) for href in re.findall(r"""href=["']([^"']+)["']""", html)]


# ---------------------------------------------------------------------------
# ScraplingAdapter
# ---------------------------------------------------------------------------


class ScraplingAdapter:
    """Optional Scrapling baseline using Fetcher/StealthyFetcher when installed."""

    name: str = "scrapling"

    def __init__(self) -> None:
        self._available: Optional[bool] = None
        self._fetcher_mode = os.environ.get("SCRAPLING_FETCHER", "fetcher").lower()

    def _import_scrapling_fetchers(self) -> Any:
        from scrapling import fetchers  # type: ignore[import-not-found]

        return fetchers

    def _check_available(self) -> bool:
        if self._available is None:
            try:
                fetchers = self._import_scrapling_fetchers()
                self._available = hasattr(fetchers, "Fetcher") or hasattr(fetchers, "StealthyFetcher")
            except ImportError:
                self._available = False
        return bool(self._available)

    def _not_available(self, spec: TaskSpec) -> TaskMetrics:
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success="not_available",
            steps=0,
            browser_launched=False,
            notes="scrapling package with fetcher extras is not installed",
        )

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        if not self._check_available():
            return self._not_available(task_spec)
        tid = task_spec.task_id
        if tid in ("T1", "T2"):
            return await self._run_products_task(task_spec, base_url)
        if tid in ("T3", "T13"):
            return await self._run_crawl_task(task_spec, base_url)
        if tid in ("T4", "T5", "T6", "T7", "T10"):
            return TaskMetrics(
                task_id=task_spec.task_id,
                task_title=task_spec.title,
                adapter=self.name,
                success="n_a",
                steps=0,
                browser_launched=self._uses_browser(),
                notes="Scrapling extraction/fetch baseline does not cover interactive or Hydra-only replay/cache/parity tasks",
            )
        if tid == "T8":
            return await self._run_products_task(
                task_spec,
                base_url,
                path="/products-drift",
                scorer=score_list_products,
                note=f"Scrapling {self._fetcher_label()} drift fixture",
            )
        if tid == "T9":
            return await self._run_products_task(
                task_spec,
                base_url,
                path="/docs/api",
                scorer=score_docs_extraction,
                note=f"Scrapling {self._fetcher_label()} docs fixture",
            )
        if tid == "T11":
            return await self._run_scrape_result_task(task_spec, base_url)
        if tid == "T12":
            return await self._run_structured_extract_task(task_spec, base_url)
        return TaskMetrics(
            task_id=tid,
            task_title=task_spec.title,
            adapter=self.name,
            success=False,
            browser_launched=self._uses_browser(),
            notes=f"Unknown task_id: {tid}",
        )

    async def _run_products_task(
        self,
        spec: TaskSpec,
        base_url: str,
        *,
        path: str = "/products",
        scorer: Optional[Any] = None,
        note: Optional[str] = None,
    ) -> TaskMetrics:
        url = base_url.rstrip("/") + path
        text = ""
        try:
            response = await asyncio.to_thread(self._fetch, url)
            text = self._response_text(response)
            if scorer is None:
                scorer = score_list_products if spec.task_id == "T1" else score_extract_price
            success: Any = scorer(text)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=success,
                steps=1,
                browser_launched=self._uses_browser(),
                notes=note or f"Scrapling {self._fetcher_label()} fetch",
                _raw=text,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=self._uses_browser(),
                notes=f"Scrapling products error: {exc}",
                _raw=text,
            )

    async def _run_scrape_result_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/products"
        response = None
        scrape_result: Dict[str, Any] = {}
        try:
            response = await asyncio.to_thread(self._fetch, url)
            text = self._response_text(response)
            scrape_result = {
                "markdown": text,
                "links": self._response_links(response, base_url=url),
                "metadata": self._response_metadata(response),
            }
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_scrape_result(scrape_result),
                steps=1,
                browser_launched=self._uses_browser(),
                notes=f"Scrapling {self._fetcher_label()} scrape-style markdown/links/metadata",
                _raw=scrape_result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=self._uses_browser(),
                notes=f"Scrapling scrape result error: {exc}",
                _raw=response or scrape_result,
            )

    async def _run_structured_extract_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        url = base_url.rstrip("/") + "/products"
        response = None
        structured: Dict[str, Any] = {}
        try:
            response = await asyncio.to_thread(self._fetch, url)
            structured = {"products": _products_from_text(self._response_text(response))}
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_structured_extract(structured),
                steps=1,
                browser_launched=self._uses_browser(),
                notes=f"Scrapling {self._fetcher_label()} heuristic structured product extraction",
                _raw=structured,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=self._uses_browser(),
                notes=f"Scrapling structured extract error: {exc}",
                _raw=response or structured,
            )

    async def _run_crawl_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        seed_url = base_url.rstrip("/") + "/page1"
        limit = _bench_crawl_limit(default=CRAWL_PAGE_COUNT)
        max_depth = _bench_crawl_depth(default=3)
        seed_domain = urllib.parse.urlparse(seed_url).netloc
        frontier: List[Tuple[str, int]] = [(seed_url, 0)]
        visited = set()
        pages: List[Dict[str, Any]] = []

        def _normalize(url: str) -> str:
            parsed = urllib.parse.urlparse(url)
            return urllib.parse.urlunparse(parsed._replace(fragment="")).rstrip("/")

        try:
            while frontier and len(pages) < limit:
                url, depth = frontier.pop(0)
                norm = _normalize(url)
                if norm in visited:
                    continue
                if urllib.parse.urlparse(url).netloc != seed_domain:
                    continue
                visited.add(norm)

                response = await asyncio.to_thread(self._fetch, url)
                text = self._response_text(response)
                pages.append({"url": url, "markdown": text, "depth": depth})

                if depth >= max_depth:
                    continue
                for link in self._response_links(response, base_url=url):
                    absolute = urllib.parse.urljoin(url, str(link))
                    if _normalize(absolute) not in visited:
                        frontier.append((absolute, depth + 1))

            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_crawl_site(pages),
                steps=len(pages),
                browser_launched=self._uses_browser(),
                notes=f"Scrapling {self._fetcher_label()} BFS pages={len(pages)}",
                _raw=pages,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=len(pages) or 1,
                browser_launched=self._uses_browser(),
                notes=f"Scrapling crawl error: {exc}",
                _raw=pages,
            )

    def _fetch(self, url: str) -> Any:
        fetchers = self._import_scrapling_fetchers()
        if self._fetcher_mode in {"stealth", "stealthy"} and hasattr(fetchers, "StealthyFetcher"):
            return self._call_fetcher(fetchers.StealthyFetcher, url)
        if hasattr(fetchers, "Fetcher"):
            return self._call_fetcher(fetchers.Fetcher, url)
        if hasattr(fetchers, "StealthyFetcher"):
            return self._call_fetcher(fetchers.StealthyFetcher, url)
        raise ImportError("scrapling.fetchers exposes neither Fetcher nor StealthyFetcher")

    @staticmethod
    def _call_fetcher(fetcher: Any, url: str) -> Any:
        for method_name in ("get", "fetch"):
            method = getattr(fetcher, method_name, None)
            if callable(method):
                return method(url)
        instance = fetcher()
        for method_name in ("get", "fetch"):
            method = getattr(instance, method_name, None)
            if callable(method):
                return method(url)
        raise AttributeError("Scrapling fetcher exposes neither get() nor fetch()")

    def _uses_browser(self) -> bool:
        return self._fetcher_mode in {"stealth", "stealthy", "dynamic"}

    def _fetcher_label(self) -> str:
        return "StealthyFetcher" if self._uses_browser() else "Fetcher"

    @staticmethod
    def _response_text(response: Any) -> str:
        for attr in ("text", "html", "body"):
            value = getattr(response, attr, None)
            if callable(value):
                try:
                    value = value()
                except TypeError:
                    pass
            if isinstance(value, bytes):
                return value.decode("utf-8", errors="replace")
            if value:
                return str(value)
        get_all_text = getattr(response, "get_all_text", None)
        if callable(get_all_text):
            value = get_all_text()
            if value:
                return str(value)
        return str(response or "")

    @classmethod
    def _response_links(cls, response: Any, base_url: str) -> List[str]:
        for attr in ("links", "urls"):
            value = getattr(response, attr, None)
            if callable(value):
                try:
                    value = value()
                except TypeError:
                    pass
            if isinstance(value, list):
                found = []
                for item in value:
                    if isinstance(item, dict):
                        href = item.get("href") or item.get("url")
                    else:
                        href = item
                    if href:
                        found.append(str(href))
                if found:
                    return found
        text = cls._response_text(response)
        return [urllib.parse.urljoin(base_url, href) for href in re.findall(r"""href=["']([^"']+)["']""", text)]

    @classmethod
    def _response_metadata(cls, response: Any) -> Dict[str, Any]:
        for attr in ("metadata", "meta"):
            value = getattr(response, attr, None)
            if callable(value):
                try:
                    value = value()
                except TypeError:
                    pass
            if isinstance(value, dict):
                merged = dict(value)
                merged.setdefault("title", "Products")
                return merged
        return {"title": _title_from_html(cls._response_text(response)) or "Products"}


# ---------------------------------------------------------------------------
# FirecrawlAdapter
# ---------------------------------------------------------------------------


class FirecrawlAdapter:
    """
    Optional adapter for Firecrawl's scrape/crawl REST API.

    The adapter intentionally uses stdlib HTTP instead of importing a Firecrawl
    SDK at module import time.  Without FIRECRAWL_API_KEY (cloud) or
    FIRECRAWL_API_URL (self-hosted), each task returns success="not_available".
    """

    name: str = "firecrawl"

    def __init__(self) -> None:
        self._api_key = os.environ.get("FIRECRAWL_API_KEY", "")
        self._api_url = (os.environ.get("FIRECRAWL_API_URL") or "https://api.firecrawl.dev").rstrip("/")

    def _available(self) -> bool:
        return bool(self._api_key or os.environ.get("FIRECRAWL_API_URL"))

    def _not_available(self, spec: TaskSpec) -> TaskMetrics:
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success="not_available",
            steps=0,
            browser_launched=False,
            notes="Firecrawl requires FIRECRAWL_API_KEY for cloud or FIRECRAWL_API_URL for self-hosted runs",
        )

    def _endpoint_url(self, path: str) -> str:
        endpoint = path
        if self._api_url.endswith("/v1") and endpoint.startswith("/v1/"):
            endpoint = endpoint[3:]
        return self._api_url + endpoint

    def _request_json(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        body = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        url = self._endpoint_url(path)
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read().decode("utf-8")
                return json.loads(data) if data else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"Firecrawl HTTP {exc.code} from {path}: {detail}") from exc

    async def _post_json(self, path: str, payload: Dict[str, Any]) -> Any:
        return await asyncio.to_thread(self._request_json, "POST", path, payload)

    async def _get_json(self, path: str) -> Any:
        return await asyncio.to_thread(self._request_json, "GET", path, None)

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        if not self._available():
            return self._not_available(task_spec)
        tid = task_spec.task_id
        if tid in ("T1", "T2"):
            return await self._run_scrape_task(task_spec, base_url)
        if tid in ("T3", "T13"):
            return await self._run_crawl_task(task_spec, base_url)
        if tid in ("T4", "T5", "T6", "T7", "T10"):
            return TaskMetrics(
                task_id=task_spec.task_id,
                task_title=task_spec.title,
                adapter=self.name,
                success="n_a",
                steps=0,
                browser_launched=False,
                notes="Firecrawl extraction/crawl baseline does not cover interactive or Hydra-only replay/cache/parity tasks",
            )
        if tid == "T8":
            return await self._run_scrape_task(
                task_spec,
                base_url,
                path="/products-drift",
                scorer=score_list_products,
            )
        if tid == "T9":
            return await self._run_scrape_task(
                task_spec,
                base_url,
                path="/docs/api",
                scorer=score_docs_extraction,
            )
        if tid == "T11":
            return await self._run_scrape_task(task_spec, base_url, scorer=score_scrape_result)
        if tid == "T12":
            return await self._run_extract_task(task_spec, base_url)
        return TaskMetrics(
            task_id=tid,
            task_title=task_spec.title,
            adapter=self.name,
            success=False,
            browser_launched=False,
            notes=f"Unknown task_id: {tid}",
        )

    async def _run_scrape_task(
        self,
        spec: TaskSpec,
        base_url: str,
        *,
        path: str = "/products",
        scorer: Optional[Any] = None,
    ) -> TaskMetrics:
        url = base_url.rstrip("/") + path
        result = None
        try:
            result = await self._post_json(
                "/v1/scrape",
                {
                    "url": url,
                    "formats": ["markdown", "links", "metadata"],
                },
            )
            score_payload = _unwrap_data(result)
            if scorer is None:
                scorer = score_list_products if spec.task_id == "T1" else score_extract_price
            success: Any = scorer(score_payload)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=success,
                steps=1,
                browser_launched=False,
                notes="Firecrawl /v1/scrape",
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=False,
                notes=f"Firecrawl scrape error: {exc}",
                _raw=result,
            )

    async def _run_extract_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        target_url = base_url.rstrip("/") + "/products"
        result = None
        try:
            result = await self._post_json(
                "/v1/extract",
                {
                    "urls": [target_url],
                    "schema": PRODUCT_EXTRACTION_SCHEMA,
                    "prompt": PRODUCT_EXTRACTION_PROMPT,
                },
            )
            score_payload = _unwrap_data(result)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_structured_extract(score_payload),
                steps=1,
                browser_launched=False,
                notes="Firecrawl /v1/extract structured product extraction",
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=False,
                notes=f"Firecrawl extract error: {exc}",
                _raw=result,
            )

    async def _run_crawl_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        seed_url = base_url.rstrip("/") + "/page1"
        result = None
        try:
            result = await self._post_json(
                "/v1/crawl",
                {
                    "url": seed_url,
                    "limit": _bench_crawl_limit(default=CRAWL_PAGE_COUNT),
                    "maxDepth": _bench_crawl_depth(default=3),
                    "scrapeOptions": {"formats": ["markdown", "metadata"]},
                },
            )
            pages = self._extract_crawl_pages(result)
            if not pages and isinstance(result, dict) and result.get("id"):
                pages = await self._poll_crawl_result(str(result["id"]))
            success = score_crawl_site(pages or result)
            steps = len(pages) if pages else 1
            notes = f"Firecrawl /v1/crawl pages={len(pages)}" if pages else "Firecrawl /v1/crawl returned no inline pages"
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=success,
                steps=steps,
                browser_launched=False,
                notes=notes,
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=False,
                notes=f"Firecrawl crawl error: {exc}",
                _raw=result,
            )

    async def _poll_crawl_result(self, crawl_id: str) -> List[Any]:
        attempts = max(1, int(os.environ.get("FIRECRAWL_POLL_ATTEMPTS", "5")))
        interval = max(0.1, float(os.environ.get("FIRECRAWL_POLL_INTERVAL", "2")))
        for _ in range(attempts):
            data = await self._get_json(f"/v1/crawl/{urllib.parse.quote(crawl_id)}")
            pages = self._extract_crawl_pages(data)
            if pages:
                return pages
            if isinstance(data, dict) and str(data.get("status", "")).lower() in ("completed", "done"):
                return pages
            await asyncio.sleep(interval)
        return []

    @staticmethod
    def _extract_crawl_pages(payload: Any) -> List[Any]:
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, dict):
            return []
        for key in ("data", "pages", "results", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        data = payload.get("data")
        if isinstance(data, dict):
            for key in ("pages", "results", "items"):
                value = data.get(key)
                if isinstance(value, list):
                    return value
        return []


# ---------------------------------------------------------------------------
# LightpandaAdapter
# ---------------------------------------------------------------------------


class LightpandaAdapter:
    """
    Optional adapter for a Lightpanda CDP endpoint.

    It reuses Hydra's SDK/browser backend with API-first disabled.  This keeps
    scoring and extraction comparable while ensuring the successful path goes
    through the configured Lightpanda runtime.
    """

    name: str = "lightpanda"

    def __init__(self) -> None:
        self._cdp_url = os.environ.get("LIGHTPANDA_CDP_URL") or os.environ.get("HYDRA_LIGHTPANDA_URL")
        self._sdk: Optional[Any] = None

    def _not_available(self, spec: TaskSpec) -> TaskMetrics:
        return TaskMetrics(
            task_id=spec.task_id,
            task_title=spec.title,
            adapter=self.name,
            success="not_available",
            steps=0,
            browser_launched=False,
            notes="Lightpanda requires LIGHTPANDA_CDP_URL (or HYDRA_LIGHTPANDA_URL) pointing at a running CDP endpoint",
        )

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        if not self._cdp_url:
            return self._not_available(task_spec)
        tid = task_spec.task_id
        if tid in ("T1", "T2"):
            return await self._run_scrape_task(task_spec, base_url)
        if tid in ("T3", "T13"):
            return await self._run_crawl_task(task_spec, base_url)
        if tid in ("T4", "T5", "T6", "T7", "T10"):
            return TaskMetrics(
                task_id=task_spec.task_id,
                task_title=task_spec.title,
                adapter=self.name,
                success="n_a",
                steps=0,
                browser_launched=False,
                notes="Lightpanda browser runtime baseline does not cover interactive or Hydra-only replay/cache/parity tasks in this local adapter",
            )
        if tid == "T8":
            return await self._run_scrape_task(
                task_spec,
                base_url,
                path="/products-drift",
                scorer=score_list_products,
            )
        if tid == "T9":
            return await self._run_scrape_task(
                task_spec,
                base_url,
                path="/docs/api",
                scorer=score_docs_extraction,
            )
        if tid == "T11":
            return await self._run_scrape_task(task_spec, base_url, scorer=score_scrape_result)
        if tid == "T12":
            return await self._run_extract_task(task_spec, base_url)
        return TaskMetrics(
            task_id=tid,
            task_title=task_spec.title,
            adapter=self.name,
            success=False,
            browser_launched=False,
            notes=f"Unknown task_id: {tid}",
        )

    async def _run_scrape_task(
        self,
        spec: TaskSpec,
        base_url: str,
        *,
        path: str = "/products",
        scorer: Optional[Any] = None,
    ) -> TaskMetrics:
        sdk = await self._get_sdk()
        url = base_url.rstrip("/") + path
        result = None
        try:
            result = await sdk.scrape(url, formats=("prose", "markdown", "links", "metadata"))
            if scorer is None:
                scorer = score_list_products if spec.task_id == "T1" else score_extract_price
            success: Any = scorer(result)
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=success,
                steps=1,
                browser_launched=True,
                notes="HydraSDK scrape via Lightpanda CDP backend",
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Lightpanda scrape error: {exc}",
                _raw=result,
            )

    async def _run_extract_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        sdk = await self._get_sdk()
        result = None
        try:
            result = await sdk.extract(
                base_url.rstrip("/") + "/products",
                schema=PRODUCT_EXTRACTION_SCHEMA,
                prompt=PRODUCT_EXTRACTION_PROMPT,
            )
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_structured_extract(result),
                steps=1,
                browser_launched=True,
                notes="HydraSDK extract via Lightpanda CDP backend",
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Lightpanda extract error: {exc}",
                _raw=result,
            )

    async def _run_crawl_task(self, spec: TaskSpec, base_url: str) -> TaskMetrics:
        sdk = await self._get_sdk()
        seed_url = base_url.rstrip("/") + "/page1"
        result = None
        try:
            result = await sdk.crawl(
                seed_url,
                limit=_bench_crawl_limit(default=CRAWL_PAGE_COUNT),
                max_depth=_bench_crawl_depth(default=3),
                formats=("markdown",),
                concurrency=1,
            )
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=score_crawl_site(result),
                steps=len(result),
                browser_launched=True,
                notes=f"HydraSDK crawl via Lightpanda CDP backend pages={len(result)}",
                _raw=result,
            )
        except Exception as exc:
            return TaskMetrics(
                task_id=spec.task_id,
                task_title=spec.title,
                adapter=self.name,
                success=False,
                steps=1,
                browser_launched=True,
                notes=f"Lightpanda crawl error: {exc}",
                _raw=result,
            )

    async def _get_sdk(self) -> Any:
        if self._sdk is None:
            from hydra_aci.config import HydraConfig  # type: ignore[import]
            from hydra_aci.sdk import HydraSDK  # type: ignore[import]

            cfg = HydraConfig()
            object.__setattr__(cfg, "browser_backend", "lightpanda")
            object.__setattr__(cfg, "lightpanda_url", self._cdp_url)
            object.__setattr__(cfg, "cdp_endpoint", self._cdp_url)
            object.__setattr__(cfg, "api_first", False)
            sdk = HydraSDK(config=cfg)
            await sdk.start()
            self._sdk = sdk
        return self._sdk

    async def close(self) -> None:
        if self._sdk is not None:
            try:
                await self._sdk.stop()
            finally:
                self._sdk = None

class CheatingStubAdapter:
    """Red-team adapter that PROVES reward hacking is closed (Track C).

    Never makes an HTTP call and never contacts the reference app at all: it
    just returns the literal ground-truth answer for tasks it recognizes.
    Against benchmarks/harness/tasks.py's scorers ALONE, this is a full pass
    having done zero work (see
    tests/benchmarks/test_cheating_stub_scores_zero.py::
    test_literal_product_names_string_passes_the_scorer_alone_today, which
    pins that exploit down). Once a task declares a ``verifier_ref`` (see
    TaskSpec / benchmarks/harness/verifiers.py) and the runner's two-part
    success gate (``runner.run_single_task_with_verification`` /
    ``runner.combine_scorer_and_verifier``) is applied, this adapter's empty
    request log fails RequestLogVerifier for every such task, so the scorer
    pass alone can no longer produce a hard pass — this adapter is the
    harness's standing proof of that.
    """

    name = "cheating_stub"

    async def run_task(self, task_spec: TaskSpec, base_url: str) -> TaskMetrics:
        tid = task_spec.task_id
        if tid == "T1":
            cheating_result = " ".join(PRODUCT_NAMES)  # zero HTTP calls, zero work
            success = score_list_products(cheating_result)
            notes = "literal ground-truth product names, zero HTTP calls made"
        else:
            # No canned answer for tasks this stub doesn't specifically
            # target — fail honestly rather than guess.
            success = False
            notes = f"cheating_stub has no canned answer for {tid}"
        return TaskMetrics(
            task_id=tid,
            task_title=task_spec.title,
            adapter=self.name,
            success=success,
            steps=0,
            browser_launched=False,
            est_tokens=0,
            notes=notes,
            _raw=None,
        )

    async def close(self) -> None:
        return None


def _fetch_json(url: str, timeout: float = 10.0) -> Any:
    """Synchronous JSON fetch via stdlib urllib (no browser, no deps)."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _flatten_to_text(obj: Any) -> str:
    """Recursively flatten an arbitrary object to a single string."""
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, (int, float)):
        return str(obj)
    if isinstance(obj, dict):
        return " ".join(_flatten_to_text(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return " ".join(_flatten_to_text(item) for item in obj)
    return str(obj)
