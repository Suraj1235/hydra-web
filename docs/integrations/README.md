# Hydra Integration Recipes

Hydra is an [MCP](https://modelcontextprotocol.io/) server. Any MCP-capable coding
agent can connect to it over stdio. The preferred public-testing path is
`hydra-setup`, which installs the local Hydra MCP server into supported harness
configs without manual file editing:

```bash
hydra-connect doctor
hydra-setup --all --no-verify
hydra-connect verify codex --session-smoke
```

Use the lower-level commands when you want one harness, custom config paths, or
stronger smoke tests:

```bash
hydra-connect doctor
hydra-connect detect
hydra-connect setup codex claude-code cursor --no-verify
hydra-connect install codex
hydra-connect verify codex
hydra-connect uninstall codex
hydra-connect install claude-code --config .mcp.json
hydra-connect verify claude-code --config .mcp.json
hydra-connect uninstall claude-code --config .mcp.json
hydra-connect install gemini-cli --config .gemini/settings.json
hydra-connect install antigravity
hydra-connect install opencode --config opencode.json
hydra-connect install cursor --scope project --use-native-cli
```

`doctor` reports package health, MCP stdio readiness, configured harnesses,
authorization posture, remediation, and copy-paste next steps. `setup` accepts
harness names or `--all`, writes each config independently, and can verify after
install unless `--no-verify` is supplied. `install` supports `--scope` for known
user/project/agent config paths and `--use-native-cli` for writing the
`hydra-mcp` console script when the harness can resolve it from PATH.

Manual recipes are still kept below so the generated config is transparent and
recoverable.

The recipes below cover the eight first-class targets we actively test, plus
notes on native SDK adapters for users who call model APIs directly.

---

## Integration matrix

| Tool | Recipe | Status |
|------|--------|--------|
| Auto-connect CLI | [auto-connect](./auto-connect.md) | Preferred setup path |
| [Claude Code](https://claude.ai/code) | [claude-code](./claude-code.md) | Verified |
| [OpenAI Codex CLI](https://github.com/openai/codex) | [codex](./codex.md) | Verified |
| [Gemini CLI](https://github.com/google-gemini/gemini-cli) | [gemini-cli](./gemini-cli.md) | Verified |
| [Google Antigravity](https://antigravity.google/) | [antigravity](./antigravity.md) | Verified config writer; external app behavior should be smoke-tested after install |
| [OpenCode](https://opencode.ai/) | [opencode](./opencode.md) | Verified |
| [OpenClaw](https://github.com/openclaw) | [openclaw](./openclaw.md) | **Provisional**; auto-connect supports new, strict JSON, and common JSON5-style agent configs |
| [Cursor](https://cursor.com/) | [cursor](./cursor.md) | Verified |
| [Cline (VS Code)](https://marketplace.visualstudio.com/items?itemName=saoudrizwan.claude-dev) | [cline](./cline.md) | Verified |
| [Windsurf / Devin Desktop](https://codeium.com/windsurf) | [windsurf](./windsurf.md) | Verified |

> **Provisional** means the recipe is based on available documentation and
> community reports but has not been end-to-end verified by the Hydra team. The
> configuration pattern may change as the tool matures.

---

## How it works

`hydra-connect` and the manual recipes register Hydra as a stdio MCP server. The
agent spawns `python -m hydra_aci.mcp_server`, exchanges the MCP handshake, and then
has access to Hydra tools. The first `tools/list` includes `hydra_execute` for
one-shot autonomous tasks, `hydra_mount` for persistent web capability
workspaces, `hydra_probe` for browser-as-probe discovery without executing a
generated tool, `hydra_refresh`, `hydra_call_tool`, `hydra_inspect_session`,
and `navigate` for direct persistent browser navigation. After mounting or
navigation, subsequent tool calls operate within that session and MCP clients
receive discovered API tools, page-derived JIT tools, canonical capability
resources, route-plan resources, and deterministic control primitives such as
`press_key`, `select_option`, `take_screenshot`, and `save_pdf`.
When the stdio connection reaches EOF, the MCP server closes the active session
through `sdk.close_session()`. That keeps MCP harness teardown aligned with SDK
teardown: the Kernel FSM advances to `teardown`, the browser enclave is released
once, and the same terminal execution-context metadata is produced for exported
interactive sessions.

This supports the larger ACI vision: when a site has an API, GraphQL endpoint,
OpenAPI/Swagger spec advertised through well-known paths such as
`/.well-known/openapi.json`, `/.well-known/openapi.yaml`,
`/.well-known/swagger.json`, `/api/openapi.yaml`, or
`/swagger/v1/swagger.json`, root `Link` / HTML tags,
sitemap, native MCP-like manifest, or embedded app-data payload such as
`__NEXT_DATA__`, Next/React Flight chunks, Next build manifests, Nuxt state,
Remix context, SvelteKit fetched JSON, Astro island props, Apollo/Relay caches,
tRPC state, route manifests, or JSON-LD, Hydra should discover and use it;
when it does not, Hydra compiles the browser surface into typed tools.
Hydra should not primarily depend on models clicking interfaces designed for
humans; browser state is the bridge for auth, cookies, JS-only behavior, and
last-mile interaction when cleaner machine surfaces are absent.
For destination MCP manifests, direct HTTP endpoints become ordinary Hydra API
tools, while manifest-declared Streamable HTTP MCP tools route through Hydra's
MCP JSON-RPC `tools/call` executor. Classic MCP-over-SSE manifests are also
callable: Hydra opens the SSE stream, discovers the message endpoint, posts
JSON-RPC requests there, and reads tool results from the stream. Goal-matching
direct API, Streamable HTTP MCP, or SSE MCP tools can satisfy `sdk.execute()`
through the API-first path without a browser launch when required arguments are
empty or can be bound from the goal; otherwise Hydra falls back to browser
compilation. Stdio and WebSocket destination MCP manifests remain detection-only
until Hydra can broker those transports safely.
Embedded app-data tools are exposed as local `static_data_query` calls, so
harnesses can inspect structured page data without asking a model to click or
use vision when the HTML already carries the data.
Head 1 discovery is bounded by the same config in every harness. Set
`HYDRA_SCOUT_TIMEOUT`, `HYDRA_SCOUT_MAX_RETRIES`, or
`HYDRA_SCOUT_MAX_CONCURRENT` in the MCP server environment when a harness needs
more aggressive or more conservative structured-surface probing.
If a likely structured surface is malformed, unsupported, missing a spec URL, or
not actually OpenAPI/MCP-callable, Head 1 records a bounded `discovery_reports`
entry. Harnesses can show that report to explain why Hydra fell back to DOM or
browser control without exposing response bodies.

Returned traces and Head 8 replay archives are redacted before they leave the
execution boundary. Sensitive fields such as authorization headers, cookies,
tokens, passwords, API keys, vault keys, and secrets are replaced with
`[REDACTED]`; the executor still receives the real in-memory values. If a cached
replay plan contains a redacted argument, Hydra falls back to live planning
instead of sending a placeholder to the destination.

---

## Native SDK adapters

If you are calling model APIs directly rather than using an agent UI, Hydra
ships thin adapter wrappers that translate the same canonical Web Capability IR
returned by `compile()`, `mount()`, and `refresh()`:

| Provider | Notes |
|----------|-------|
| **MCP** | `MCPAdapter.from_capabilities(capabilities)` emits MCP `inputSchema` tools with `_meta.hydra` provenance |
| **OpenAI** | `OpenAIAdapter.from_capabilities(capabilities)` emits function-calling tools |
| **Anthropic** | `AnthropicAdapter.from_capabilities(capabilities)` emits Claude tool-use definitions |
| **Gemini** | `GeminiAdapter.from_capabilities(capabilities)` emits Gemini function declarations |
| **AWS Bedrock** | `BedrockAdapter.from_capabilities(capabilities)` emits Converse API tool specs |
| **OpenClaw** | `OpenClawAdapter.from_capabilities(capabilities)` emits OpenAI-compatible tools with Hydra metadata |

`format_tools(session_id)` remains available for live sessions and now prefers
`session["capabilities"]` when present, falling back to legacy JIT tools only
for compatibility. See `docs/api.md` for adapter usage and examples.

---

## Community / additional adapters

The following adapters are maintained on a best-effort basis and may lag behind
the first-class targets:

- **LangChain** — `HydraMCPToolkit` wrapper
- **CrewAI** — Hydra as a CrewAI tool provider
- **AutoGen** — `HydraFunctionTool` for AutoGen 0.4+
- **Hermes** — tool-call format compatible with Nous Hermes models
- **KimiClaw** — community port for Kimi k1.5
- **AntiGravity** — experimental; see the repo wiki

Contributions and corrections are welcome — open a PR against
`docs/integrations/` with your recipe and a brief test log.
