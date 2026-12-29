# Hydra Auto-Connect

Hydra's project vision is to make the internet callable by agents without
waiting for every website to publish an MCP server. When a site already exposes
an API, OpenAPI spec, GraphQL endpoint, sitemap, or MCP-like manifest, Hydra
should discover and use it first. When it does not, Hydra falls back to the live
browser, accessibility tree, network observation, JIT tools, replay, vault, and
camouflage layers.

`hydra-connect` closes the harness setup gap: instead of manually editing agent
config files, install Hydra as a local stdio MCP server from one command. For
MCP clients that prefer a URL endpoint, Hydra also ships a local HTTP transport;
that server is launched separately because most harness config files still
model local child-process servers as the default path.

## Check Readiness

```bash
hydra-connect doctor
```

For machine-readable output:

```bash
hydra-connect doctor --json
```

The doctor checks the local Python interpreter, Hydra SDK importability, MCP
server/engine importability, required runtime dependencies, stdio MCP launch
fallback, console-script visibility, authorization posture, and the harnesses
this broker knows how to configure. `ok=true` means the local Hydra package is
healthy enough to run; the `readiness` block separately reports whether at
least one harness is already configured and whether advanced browser/credential
capabilities have been authorized.

If console scripts are not on PATH yet, use the module fallback:

```bash
python -m hydra_aci.connect doctor --json
python -m hydra_aci.connect setup codex --no-verify
python -m hydra_aci.connect verify codex --session-smoke --timeout 30
```

For advanced browser input, credential injection, challenge routing, and
fingerprint-evasion features, run `hydra-authorize --yes` or the fallback
`python -m hydra_aci.authorization --yes`.

## Local HTTP MCP Transport

```bash
python -m hydra_aci.mcp_http_server --host 127.0.0.1 --port 8765
# or: hydra-mcp-http --host 127.0.0.1 --port 8765
```

The MCP endpoint is `http://127.0.0.1:8765/mcp`. It reuses the same
`RealtimeMCPEngine` as stdio, so `initialize`, `ping`, `tools/list`,
`tools/call`, `logging/setLevel`, `notifications/message`,
`notifications/progress`, `notifications/cancelled`, and
`notifications/tools/list_changed` have the same behavior.
The HTTP wrapper accepts JSON-RPC POST requests, returns `202 Accepted` for
one-way client notifications/responses, emits response SSE when one POST
produces multiple ordered server messages, and returns an `Mcp-Session-Id`
header from `initialize`. URL-based MCP clients should send that header on later
POST requests to preserve the live Hydra session, then send `DELETE /mcp` with
the same header when done. Hydra defaults to MCP `2025-11-25`, negotiates older
supported client versions during `initialize`, and echoes the active version in
`MCP-Protocol-Version`; unsupported protocol-version headers return `400`. URL
clients can also call `GET /mcp` with
`Accept: text/event-stream` and `Last-Event-ID: catalog:<revision>` to replay
newer catalog notifications from the live session. Unknown session ids return
`404`. The `Host` header must name the server exactly (`127.0.0.1`, `localhost`
or `[::1]` with its port); use `--allow-host <name:port>` for other names. A
browser `Origin` is accepted only if it is one of those names over http on the
same port, or listed with a repeated `--allow-origin <origin>` flag. With
`HYDRA_MCP_HTTP_TOKEN` (or `--http-token`) set, every request needs
`Authorization: Bearer <token>`, loopback included.

Over either transport, a financial or destructive pause can only be approved by
you, on the approval page Hydra opens (or prints) for you; the agent cannot
approve it. See [the security model](../security-model.md).
For request-scoped progress, send POST requests with only
`Accept: text/event-stream` and include `params._meta.progressToken`; Hydra
streams `notifications/progress` before the final tool result when the engine
can report progress.
For operational logs, call `logging/setLevel` first. `info` enables bounded,
redaction-safe `notifications/message` events for MCP tool-call start/finish
activity without exposing raw tool arguments, targets, credentials, cookies, or
tokens.

## Detect Harness Configs

```bash
hydra-connect detect
```

Detection reports the Python executable, whether it looks like a virtualenv, the
current project directory, the home directory used for user-scoped configs, and a
row for each supported harness. Each row includes the default config path,
whether that file exists, user/project scope, discovered MCP server names, and
whether the configured Hydra server name is already installed.

For machine-readable output:

```bash
hydra-connect detect --json
```

Agents can inspect a different project or home directory without changing
process state:

```bash
hydra-connect detect --cwd /path/to/project --home /path/to/home --json
```

## Verify The MCP Server

```bash
hydra-connect verify codex
```

Verification reads the selected harness config, finds the configured Hydra MCP
server entry, spawns that command over stdio, sends MCP `initialize`, sends
`tools/list`, sends `ping`, and checks that the static `navigate` and
`hydra_execute` tools are present. Current Hydra builds also expose
`hydra_mount`, `hydra_probe`, `hydra_refresh`, `hydra_call_tool`, and
`hydra_inspect_session` for the canonical web capability workspace path. This
catches stale Python paths, broken virtualenvs, malformed config files, missing
MCP liveness support, and harness entries that exist but do not actually start
Hydra.
For real stdio sessions, Hydra streams engine notifications as soon as they are
yielded, so request progress and opt-in log notifications can reach the harness
before a long tool call returns its final result.

For JSON output:

```bash
hydra-connect verify codex --json
```

Every verify report includes a `remediation` list. It is empty when verification
passes. When verification fails, the list gives concrete next steps such as
running `hydra-connect detect --json`, reinstalling the MCP entry with
`hydra-connect install <harness> --config <path>`, fixing malformed config, or
updating a stale Python command.

Use the same config override as install:

```bash
hydra-connect verify claude-code --config .mcp.json
hydra-connect verify gemini-cli --config .gemini/settings.json
hydra-connect verify opencode --config opencode.json
```

For a stronger end-to-end check, add `--execute-smoke`:

```bash
hydra-connect verify codex --execute-smoke
```

This starts a tiny local OpenAPI fixture, calls the configured MCP server's
`hydra_execute` tool against that fixture, and expects Hydra to complete the
task through the API-first route without launching a browser. The JSON report
summarizes the route, whether the browser launched, terminal execution-context
state, and trace count without embedding the full generated tool payload.

To prove the live MCP session loop, use `--session-smoke`:

```bash
hydra-connect verify codex --session-smoke --timeout 30
```

This starts a tiny ordinary HTML fixture with no destination MCP server and no
OpenAPI document, calls `navigate`, expects
`notifications/tools/list_changed` and `notifications/resources/list_changed`,
then calls `tools/list`, `resources/list`,
`resources/read hydra://session/current/tools`,
`resources/read hydra://session/current/capabilities`, and
`resources/subscribe hydra://session/current/tools`. It verifies that new
synthesized page tools appeared, that read-only session/tool-catalog/capability
resources are mounted, that the tool-catalog resource contains the dynamic
`extract_page_content` tool, and that the configured MCP server accepts a live
resource subscription. It then calls that synthesized tool to prove the dynamic
tools are callable, not merely listed. This is the local proof that Hydra can
turn an unchanged website into live MCP-callable tools and readable/watchable
MCP context. The JSON report includes a compact `session_smoke` block with
tool/resource notification status, before/after tool counts, resource count,
new tool names, resource-read/subscription status, and the dynamic tool-call
result.

Every verifier run also calls `prompts/list` and
`prompts/get hydra_execute_web_task`. That proves the configured MCP server can
advertise HYDRA workflow guidance to harnesses, so users do not need to paste a
manual instruction block explaining when to use `hydra_execute`, `navigate`,
`hydra_mount`, `hydra_call_tool`, `tools/list`, or the HYDRA resources.

To prove realtime observability over stdio, use `--realtime-smoke`:

```bash
hydra-connect verify codex --realtime-smoke --timeout 30
```

This starts the local OpenAPI fixture unless `--smoke-target` is supplied, calls
`logging/setLevel` to opt into redaction-safe `notifications/message` events,
then calls `hydra_execute` with a request-scoped `_meta.progressToken`. The
verifier requires both `notifications/progress` and `notifications/message` to
arrive before the final tool result. The JSON report includes a compact
`realtime_smoke` block with the progress token, notification order, and whether
progress/log events arrived before the response. It also reports
`phase_progress_received`, `phase_progress_before_response`,
`context_log_received`, `context_log_before_response`, and the observed
`phase_messages` when the configured server streams Hydra SDK context progress.
Real Hydra runs may include phase progress such as scout phase, Head status,
route selection, browser launch state, challenge status, and terminal teardown;
these events are redaction-safe and omit raw target, goal, page text,
credentials, cookies, and tokens.

To smoke-test a specific safe target instead of the local fixture:

```bash
hydra-connect verify cursor --config .mcp.json --execute-smoke \
  --smoke-target http://127.0.0.1:8099/ --smoke-goal "hydra smoke status"
```

You can use the same `--smoke-target` override with `--session-smoke` or
`--realtime-smoke` when you want to verify a local app or an authorized target
instead of the bundled fixtures.

## Install Into Codex

```bash
hydra-connect install codex
hydra-connect install codex --scope project
```

Without `--scope`, this writes or updates the `[mcp_servers.hydra]` block in:

```text
~/.codex/config.toml
```

Use `--dry-run` to inspect the TOML without writing:

```bash
hydra-connect install codex --dry-run
```

Pass environment variables directly into the child MCP server:

```bash
hydra-connect install codex --env HYDRA_VAULT_KEY=<base64-32-byte-key>
```

Enable advanced Hydra capabilities at MCP server startup:

```bash
hydra-connect install codex --authorize
```

For agent-driven repair, the installer can also pin the command written into the
harness config and preserve the previous file:

```bash
hydra-connect install cursor --config .mcp.json --python /path/to/python --backup
hydra-connect install cursor --config .mcp.json --command hydra-mcp --arg=--authorize
hydra-connect install cursor --scope project --use-native-cli
```

Use repeated `--arg=<value>` flags to replace the default `-m
hydra_aci.mcp_server` arguments. `--python` and `--command` are mutually exclusive;
both write the same normalized MCP server declaration used by `verify`.
`--use-native-cli` writes the installed `hydra-mcp` console script as the
command, with no `-m hydra_aci.mcp_server` arguments unless explicit `--arg` values
are supplied. `--authorize` still appends `--authorize`.

`install` also accepts `--home`, `--cwd`, and `--scope` overrides. Known scoped
paths include Codex user/project configs, Cursor user/project configs, Gemini
CLI user/project settings, OpenCode user/project configs, project `.mcp.json`
for Claude Code/Cline/Windsurf, user Antigravity config, and OpenClaw
agent-scoped config. Unsupported harness/scope pairs fail closed and ask for
`--config` rather than guessing.

## Remove Hydra From A Harness

Public testing should be reversible. `uninstall` removes only the configured
Hydra MCP server entry and preserves unrelated servers and harness settings:

```bash
hydra-connect uninstall codex
hydra-connect uninstall cursor --config .mcp.json
hydra-connect uninstall opencode --config opencode.json
```

Use `--dry-run` to print the remaining config without writing it, and `--backup`
to preserve the previous file before removal. The same `--home`, `--cwd`,
`--scope`, `--config`, and `--name` targeting options used by `install` are
accepted by `uninstall`.

## Install Into Claude Code

```bash
hydra-connect install claude-code --config .mcp.json
```

This writes or updates:

```json
{
  "mcpServers": {
    "hydra": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "hydra_aci.mcp_server"]
    }
  }
}
```

The broker preserves other MCP servers already present in the file.

## Other JSON MCP Harnesses

The same JSON writer is available for:

```bash
hydra-connect install cursor --config .mcp.json
hydra-connect install cline --config .mcp.json
hydra-connect install windsurf --config .mcp.json
```

For Cursor's documented scoped config locations:

```bash
hydra-connect install cursor --scope project
hydra-connect install cursor --scope user
```

## Gemini CLI

Gemini CLI uses `mcpServers` inside `settings.json` and does not require a
`type` field:

```bash
hydra-connect install gemini-cli --config .gemini/settings.json
hydra-connect install gemini-cli --scope user
```

To forward the vault key through Gemini CLI's environment sanitization, declare
it explicitly:

```bash
hydra-connect install gemini-cli --config .gemini/settings.json --env HYDRA_VAULT_KEY='$HYDRA_VAULT_KEY'
```

## Google Antigravity

Antigravity uses a shared MCP config file with an `mcpServers` object:

```bash
hydra-connect install antigravity
```

This writes or updates:

```text
~/.gemini/config/mcp_config.json
```

The generated server entry matches the Gemini-style MCP shape and does not add a
`type` field. Use `--config` to target a custom Antigravity config location.

## OpenCode

OpenCode uses top-level `mcp`, `type: "local"`, a command array, and the
`environment` field:

```bash
hydra-connect install opencode --config opencode.json
hydra-connect install opencode --scope user
```

To forward a host environment variable using OpenCode interpolation:

```bash
hydra-connect install opencode --env HYDRA_VAULT_KEY='{env:HYDRA_VAULT_KEY}'
```

## OpenClaw

OpenClaw uses agent-scoped config under `mcp.servers`:

```bash
hydra-connect install openclaw
```

If exactly one OpenClaw agent config exists under `~/.openclaw/agents/*/agent.json`,
Hydra discovers and updates it. If none exists, Hydra creates
`~/.openclaw/agents/hydra_aci/agent.json`. If multiple agent configs exist, the
broker reports the ambiguity and asks the agent to pick one explicitly:

```bash
hydra-connect install openclaw --config ~/.openclaw/agents/research/agent.json
```

Hydra writes new files and updates existing strict JSON configs. It also accepts
the common OpenClaw JSON5 subset: line/block comments, simple unquoted keys, and
trailing commas. The updated file is rewritten as strict JSON after Hydra is
installed.

## Why This Matters

Hydra's long-term ACI layer should make two decisions automatically:

1. If a destination already has a structured interface, discover it and use it.
2. If a harness can call MCP, configure Hydra into that harness without manual
   file editing.

`hydra-connect` is the first shipping piece of the second decision. It turns
the manual setup recipes into executable, idempotent config changes while
keeping the recipes available as transparent fallbacks.
