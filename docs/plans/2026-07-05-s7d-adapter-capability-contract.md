# Adapter Capability Contract Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make every Hydra adapter expose tools from canonical Web Capability IR, so mounted sites present the same callable surface across MCP, provider APIs, and agent frameworks.

**Architecture:** Add a redaction-safe capability-to-tool bridge in `hydra_aci/adapters/base.py`; each class adapter implements `from_capabilities(capabilities)` and keeps existing `format_tools(session_id)` as a wrapper over session capabilities when available. Function-based LangChain gets a module-level capability entry point, and OpenClaw is added as a first-class OpenAI-compatible adapter with Hydra metadata. Adapter metadata must preserve source/head/routing context only through redaction-safe fields.

**Tech Stack:** Python adapters, JSON Schema, existing Hydra `WebCapability` dict shape, pytest contract tests.

---

## Scope

Files to modify: `hydra_aci/adapters/base.py`, `mcp.py`, `openai.py`, `anthropic.py`, `gemini.py`, `bedrock.py`, `autogen.py`, `crewai.py`, `hermes.py`, `antigravity.py`, `kimiclaw.py`, `langchain_tools.py`, `__init__.py`, and a new `hydra_aci/adapters/openclaw.py`. Tests live in `tests/test_adapter_base.py`, `tests/test_adapters_refactor_core.py`, `tests/test_adapters_refactor_frameworks.py`, and `tests/test_adapters_refactor_edge.py`.

## Contract

`BaseAdapter.capabilities_to_tool_descriptors()` normalizes canonical capabilities into legacy descriptor-compatible dicts with `name`, `description`, `parameters`, and redaction-safe `meta`. It must accept dict capabilities and dataclass-like objects, prefer `tool_name` for executable calls, preserve `input_schema`, normalize empty schemas, and keep Hydra metadata under a bounded `hydra` block. Secret-looking capability fields, URLs with query strings, headers, cookies, raw request bodies, and canary values must not appear in adapter output.

## Tests First

Add failing tests that prove MCP, OpenAI, Anthropic, Gemini, Bedrock, AutoGen, CrewAI, Hermes, KimiClaw, AntiGravity, LangChain, and OpenClaw can format the same sample capability. Test schema fidelity, source metadata preservation where the adapter supports metadata, and redaction of a canary secret embedded in capability `meta`.

## Rollback

If a specific adapter rejects extension metadata, keep its public tool shape unchanged and preserve Hydra context only in the internal descriptor path. Existing `format_tools(session_id)` remains the compatibility fallback for sessions that only have `jit_tools`.
