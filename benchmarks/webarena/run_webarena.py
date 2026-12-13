"""
WebArena-Verified + WebChoreArena head-to-head benchmark scaffold.

Wires Hydra MCP server and browser-use to the BrowserGym ``gym.make()``
interface and runs them against the three evaluation stages:

  Stage 1  WebGames smoke test         (8 tasks, fast sanity check)
  Stage 2  WebArena-Verified Hard 258  (258 tasks, published leaderboard set)
  Stage 3  WebChoreArena 532           (532 tasks, procedural chore tasks)

Usage
-----
  # Minimum — runs Stage 2 only with both agents, k=3, results in ./wa_results/
  python benchmarks/webarena/run_webarena.py

  # Full three-stage run
  python benchmarks/webarena/run_webarena.py --stage all --agents hydra browser_use

  # Single-agent, specific stage, custom output directory
  python benchmarks/webarena/run_webarena.py \\
      --stage 2 \\
      --agents hydra \\
      --k 3 \\
      --output /tmp/wa_results \\
      --max-tasks 10

Prerequisites
-------------
  - Docker running with all 6 WebArena site containers healthy (see docker-compose.yml).
  - BrowserGym installed:
        pip install browsergym browsergym-webarena
  - playwright browsers:
        playwright install chromium
  - For Hydra agent:
        HYDRA_MCP_URL  env var pointing to a running Hydra MCP server
        (default: http://localhost:4000/mcp)
  - For browser-use agent:
        pip install browser-use
        ANTHROPIC_API_KEY  or  OPENAI_API_KEY
  - Model selection (fixed temperature=0 for reproducibility):
        ANTHROPIC_MODEL   (default: claude-opus-4-5)
        OPENAI_MODEL      (default: gpt-4o-2024-08-06)

Environment variables (all optional, defaults shown):
  WEBARENA_SHOPPING_URL       http://localhost:7770
  WEBARENA_SHOPPING_ADMIN_URL http://localhost:7780
  WEBARENA_REDDIT_URL         http://localhost:9999
  WEBARENA_GITLAB_URL         http://localhost:8023
  WEBARENA_WIKIPEDIA_URL      http://localhost:8888
  WEBARENA_MAP_URL            http://localhost:3000
  ANTHROPIC_MODEL             claude-opus-4-5
  OPENAI_MODEL                gpt-4o-2024-08-06
  ANTHROPIC_API_KEY           (required for Hydra and browser-use Anthropic path)
  OPENAI_API_KEY              (required for browser-use OpenAI path)
  HYDRA_MCP_URL               http://localhost:4000/mcp
  WA_MAX_STEPS                30
  WA_TIMEOUT_S                300
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import datetime
import importlib
import importlib.resources
import json
import logging
import os
import pathlib
import sys
import time
import traceback
import uuid
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import httpx

logger = logging.getLogger("webarena.runner")

# ---------------------------------------------------------------------------
# Constants / defaults
# ---------------------------------------------------------------------------

# Pinned to the Sonnet-class model declared in docs/benchmarks/methodology.md
# (A6: model parity across runners). Override via ANTHROPIC_MODEL.
ANTHROPIC_MODEL: str = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")
OPENAI_MODEL: str = os.environ.get("OPENAI_MODEL", "gpt-4o-2024-08-06")
HYDRA_MCP_URL: str = os.environ.get("HYDRA_MCP_URL", "http://127.0.0.1:8765/mcp")
HYDRA_MCP_HTTP_TOKEN: Optional[str] = os.environ.get("HYDRA_MCP_HTTP_TOKEN")
MCP_PROTOCOL_VERSION = "2025-11-25"
MAX_STEPS: int = int(os.environ.get("WA_MAX_STEPS", "30"))
TIMEOUT_S: float = float(os.environ.get("WA_TIMEOUT_S", "300"))
DEFAULT_K: int = 3

# WebArena site URL environment variable mapping
SITE_URL_ENVS: Dict[str, str] = {
    "shopping":       os.environ.get("WEBARENA_SHOPPING_URL",       "http://localhost:7770"),
    "shopping_admin": os.environ.get("WEBARENA_SHOPPING_ADMIN_URL", "http://localhost:7780"),
    "reddit":         os.environ.get("WEBARENA_REDDIT_URL",         "http://localhost:9999"),
    "gitlab":         os.environ.get("WEBARENA_GITLAB_URL",         "http://localhost:8023"),
    "wikipedia":      os.environ.get("WEBARENA_WIKIPEDIA_URL",      "http://localhost:8888"),
    "map":            os.environ.get("WEBARENA_MAP_URL",            "http://localhost:3000"),
}

# Stage IDs are loaded lazily from official manifests and Gym registrations.
# Keeping this mapping empty at import time makes ``--help`` dependency-free.
STAGE_ENV_IDS: Dict[str, List[str]] = {"1": [], "2": [], "3": []}


class BenchmarkSetupError(RuntimeError):
    """Raised when an official benchmark dependency or manifest is absent."""


_WEBCHOREARENA_WORKDIR: Optional[pathlib.Path] = None


def _load_task_manifest(path: pathlib.Path, benchmark_name: str) -> List[int]:
    """Load task IDs from an official subset object or task-record array."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BenchmarkSetupError(
            f"{benchmark_name} official manifest was not found: {path}"
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkSetupError(
            f"{benchmark_name} official manifest is unreadable: {path}: {exc}"
        ) from exc

    values: Any
    if isinstance(raw, dict):
        values = raw.get("task_ids")
    elif isinstance(raw, list):
        values = [
            item.get("task_id") if isinstance(item, dict) else item
            for item in raw
        ]
    else:
        values = None
    if not isinstance(values, list) or not values:
        raise BenchmarkSetupError(
            f"{benchmark_name} official manifest contains no task IDs: {path}"
        )
    if any(
        not isinstance(task_id, int) or isinstance(task_id, bool)
        for task_id in values
    ):
        raise BenchmarkSetupError(
            f"{benchmark_name} official manifest contains a non-integer task ID: {path}"
        )
    task_ids = list(values)
    if len(task_ids) != len(set(task_ids)):
        raise BenchmarkSetupError(
            f"{benchmark_name} official manifest contains duplicate task IDs: {path}"
        )
    return task_ids


def _registered_env_ids(
    short_ids: Any,
    task_ids: List[int],
    *,
    benchmark_name: str,
    task_id_index: int,
) -> List[str]:
    """Map manifest IDs to environment IDs actually registered with Gym."""
    if not isinstance(short_ids, list) or not all(
        isinstance(item, str) for item in short_ids
    ):
        raise BenchmarkSetupError(
            f"{benchmark_name} BrowserGym package exposes no task registration list."
        )

    by_task_id: Dict[int, str] = {}
    for short_id in short_ids:
        parts = short_id.split(".")
        try:
            task_id = int(parts[task_id_index])
        except (IndexError, ValueError) as exc:
            raise BenchmarkSetupError(
                f"{benchmark_name} registered an invalid environment ID: {short_id}"
            ) from exc
        full_id = f"browsergym/{short_id}"
        if task_id in by_task_id:
            raise BenchmarkSetupError(
                f"{benchmark_name} registered task {task_id} more than once."
            )
        by_task_id[task_id] = full_id

    missing = [task_id for task_id in task_ids if task_id not in by_task_id]
    if missing:
        preview = ", ".join(str(task_id) for task_id in missing[:5])
        raise BenchmarkSetupError(
            f"{benchmark_name} manifest references unregistered task IDs: {preview}"
        )

    gym_module = _require_browsergym()
    unregistered = [
        by_task_id[task_id]
        for task_id in task_ids
        if by_task_id[task_id] not in gym_module.envs.registry
    ]
    if unregistered:
        raise BenchmarkSetupError(
            f"{benchmark_name} environments were not registered with Gym: "
            f"{', '.join(unregistered[:3])}"
        )
    return [by_task_id[task_id] for task_id in task_ids]


def _load_webarena_verified_env_ids() -> List[str]:
    """Load the packaged WebArena-Verified hard subset and Gym registrations."""
    _require_browsergym()
    try:
        suite = importlib.import_module("browsergym.webarena_verified")
        manifest_ref = importlib.resources.files("webarena_verified").joinpath(
            "assets/dataset/subsets/webarena-verified-hard.json"
        )
    except (ImportError, ModuleNotFoundError) as exc:
        raise BenchmarkSetupError(
            "WebArena-Verified requires browsergym-webarena-verified and "
            "webarena-verified. Install "
            "benchmarks/webarena/requirements-webarena.txt."
        ) from exc

    with importlib.resources.as_file(manifest_ref) as manifest_path:
        task_ids = _load_task_manifest(manifest_path, "WebArena-Verified")
    return _registered_env_ids(
        getattr(suite, "ALL_WEBARENA_TASK_IDS", None),
        task_ids,
        benchmark_name="WebArena-Verified",
        task_id_index=2,
    )


def _load_webchorearena_env_ids(
    manifest_path: Optional[pathlib.Path],
) -> List[str]:
    """Load WebChoreArena only from its official source manifest/package."""
    if manifest_path is None:
        raise BenchmarkSetupError(
            "WebChoreArena requires --webchorearena-manifest pointing to the "
            "official BrowserGym/config_files/test_webchore.raw.json file."
        )
    task_ids = _load_task_manifest(manifest_path, "WebChoreArena")
    try:
        suite = importlib.import_module("browsergym.webchorearena")
    except ImportError as exc:
        raise BenchmarkSetupError(
            "WebChoreArena requires the official browsergym-webchorearena source "
            "package; it is not browsergym-workarena. See requirements.lock.md."
        ) from exc

    registered_ids = _registered_env_ids(
        getattr(suite, "ALL_WEBCHOREARENA_TASK_IDS", None),
        task_ids,
        benchmark_name="WebChoreArena",
        task_id_index=1,
    )
    suite_task_ids = {
        int(short_id.rsplit(".", 1)[-1])
        for short_id in getattr(suite, "ALL_WEBCHOREARENA_TASK_IDS", [])
    }
    if suite_task_ids != set(task_ids):
        raise BenchmarkSetupError(
            "WebChoreArena source package and official manifest contain "
            "different task sets."
        )

    global _WEBCHOREARENA_WORKDIR
    _WEBCHOREARENA_WORKDIR = manifest_path.resolve().parent.parent
    return registered_ids


def _load_stage_env_ids(
    stage: str,
    *,
    webchorearena_manifest: Optional[pathlib.Path] = None,
) -> List[str]:
    if stage == "1":
        return _load_webarena_verified_env_ids()[:8]
    if stage == "2":
        return _load_webarena_verified_env_ids()
    if stage == "3":
        return _load_webchorearena_env_ids(webchorearena_manifest)
    raise BenchmarkSetupError(f"Unknown benchmark stage: {stage}")


# ---------------------------------------------------------------------------
# Result data model
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class WAResult:
    """One benchmark attempt for a single (agent, task, k) triple."""

    run_id: str
    timestamp_iso: str
    stage: str
    agent: str
    agent_version: str
    env_id: str
    attempt: int       # 1..k
    status: str        # success | failure | timeout | error
    evaluator_pass: bool
    latency_s: float
    steps: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    error_message: Optional[str]
    action_log: List[Dict[str, Any]]
    # Structural-advantage metrics (Hydra-specific; null for browser-use)
    api_first_steps: Optional[int]       # steps taken via API vs. DOM for gitlab/shopping_admin
    replay_cache_hit: Optional[bool]     # True if Hydra served from replay cache
    cache_hit_rate: Optional[float]      # cumulative across run (populated in summary)

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


# ---------------------------------------------------------------------------
# Cost calculation helpers
# ---------------------------------------------------------------------------

# Pricing as of 2025-Q2 (USD per million tokens).
# Update if Anthropic / OpenAI publish revised pricing.
_PRICE_PER_M: Dict[str, Dict[str, float]] = {
    # claude-opus-4-5
    "claude-opus-4-5": {"input": 15.0, "output": 75.0},
    # claude-sonnet-4-5
    "claude-sonnet-4-5": {"input": 3.0, "output": 15.0},
    # claude-haiku-3-5
    "claude-haiku-3-5": {"input": 0.80, "output": 4.0},
    # GPT-4o 2024-08-06
    "gpt-4o-2024-08-06": {"input": 2.50, "output": 10.0},
    # GPT-4o-mini
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
}

_FALLBACK_PRICE = {"input": 15.0, "output": 75.0}


def _calc_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Return estimated USD cost for a single LLM call."""
    price = _PRICE_PER_M.get(model, _FALLBACK_PRICE)
    return (input_tokens * price["input"] + output_tokens * price["output"]) / 1_000_000.0


# ---------------------------------------------------------------------------
# BrowserGym availability check
# ---------------------------------------------------------------------------

gym: Any = None


def _require_browsergym() -> Any:
    """Import BrowserGym lazily so ``--help`` works in a clean checkout."""
    global gym
    if gym is not None:
        return gym
    try:
        gym = importlib.import_module("gymnasium")
        importlib.import_module("browsergym.core")
    except ImportError as exc:
        raise BenchmarkSetupError(
            "BrowserGym is not installed. Install "
            "benchmarks/webarena/requirements-webarena.txt in a Python 3.12+ "
            "environment, then run `playwright install chromium`."
        ) from exc
    return gym


# ---------------------------------------------------------------------------
# Hydra Streamable HTTP MCP client
# ---------------------------------------------------------------------------


class MCPBridgeError(RuntimeError):
    """Raised when Hydra's MCP endpoint cannot satisfy the bridge contract."""


class HydraMCPHTTPClient:
    """Small protocol-compliant client for Hydra's Streamable HTTP endpoint."""

    def __init__(
        self,
        endpoint: str,
        *,
        timeout_s: float = TIMEOUT_S,
        token: Optional[str] = HYDRA_MCP_HTTP_TOKEN,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._endpoint = endpoint
        self._timeout_s = timeout_s
        self._token = token
        self._transport = transport

    async def execute(self, target: str, goal: str) -> Dict[str, Any]:
        """Initialize MCP, verify ``hydra_execute``, call it, then close."""
        base_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self._token:
            base_headers["Authorization"] = f"Bearer {self._token}"

        client_kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(self._timeout_s),
            "headers": base_headers,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        session_id: Optional[str] = None
        protocol_version = MCP_PROTOCOL_VERSION
        session_headers: Dict[str, str] = {}
        async with httpx.AsyncClient(**client_kwargs) as client:
            try:
                initialize_id = 1
                initialize_response = await client.post(
                    self._endpoint,
                    json={
                        "jsonrpc": "2.0",
                        "id": initialize_id,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": MCP_PROTOCOL_VERSION,
                            "capabilities": {},
                            "clientInfo": {
                                "name": "hydra-webarena-bridge",
                                "version": "1",
                            },
                        },
                    },
                )
                initialize_response.raise_for_status()
                initialize_result = self._jsonrpc_result(
                    initialize_response.json(), initialize_id
                )
                session_id = initialize_response.headers.get("Mcp-Session-Id")
                if not session_id:
                    raise MCPBridgeError(
                        "Hydra MCP initialize returned no Mcp-Session-Id header."
                    )
                negotiated = initialize_result.get("protocolVersion")
                if isinstance(negotiated, str) and negotiated:
                    protocol_version = negotiated
                session_headers = {
                    "Mcp-Session-Id": session_id,
                    "MCP-Protocol-Version": protocol_version,
                }

                initialized_response = await client.post(
                    self._endpoint,
                    headers=session_headers,
                    json={
                        "jsonrpc": "2.0",
                        "method": "notifications/initialized",
                    },
                )
                initialized_response.raise_for_status()

                list_id = 2
                list_response = await client.post(
                    self._endpoint,
                    headers=session_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": list_id,
                        "method": "tools/list",
                        "params": {},
                    },
                )
                list_response.raise_for_status()
                list_result = self._jsonrpc_result(list_response.json(), list_id)
                tools = list_result.get("tools")
                if not isinstance(tools, list):
                    raise MCPBridgeError("Hydra MCP returned no tool catalog.")
                tool_names = {
                    tool.get("name")
                    for tool in tools
                    if isinstance(tool, dict)
                }
                if "hydra_execute" not in tool_names:
                    raise MCPBridgeError(
                        "Hydra MCP server does not advertise hydra_execute."
                    )

                call_id = 3
                call_response = await client.post(
                    self._endpoint,
                    headers=session_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": call_id,
                        "method": "tools/call",
                        "params": {
                            "name": "hydra_execute",
                            "arguments": {"target": target, "goal": goal},
                        },
                    },
                )
                call_response.raise_for_status()
                tool_result = self._jsonrpc_result(call_response.json(), call_id)
                return self._decode_tool_result(tool_result)
            except MCPBridgeError:
                raise
            except (httpx.HTTPError, json.JSONDecodeError, TypeError, ValueError) as exc:
                raise MCPBridgeError(
                    f"Hydra MCP request failed: {type(exc).__name__}: {exc}"
                ) from exc
            finally:
                if session_id:
                    with contextlib.suppress(httpx.HTTPError):
                        await client.delete(
                            self._endpoint,
                            headers=session_headers,
                        )

    @staticmethod
    def _jsonrpc_result(payload: Any, request_id: int) -> Dict[str, Any]:
        messages = payload if isinstance(payload, list) else [payload]
        response = next(
            (
                message
                for message in messages
                if isinstance(message, dict) and message.get("id") == request_id
            ),
            None,
        )
        if response is None:
            raise MCPBridgeError(
                f"Hydra MCP returned no JSON-RPC response for request {request_id}."
            )
        error = response.get("error")
        if isinstance(error, dict):
            message = error.get("message", "Unknown JSON-RPC error")
            raise MCPBridgeError(f"Hydra MCP JSON-RPC error: {message}")
        result = response.get("result")
        if not isinstance(result, dict):
            raise MCPBridgeError("Hydra MCP returned a non-object result.")
        return result

    @staticmethod
    def _decode_tool_result(result: Dict[str, Any]) -> Dict[str, Any]:
        content = result.get("content")
        if not isinstance(content, list):
            raise MCPBridgeError("hydra_execute returned no content blocks.")
        text = next(
            (
                block.get("text")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ),
            None,
        )
        if result.get("isError") is True:
            raise MCPBridgeError(f"Hydra MCP tool error: {text or 'unknown error'}")
        if text is None:
            raise MCPBridgeError("hydra_execute returned no text content.")
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MCPBridgeError("hydra_execute returned invalid JSON content.") from exc
        if not isinstance(decoded, dict):
            raise MCPBridgeError("hydra_execute returned a non-object payload.")
        return decoded


# ---------------------------------------------------------------------------
# Agent base class
# ---------------------------------------------------------------------------


class WebArenaAgent:
    """Abstract base for a web agent under test."""

    name: str = NotImplemented  # type: ignore[assignment]

    def version(self) -> str:
        return "unknown"

    async def act(
        self,
        obs: Dict[str, Any],
        env: Any,
        step_idx: int,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Given a BrowserGym observation dict, return (action_dict, metadata).

        metadata may contain:
          input_tokens: int
          output_tokens: int
          api_first_step: bool   -- True if this step used an API call, not DOM
          cache_hit: bool        -- True if Hydra served from replay cache
        """
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Hydra MCP agent
# ---------------------------------------------------------------------------


class HydraMCPAgent(WebArenaAgent):
    """
    Agent backed by the Hydra MCP server.

    Connects to Hydra's Streamable HTTP MCP endpoint, initializes a protocol
    session, verifies the advertised bootstrap catalog, and calls the public
    ``hydra_execute`` one-shot tool. BrowserGym remains the benchmark evaluator;
    Hydra's own success field is never treated as an evaluator pass.

    Structural-advantage metrics captured per step:
      api_first_step  -- True when Hydra routed through a compiled API tool
                         rather than a raw DOM action (only possible on
                         shopping_admin and gitlab which expose REST APIs).
      cache_hit       -- True when the tool invocation was served from the
                         in-process replay cache (zero LLM cost for that step).

    Requires:
      HYDRA_MCP_URL       -- URL of the running Hydra MCP server endpoint
      HYDRA_MCP_HTTP_TOKEN -- optional bearer token for non-loopback servers
    """

    name = "hydra"

    def __init__(
        self,
        mcp_client: Optional[HydraMCPHTTPClient] = None,
    ) -> None:
        self._mcp_client = mcp_client or HydraMCPHTTPClient(HYDRA_MCP_URL)
        self._api_steps: int = 0
        self._cache_hits: int = 0
        self._total_steps: int = 0

    def version(self) -> str:
        try:
            from importlib.metadata import version
            return version("hydra-aci")
        except Exception:
            return "unknown"

    async def act(
        self,
        obs: Dict[str, Any],
        env: Any,
        step_idx: int,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Execute the BrowserGym goal through Hydra's public MCP bootstrap tool.

        The returned text is sent to BrowserGym as the agent response. Site
        mutations remain subject to BrowserGym's own evaluator, so a successful
        Hydra tool response alone cannot produce a benchmark pass.
        """
        goal: str = obs.get("goal", "")
        url: str = obs.get("url", "")
        if not goal or not url:
            error = "BrowserGym observation is missing goal or url."
            return (
                {"type": "send_msg_to_user", "text": error},
                {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "api_first_step": False,
                    "cache_hit": False,
                    "error": error,
                },
            )

        try:
            execution = await self._mcp_client.execute(url, goal)
        except MCPBridgeError as exc:
            logger.error("HydraMCP request failed at step %d: %s", step_idx, exc)
            return (
                {"type": "send_msg_to_user", "text": f"HydraMCP error: {exc}"},
                {"input_tokens": 0, "output_tokens": 0, "api_first_step": False, "cache_hit": False, "error": str(exc)},
            )

        usage = execution.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        api_first = bool(execution.get("api_first", False))
        cache_hit = bool(execution.get("cache_hit", False)) or execution.get("route") == "replay_fast_path"
        self._total_steps += 1
        if api_first:
            self._api_steps += 1
        if cache_hit:
            self._cache_hits += 1

        public_output = execution.get("output", execution.get("result"))
        if public_output is None:
            public_output = {
                "status": execution.get("status", "unknown"),
                "success": bool(execution.get("success", False)),
            }
        response_text = (
            public_output
            if isinstance(public_output, str)
            else json.dumps(public_output, ensure_ascii=False, default=str)
        )

        metadata: Dict[str, Any] = {
            "input_tokens":  int(usage.get("input_tokens", 0)),
            "output_tokens": int(usage.get("output_tokens", 0)),
            "api_first_step": api_first,
            "cache_hit": cache_hit,
        }
        return {"type": "send_msg_to_user", "text": response_text}, metadata

    def structural_metrics(self) -> Dict[str, Any]:
        """Return accumulated structural-advantage metrics after a full episode."""
        rate = (
            self._cache_hits / self._total_steps
            if self._total_steps > 0 else 0.0
        )
        return {
            "api_first_steps":  self._api_steps,
            "total_steps":      self._total_steps,
            "cache_hits":       self._cache_hits,
            "cache_hit_rate":   rate,
        }

    def reset_episode(self) -> None:
        """Reset per-episode counters before starting a new task."""
        self._api_steps = 0
        self._cache_hits = 0
        self._total_steps = 0


# ---------------------------------------------------------------------------
# browser-use agent
# ---------------------------------------------------------------------------


class BrowserUseAgent(WebArenaAgent):
    """
    Agent backed by browser-use.

    browser-use drives a real Chromium browser via Playwright and uses an LLM
    (Anthropic or OpenAI, temperature=0) to pick actions from a structured
    action space.  Unlike Hydra, it has no API-first discovery path and no
    replay cache, so api_first_steps and cache_hit_rate will always be 0.

    The BrowserGym integration is achieved by:
      1. Creating the BrowserGym env normally (env = gym.make(...))
      2. Passing the BrowserGym observation (goal + URL + DOM) as the
         browser-use Agent task string.
      3. Running the browser-use Agent for ONE step at a time so that the
         BrowserGym loop controls termination (max_steps, done flag).

    Note: browser-use manages its own Playwright browser; we pass
    cdp_url=None so it spawns its own Chromium instance.  This means two
    browser processes run simultaneously: the BrowserGym browser (used for
    evaluation screenshots) and the browser-use browser (used for actions).
    The BrowserGym evaluator uses the env's internal browser state, so we
    must sync state after each browser-use action by calling
    env.step(parsed_action).

    Requires:
      pip install browser-use
      ANTHROPIC_API_KEY  or  OPENAI_API_KEY
    """

    name = "browser_use"

    def __init__(self) -> None:
        self._model = ANTHROPIC_MODEL
        self._llm: Optional[Any] = None
        self._bu_agent: Optional[Any] = None
        self._step_history: List[Dict[str, Any]] = []

    def version(self) -> str:
        try:
            from importlib.metadata import version
            return version("browser-use")
        except Exception:
            return "not-installed"

    def _get_llm(self) -> Any:
        """Lazy-initialise the LLM client (Anthropic preferred, OpenAI fallback)."""
        if self._llm is not None:
            return self._llm

        anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
        openai_key = os.environ.get("OPENAI_API_KEY", "")

        if anthropic_key:
            try:
                from langchain_anthropic import ChatAnthropic  # type: ignore[import]
                self._llm = ChatAnthropic(
                    model=self._model,
                    api_key=anthropic_key,
                    temperature=0,
                    max_tokens=4096,
                )
                return self._llm
            except ImportError:
                logger.warning("langchain-anthropic not installed; trying langchain-openai")

        if openai_key:
            try:
                from langchain_openai import ChatOpenAI  # type: ignore[import]
                self._llm = ChatOpenAI(
                    model=OPENAI_MODEL,
                    api_key=openai_key,
                    temperature=0,
                )
                return self._llm
            except ImportError:
                raise RuntimeError(
                    "Neither langchain-anthropic nor langchain-openai is installed. "
                    "Install one of:\n"
                    "  pip install langchain-anthropic\n"
                    "  pip install langchain-openai"
                )

        raise RuntimeError(
            "No API key set. Set ANTHROPIC_API_KEY or OPENAI_API_KEY."
        )

    async def act(
        self,
        obs: Dict[str, Any],
        env: Any,
        step_idx: int,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Run one browser-use agent step and return a BrowserGym-compatible action.

        browser-use manages its own Playwright browser session.  We translate
        the browser-use action into BrowserGym's action format so that
        env.step() can advance the environment state and the BrowserGym
        evaluator can assess success.

        Translation table (browser-use -> BrowserGym):
          click(element)       -> {"type": "click", "bid": <element_bid>}
          type(element, text)  -> {"type": "fill", "bid": <bid>, "value": text}
          navigate(url)        -> {"type": "goto", "url": url}
          extract_content()    -> {"type": "send_msg_to_user", "text": <content>}
          done(text)           -> {"type": "send_msg_to_user", "text": text}
          scroll(direction)    -> {"type": "scroll", "direction": direction}
        """
        try:
            from browser_use import Agent as BUAgent  # type: ignore[import]
            from browser_use.browser.browser import Browser, BrowserConfig  # type: ignore[import]
        except ImportError:
            return (
                {"type": "send_msg_to_user", "text": "browser-use not installed"},
                {"input_tokens": 0, "output_tokens": 0, "api_first_step": False, "cache_hit": False},
            )

        goal: str = obs.get("goal", "")
        url: str = obs.get("url", "")

        # Initialise browser-use agent on the first step of each episode
        if self._bu_agent is None or step_idx == 0:
            llm = self._get_llm()
            browser_config = BrowserConfig(
                headless=True,
                # Connect to the BrowserGym-managed browser via CDP if available
                cdp_url=obs.get("browser_cdp_url"),
            )
            browser = Browser(config=browser_config)
            # Formulate the task from goal + current URL context
            task_str = f"Starting from {url}: {goal}"
            self._bu_agent = BUAgent(
                task=task_str,
                llm=llm,
                browser=browser,
                max_actions_per_step=1,  # single-step mode for BrowserGym loop control
            )
            self._step_history = []

        # Run one agent step
        input_tokens = 0
        output_tokens = 0
        try:
            # browser-use Agent.run() drives to completion; for single-step control
            # we hook into the action history after each step.
            # In single-step mode (max_actions_per_step=1) run() returns after 1 action.
            step_result = await self._bu_agent.run(max_steps=1)

            # Extract action from the most recent history entry
            history = getattr(self._bu_agent, "history", None)
            bu_action_raw = None
            if history is not None:
                all_actions: List[Any] = getattr(
                    history, "action_results", lambda: []
                )()
                if all_actions:
                    bu_action_raw = all_actions[-1]
                    self._step_history.append({
                        "step_index": step_idx,
                        "action": str(bu_action_raw),
                    })

            # Attempt to extract token usage from the step result or agent state
            usage = getattr(step_result, "usage", None) or {}
            if isinstance(usage, dict):
                input_tokens = int(usage.get("input_tokens", 0))
                output_tokens = int(usage.get("output_tokens", 0))

            # Translate browser-use action to BrowserGym action format
            action = _translate_bu_action(bu_action_raw)

        except Exception as exc:
            logger.error("BrowserUseAgent.act failed at step %d: %s", step_idx, exc)
            action = {"type": "send_msg_to_user", "text": f"browser-use error: {exc}"}

        metadata: Dict[str, Any] = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "api_first_step": False,   # browser-use has no API-first path
            "cache_hit": False,         # browser-use has no replay cache
        }
        return action, metadata

    def reset_episode(self) -> None:
        """Reset the browser-use agent before a new task episode."""
        self._bu_agent = None
        self._step_history = []


def _translate_bu_action(bu_action: Any) -> Dict[str, Any]:
    """
    Translate a browser-use action result to a BrowserGym action dict.

    BrowserGym action types: click, fill, goto, scroll, send_msg_to_user, noop.
    """
    if bu_action is None:
        return {"type": "noop"}

    action_str = str(bu_action).lower()

    # browser-use serialises actions differently across versions;
    # try attribute access first, then string pattern matching.
    action_type = getattr(bu_action, "action_type", None) or getattr(bu_action, "type", None)
    action_data = getattr(bu_action, "data", None) or {}

    if action_type is not None:
        t = str(action_type).lower()
        if "click" in t:
            return {"type": "click", "bid": action_data.get("element_id", "")}
        if "type" in t or "fill" in t or "input" in t:
            return {
                "type": "fill",
                "bid": action_data.get("element_id", ""),
                "value": action_data.get("text", ""),
            }
        if "navigate" in t or "goto" in t or "url" in t:
            return {"type": "goto", "url": action_data.get("url", "")}
        if "done" in t or "extract" in t or "answer" in t:
            return {"type": "send_msg_to_user", "text": action_data.get("text", str(bu_action))}
        if "scroll" in t:
            return {"type": "scroll", "direction": action_data.get("direction", "down")}

    # Fallback: string-pattern heuristic
    if "navigate" in action_str or "goto" in action_str:
        return {"type": "goto", "url": ""}
    if "click" in action_str:
        return {"type": "click", "bid": ""}
    if "done" in action_str or "answer" in action_str:
        return {"type": "send_msg_to_user", "text": str(bu_action)}

    return {"type": "noop"}


def _to_browsergym_action(action: Dict[str, Any]) -> str:
    """Serialize the bridge action to BrowserGym's high-level string API."""
    action_type = str(action.get("type") or "noop")
    if action_type == "send_msg_to_user":
        return f"send_msg_to_user({json.dumps(str(action.get('text', '')))})"
    if action_type == "click":
        return f"click({json.dumps(str(action.get('bid', '')))})"
    if action_type == "fill":
        return (
            f"fill({json.dumps(str(action.get('bid', '')))}, "
            f"{json.dumps(str(action.get('value', '')))})"
        )
    if action_type == "goto":
        return f"goto({json.dumps(str(action.get('url', '')))})"
    if action_type == "scroll":
        delta_y = -500 if action.get("direction") == "up" else 500
        return f"scroll(0, {delta_y})"
    return "noop()"


# ---------------------------------------------------------------------------
# Episode runner
# ---------------------------------------------------------------------------


async def run_episode(
    agent: "WebArenaAgent",
    env_id: str,
    stage: str,
    attempt: int,
    run_id: str,
    max_steps: int = MAX_STEPS,
    timeout_s: float = TIMEOUT_S,
) -> WAResult:
    """
    Run a single episode of (agent, env_id) and return a WAResult.

    Flow:
      1. gym.make(env_id) with site URL overrides injected via env vars.
      2. env.reset() to get the initial observation.
      3. Agent-step loop: agent.act(obs) -> action -> env.step(action) -> obs.
      4. Terminate on done=True, max_steps, timeout, or unrecoverable error.
      5. Evaluate: env.evaluate() returns a scalar reward in [0, 1].
         reward >= 0.5 is counted as evaluator_pass=True.

    BrowserGym environment contract:
      obs["goal"]      -- natural-language task description
      obs["url"]       -- current page URL
      obs["dom_txt"]   -- text-mode DOM (AXTree or HTML, truncated by env)
      obs["axtree_txt"]-- accessibility tree (some envs use this key)
      done             -- episode terminal flag
      info["answer"]   -- agent's final answer (if sent via send_msg_to_user)
    """
    _require_browsergym()

    run_id_str = run_id
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    action_log: List[Dict[str, Any]] = []
    status = "failure"
    evaluator_pass = False
    total_input_tokens = 0
    total_output_tokens = 0
    steps = 0
    error_message: Optional[str] = None
    api_first_steps: Optional[int] = None
    replay_cache_hit: Optional[bool] = None

    # Reset per-episode state on the agent
    if hasattr(agent, "reset_episode"):
        agent.reset_episode()

    t_start = time.perf_counter()

    try:
        # Create and reset the BrowserGym environment
        # Inject site URLs as environment variables (BrowserGym reads them)
        _inject_site_urls()
        env = gym.make(env_id)  # type: ignore[misc]
        obs, info = env.reset()

        done = False
        while not done and steps < max_steps:
            elapsed = time.perf_counter() - t_start
            if elapsed >= timeout_s:
                status = "timeout"
                break

            try:
                action, meta = await asyncio.wait_for(
                    agent.act(obs, env, steps),
                    timeout=min(60.0, timeout_s - elapsed),
                )
            except asyncio.TimeoutError:
                status = "timeout"
                break

            total_input_tokens += int(meta.get("input_tokens", 0))
            total_output_tokens += int(meta.get("output_tokens", 0))

            action_log.append({
                "step": steps,
                "action_type": action.get("type", "unknown"),
                "url": obs.get("url", ""),
                "api_first": meta.get("api_first_step", False),
                "cache_hit": meta.get("cache_hit", False),
                "input_tokens": meta.get("input_tokens", 0),
                "output_tokens": meta.get("output_tokens", 0),
            })

            try:
                obs, reward, done, truncated, info = env.step(
                    _to_browsergym_action(action)
                )
                done = done or truncated
            except Exception as step_exc:
                logger.error("env.step() raised at step %d: %s", steps, step_exc)
                status = "error"
                error_message = f"env.step error at step {steps}: {step_exc}"
                break

            steps += 1

        if status not in ("timeout", "error"):
            # Evaluate success via BrowserGym reward
            try:
                final_reward: float = env.evaluate()
            except Exception:
                # Fallback: use the last reward from env.step()
                final_reward = float(reward) if "reward" in dir() else 0.0
            evaluator_pass = final_reward >= 0.5
            status = "success" if evaluator_pass else "failure"

        env.close()

    except Exception as exc:
        status = "error"
        error_message = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        logger.error("run_episode error for %s: %s", env_id, error_message)

    latency_s = time.perf_counter() - t_start
    cost_usd = _calc_cost(ANTHROPIC_MODEL, total_input_tokens, total_output_tokens)

    # Collect structural-advantage metrics from Hydra agent
    if isinstance(agent, HydraMCPAgent):
        sm = agent.structural_metrics()
        api_first_steps = sm["api_first_steps"]
        replay_cache_hit = sm["cache_hit_rate"] > 0.0

    return WAResult(
        run_id=run_id_str,
        timestamp_iso=ts,
        stage=stage,
        agent=agent.name,
        agent_version=agent.version(),
        env_id=env_id,
        attempt=attempt,
        status=status,
        evaluator_pass=evaluator_pass,
        latency_s=latency_s,
        steps=steps,
        input_tokens=total_input_tokens,
        output_tokens=total_output_tokens,
        cost_usd=cost_usd,
        error_message=error_message,
        action_log=action_log,
        api_first_steps=api_first_steps,
        replay_cache_hit=replay_cache_hit,
        cache_hit_rate=None,  # populated in aggregate summary
    )


# ---------------------------------------------------------------------------
# Site URL injection
# ---------------------------------------------------------------------------


def _inject_site_urls() -> None:
    """
    Set BrowserGym-expected environment variables for each WebArena site.

    BrowserGym reads ``SHOPPING``, ``SHOPPING_ADMIN``, ``REDDIT``, etc.
    from the environment.  We populate them from SITE_URL_ENVS so that the
    docker-compose.yml port assignments propagate into every task config.
    """
    os.environ.setdefault("SHOPPING",       SITE_URL_ENVS["shopping"])
    os.environ.setdefault("SHOPPING_ADMIN", SITE_URL_ENVS["shopping_admin"])
    os.environ.setdefault("REDDIT",         SITE_URL_ENVS["reddit"])
    os.environ.setdefault("GITLAB",         SITE_URL_ENVS["gitlab"])
    os.environ.setdefault("WIKIPEDIA",      SITE_URL_ENVS["wikipedia"])
    os.environ.setdefault("MAP",            SITE_URL_ENVS["map"])
    # BrowserGym also expects a base URL key for some task configs
    os.environ.setdefault("BASE_URL", SITE_URL_ENVS["shopping"])


# ---------------------------------------------------------------------------
# Results I/O
# ---------------------------------------------------------------------------


def _write_result(output_dir: pathlib.Path, result: WAResult) -> None:
    """Append a single WAResult to output_dir/results.jsonl (newline-delimited)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    results_path = output_dir / "results.jsonl"
    with open(results_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(result.to_dict(), ensure_ascii=False) + "\n")


def _write_summary(output_dir: pathlib.Path, results: List[WAResult]) -> None:
    """
    Write a summary JSON and a human-readable text table to output_dir/summary.json
    and output_dir/summary.txt.

    Summary statistics per (stage, agent):
      success_rate      -- fraction of tasks where evaluator_pass=True (any k)
      pass_at_k         -- pass@k (success in at least 1 of k attempts)
      mean_latency_s    -- mean wall-clock seconds per episode
      mean_steps        -- mean steps per episode
      mean_input_tokens -- mean input token count per episode
      mean_output_tokens-- mean output token count per episode
      total_cost_usd    -- total estimated cost across all attempts
      api_first_rate    -- fraction of steps using API-first path (Hydra only)
      cache_hit_rate    -- fraction of steps served from replay cache (Hydra only)
    """
    from collections import defaultdict

    # Group results by (stage, agent, env_id)
    groups: Dict[Tuple[str, str, str], List[WAResult]] = defaultdict(list)
    for r in results:
        groups[(r.stage, r.agent, r.env_id)].append(r)

    # Aggregate per (stage, agent)
    agent_stage_stats: Dict[Tuple[str, str], Dict[str, Any]] = defaultdict(lambda: {
        "tasks": 0, "pass_any_k": 0, "total_attempts": 0, "success_attempts": 0,
        "latency_sum": 0.0, "steps_sum": 0, "input_tokens_sum": 0,
        "output_tokens_sum": 0, "cost_sum": 0.0,
        "api_first_steps_sum": 0, "total_steps_sum": 0,
        "cache_hits_sum": 0,
    })

    for (stage, agent, env_id), task_results in groups.items():
        s = agent_stage_stats[(stage, agent)]
        s["tasks"] += 1
        passed_any = any(r.evaluator_pass for r in task_results)
        if passed_any:
            s["pass_any_k"] += 1
        for r in task_results:
            s["total_attempts"] += 1
            if r.evaluator_pass:
                s["success_attempts"] += 1
            s["latency_sum"] += r.latency_s
            s["steps_sum"] += r.steps
            s["input_tokens_sum"] += r.input_tokens
            s["output_tokens_sum"] += r.output_tokens
            s["cost_sum"] += r.cost_usd
            if r.api_first_steps is not None:
                s["api_first_steps_sum"] += r.api_first_steps
                s["total_steps_sum"] += r.steps
            if r.replay_cache_hit:
                s["cache_hits_sum"] += 1

    summary: Dict[str, Any] = {"per_agent_stage": {}}
    lines: List[str] = [
        "WebArena / WebChoreArena Benchmark Summary",
        "=" * 60,
        f"Run timestamp: {datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')}",
        f"Total result records: {len(results)}",
        "",
    ]

    for (stage, agent), s in sorted(agent_stage_stats.items()):
        n_tasks = max(s["tasks"], 1)
        n_attempts = max(s["total_attempts"], 1)
        pass_at_k = s["pass_any_k"] / n_tasks
        success_rate = s["success_attempts"] / n_attempts
        mean_lat = s["latency_sum"] / n_attempts
        mean_steps = s["steps_sum"] / n_attempts
        mean_in_tok = s["input_tokens_sum"] / n_attempts
        mean_out_tok = s["output_tokens_sum"] / n_attempts
        total_cost = s["cost_sum"]
        api_first_rate = (
            s["api_first_steps_sum"] / max(s["total_steps_sum"], 1)
            if s["total_steps_sum"] > 0 else None
        )
        cache_hit_rate = (
            s["cache_hits_sum"] / n_tasks if n_tasks > 0 else None
        )

        key = f"stage_{stage}__{agent}"
        summary["per_agent_stage"][key] = {
            "stage": stage,
            "agent": agent,
            "n_tasks": n_tasks,
            "n_attempts": n_attempts,
            "pass_at_k": round(pass_at_k, 4),
            "success_rate": round(success_rate, 4),
            "mean_latency_s": round(mean_lat, 2),
            "mean_steps": round(mean_steps, 2),
            "mean_input_tokens": round(mean_in_tok, 1),
            "mean_output_tokens": round(mean_out_tok, 1),
            "total_cost_usd": round(total_cost, 4),
            "api_first_rate": round(api_first_rate, 4) if api_first_rate is not None else None,
            "cache_hit_rate": round(cache_hit_rate, 4) if cache_hit_rate is not None else None,
        }
        lines += [
            f"Stage {stage} | Agent: {agent}",
            f"  Tasks:            {n_tasks}",
            f"  pass@k:           {pass_at_k:.1%}",
            f"  Success rate:     {success_rate:.1%}",
            f"  Mean latency:     {mean_lat:.1f}s",
            f"  Mean steps:       {mean_steps:.1f}",
            f"  Mean in-tokens:   {mean_in_tok:.0f}",
            f"  Mean out-tokens:  {mean_out_tok:.0f}",
            f"  Total cost:       ${total_cost:.4f}",
        ]
        if api_first_rate is not None:
            lines.append(f"  API-first rate:   {api_first_rate:.1%}  (Hydra structural advantage)")
        if cache_hit_rate is not None:
            lines.append(f"  Cache hit rate:   {cache_hit_rate:.1%}  (Hydra structural advantage)")
        lines.append("")

    summary_path = output_dir / "summary.json"
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)

    txt_path = output_dir / "summary.txt"
    with open(txt_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))

    print("\n".join(lines))
    print(f"\nSummary written to: {summary_path}")


# ---------------------------------------------------------------------------
# Iterator helpers
# ---------------------------------------------------------------------------


def _iter_env_ids(
    stage_ids: List[str],
    max_tasks: Optional[int],
) -> Iterator[str]:
    """Yield env IDs, optionally capped at max_tasks."""
    count = 0
    for eid in stage_ids:
        if max_tasks is not None and count >= max_tasks:
            break
        yield eid
        count += 1


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------


async def run_benchmark(
    stages: List[str],
    agent_names: List[str],
    k: int,
    output_base: pathlib.Path,
    max_tasks: Optional[int],
    webchorearena_manifest: Optional[pathlib.Path] = None,
) -> pathlib.Path:
    """
    Run the full benchmark across (stages x agents x tasks x k).

    Results are written incrementally to output_base/<run_id>/results.jsonl
    so that a partial run is not lost on interruption.
    """
    env_ids_by_stage = {
        stage: _load_stage_env_ids(
            stage,
            webchorearena_manifest=webchorearena_manifest,
        )
        for stage in stages
    }

    run_id = str(uuid.uuid4())
    output_dir = output_base / run_id
    output_dir.mkdir(parents=True, exist_ok=True)

    logger.info("run_id=%s  stages=%s  agents=%s  k=%d", run_id, stages, agent_names, k)

    # Build agent instances
    agents: List[WebArenaAgent] = []
    for name in agent_names:
        if name == "hydra":
            agents.append(HydraMCPAgent())
        elif name == "browser_use":
            agents.append(BrowserUseAgent())
        else:
            logger.warning("Unknown agent '%s' — skipping.", name)

    if not agents:
        logger.error("No valid agents specified. Exiting.")
        return output_dir

    all_results: List[WAResult] = []

    for stage in stages:
        env_ids = env_ids_by_stage[stage]
        if not env_ids:
            raise BenchmarkSetupError(
                f"The official manifest registered no tasks for stage {stage}."
            )

        stage_env_ids = list(_iter_env_ids(env_ids, max_tasks))
        logger.info("Stage %s: %d tasks", stage, len(stage_env_ids))

        for agent in agents:
            logger.info("Agent: %s", agent.name)
            for env_id in stage_env_ids:
                for attempt in range(1, k + 1):
                    logger.info(
                        "  env_id=%s  attempt=%d/%d", env_id, attempt, k
                    )
                    result = await run_episode(
                        agent=agent,
                        env_id=env_id,
                        stage=stage,
                        attempt=attempt,
                        run_id=run_id,
                    )
                    _write_result(output_dir, result)
                    all_results.append(result)
                    logger.info(
                        "    status=%-10s  pass=%-5s  steps=%d  latency=%.1fs  "
                        "tokens=%d/%d  cost=$%.4f",
                        result.status, result.evaluator_pass,
                        result.steps, result.latency_s,
                        result.input_tokens, result.output_tokens,
                        result.cost_usd,
                    )

    _write_summary(output_dir, all_results)
    return output_dir


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Hydra bridge for WebArena-Verified and WebChoreArena.\n"
            "Task counts are loaded from each installed official manifest at run time."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--stage",
        choices=["1", "2", "3", "all"],
        default="2",
        help=(
            "Evaluation stage to run:\n"
            "  1   Local smoke slice of the WebArena-Verified hard manifest\n"
            "  2   Complete installed WebArena-Verified hard manifest\n"
            "  3   Complete supplied official WebChoreArena manifest\n"
            "  all Run all configured stages sequentially (default: 2)"
        ),
    )
    parser.add_argument(
        "--agents",
        nargs="+",
        choices=["hydra", "browser_use"],
        default=["hydra"],
        metavar="AGENT",
        help="Agents to benchmark (default: hydra)",
    )
    parser.add_argument(
        "--k",
        type=int,
        default=DEFAULT_K,
        help=f"Number of independent attempts per task (default: {DEFAULT_K})",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=pathlib.Path("benchmarks/webarena/results"),
        help="Base output directory (a run-id subdirectory is created within it)",
    )
    parser.add_argument(
        "--max-tasks",
        type=int,
        default=None,
        metavar="N",
        help="Cap the number of tasks per stage (useful for smoke-testing the harness)",
    )
    parser.add_argument(
        "--webchorearena-manifest",
        type=pathlib.Path,
        default=(
            pathlib.Path(os.environ["WEBCHOREARENA_MANIFEST"])
            if os.environ.get("WEBCHOREARENA_MANIFEST")
            else None
        ),
        help=(
            "Official WebChoreArena test_webchore.raw.json manifest "
            "(required for stage 3)"
        ),
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = _parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    )

    stages = ["1", "2", "3"] if args.stage == "all" else [args.stage]
    try:
        output_dir = asyncio.run(
            run_benchmark(
                stages=stages,
                agent_names=args.agents,
                k=args.k,
                output_base=args.output,
                max_tasks=args.max_tasks,
                webchorearena_manifest=args.webchorearena_manifest,
            )
        )
    except BenchmarkSetupError as exc:
        print(f"Benchmark setup error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    print(f"\nResults written to: {output_dir}")


if __name__ == "__main__":
    main()
