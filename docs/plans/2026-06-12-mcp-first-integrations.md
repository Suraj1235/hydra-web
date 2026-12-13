# Hydra MCP-First Integrations — Design

**Date:** 2026-06-12 · **Author:** Suraj Kuncham · **Status:** Approved, pending execution

## Decision summary (product owner)

The popular coding agents people actually use are **MCP clients**. So Hydra's
integration strategy is **MCP-first**, not "one bespoke Python adapter per tool."

- **Approach:** make the MCP server best-in-class, ship a *verified* setup recipe
  per client, and keep the native **OpenAI / Anthropic / Gemini** function-calling
  adapters for people calling the model APIs directly.
- **First-class recipe targets (8):** Claude Code, Codex (OpenAI), Gemini CLI,
  OpenCode, OpenClaw, Cursor, Cline, Windsurf.
- **Niche adapters** (CrewAI, Hermes, KimiClaw, AntiGravity): keep working (now on
  `BaseAdapter`) but demote out of the headline into a "Community / additional
  integrations" list.

## Why MCP-first wins here

One robust MCP server covers ~all of the target tools, because they all speak MCP.
That is **less code, less maintenance, and more reliable** than 8 thin bespoke
modules — and it is the honest story (Hydra *is* an MCP server; the tools *are* MCP
clients). The native SDK adapters remain for the direct-API/library audience.

```
                         ┌──────────────── MCP clients ────────────────┐
Claude Code · Codex · Gemini CLI · OpenCode · OpenClaw · Cursor · Cline · Windsurf
                         └───────────────────┬──────────────────────────┘
                                             │ MCP (stdio / HTTP)
                                   ┌─────────▼─────────┐
                                   │  Hydra MCP server │  ← the universal adapter
                                   └─────────┬─────────┘
                                             │
                       ┌─────────────────────▼─────────────────────┐
                       │  Hydra core (Kernel + 8 Heads + Archive)   │
                       └────────────────────────────────────────────┘
   Direct-API users → native adapters: OpenAI · Anthropic · Gemini (function calling)
```

## Workstreams

1. **MCP server hardening** (`hydra_aci/mcp_server.py`, `hydra_aci/adapters/mcp.py`)
   - Add a real `main()` entry point (wired to the `hydra-mcp` console script).
   - Pin the **current** MCP protocol version (verify against the live spec, not a
     guess) and a robust `initialize` handshake.
   - Keep dynamic `tools/list_changed` after navigation; clean error taxonomy.
   - Optional **streamable-HTTP** transport in addition to stdio (modern clients).
   - Document the single-session model and the path to multi-session.

2. **Integration recipes** — `docs/integrations/<tool>.md`, one per target, each with:
   prerequisites, the **verified** config snippet (exact file + format for that
   client), a "first call" example, and known gotchas. Plus `docs/integrations/README.md`
   as an index matrix.

3. **Repositioning**
   - README "Works With Your Stack" → lead with **"Use Hydra in your coding agent"**
     (the MCP matrix), then native SDK adapters, then a "Community integrations" list
     for the niche adapters.
   - Update `gtm/launch-narrative.md`, `gtm/blog-launch-post.md`, `gtm/launch-plan.md`
     to the MCP-first story ("works in Claude Code, Codex, Cursor, … out of the box").

4. **Verification (honesty rail)**
   - Every config snippet is checked against the client's **current (2026)** official
     docs and cited. Anything unverified is marked `[TODO: verify]` rather than shipped
     as authoritative — wrong config in launch docs would undercut the credibility goal.
   - **OpenClaw:** confirm its integration surface (assumed MCP client); if its config
     path/format can't be verified, the recipe is clearly marked provisional.

## Sequencing

Runs **after** the in-flight hardening workflow (`wf_e8ac2e27-afd`) completes, because
both touch shared files (`mcp_server.py`, `README.md`, `hydra_aci/adapters/`). That run
also delivers `BaseAdapter`, which makes any remaining adapter work trivial.

Execution shape (follow-up workflow): **research/verify configs → build (server +
recipes + repositioning) → verify (pytest + py_compile + link check)**.
